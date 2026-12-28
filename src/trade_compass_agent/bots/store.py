"""Transactional ownership for Bots; transcripts remain in SessionStore.

No network/model call runs inside SQLite write transactions. Every accepted mutation
has an idempotency key, and every worker publication is fenced by its leased revision.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import sqlite3
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from trade_compass_agent.bots import cascades, handoff, tracking, watchdog
from trade_compass_agent.bots.decisions import DecisionCreateInput, DecisionRemoveInput, DecisionSpec, DecisionStore, DecisionUpdateInput
from trade_compass_agent.bots.evidence_boundary import AUTHORITY_ACTIONS
from trade_compass_agent.bots.models import (
    AccountDrawdownTrigger,
    PRIMARY_BOT_SPEC,
    Action,
    AnnouncementTrigger,
    BotSpec,
    CloseReviewTrigger,
    ControlInput,
    CreateBot,
    HoldingAnnouncementsTrigger,
    HoldingSuspensionTrigger,
    MemoryInput,
    MessageInput,
    PriceTrigger,
    RiskTrigger,
    ResolveAttentionInput,
    ResponsibilityInput,
    ResponsibilitySpec,
    RevisionCommand,
    SignalReviewTrigger,
    SourceInput,
    Trigger,
    UpdateBot,
    WorkEventsTrigger,
    WorkflowResearchAction,
    primary_capabilities,
)
from trade_compass_agent.concurrency import atomic_write, file_transaction
from trade_compass_agent.ops.run_store import SqliteRunStore
from trade_compass_agent.ops.trading_calendar import calendar_root
from trade_compass_agent.runtime.session import SessionMessageRecord, SessionStore

logger = logging.getLogger(__name__)
TEXT_SOURCE_LIMIT = 200_000
HUMAN_APPROVAL_KINDS = {"responsibility", "rules", "skill", "delegation"}
ACKNOWLEDGEMENT_KINDS = {"cascade_limit", watchdog.CARD_KIND}
_PENDING_ATTENTION_STATES = "('open','waiting_price','skill_review','delegation_review')"
_MODEL_RESUME_REVIEW_TOOLS = ("bot_create_lab", "bot_trade_lab")
_LAB_TRADE_REVIEW = "实验仓操作已中断，请在实验仓核对原流水。继续这项工作只会读取记录。"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _order_deadline_reached(row: dict, stamp: str) -> bool:
    return row["state"] in {"open", "waiting_price"} and row["expires_at"] is not None and row["expires_at"] <= stamp


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def record_event(db, bot_id, kind, key, payload, *, state="pending", created_at=None):
    db.execute(
        "INSERT OR IGNORE INTO bot_events(id,bot_id,kind,dedupe_key,payload,created_at,state) VALUES(?,?,?,?,?,?,?)",
        (uuid4().hex, bot_id, kind, key, encode(payload), created_at or now(), state),
    )
    return db.execute("SELECT id FROM bot_events WHERE bot_id=? AND dedupe_key=?", (bot_id, key)).fetchone()[0]


def digest(value) -> str:
    return hashlib.sha256(encode(value).encode()).hexdigest()


class BotError(ValueError):
    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code, self.status = code, status


_SCHEMA = """
CREATE TABLE IF NOT EXISTS bot_schema(version INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS bot_subagent_batches(
 scope TEXT NOT NULL, batch_id TEXT NOT NULL, plan TEXT NOT NULL, results TEXT NOT NULL,
 PRIMARY KEY(scope,batch_id));
INSERT OR IGNORE INTO bot_schema VALUES(1);
CREATE TABLE IF NOT EXISTS bots(
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, revision INTEGER NOT NULL,
 lifecycle TEXT NOT NULL, main_session_id TEXT UNIQUE NOT NULL,
 spec TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_owner_settings(
 owner_id TEXT PRIMARY KEY, primary_bot_id TEXT REFERENCES bots(id),
 initialized INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_discovery_settings(
 bot_id TEXT PRIMARY KEY REFERENCES bots(id), revision INTEGER NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_commands(
 owner_id TEXT NOT NULL, request_id TEXT NOT NULL, digest TEXT NOT NULL,
 result TEXT NOT NULL, PRIMARY KEY(owner_id,request_id));
CREATE TABLE IF NOT EXISTS bot_revisions(
 bot_id TEXT NOT NULL REFERENCES bots(id), revision INTEGER NOT NULL,
 snapshot TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(bot_id,revision));
CREATE TABLE IF NOT EXISTS bot_events(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
 bot_id TEXT NOT NULL REFERENCES bots(id), kind TEXT NOT NULL,
 dedupe_key TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'pending', UNIQUE(bot_id,dedupe_key));
CREATE INDEX IF NOT EXISTS bot_events_queue ON bot_events(state,seq);
CREATE TABLE IF NOT EXISTS bot_work_items(
 id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
 responsibility_id TEXT, title TEXT NOT NULL, objective TEXT NOT NULL,
 state TEXT NOT NULL, revision INTEGER NOT NULL, origin_event_id TEXT,
 outcome TEXT NOT NULL DEFAULT '', continuation_count INTEGER NOT NULL DEFAULT 0,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_work_revisions(
 work_id TEXT NOT NULL, revision INTEGER NOT NULL, snapshot TEXT NOT NULL,
 created_at TEXT NOT NULL, PRIMARY KEY(work_id,revision));
CREATE TABLE IF NOT EXISTS bot_run_activity(run_id TEXT PRIMARY KEY, activity TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_runs(
 run_id TEXT PRIMARY KEY REFERENCES job_runs(id), bot_id TEXT NOT NULL,
 work_id TEXT, purpose TEXT NOT NULL, bot_revision INTEGER NOT NULL,
 work_revision INTEGER, event_id TEXT, execution_session_id TEXT UNIQUE NOT NULL,
 lease_token TEXT, lease_until TEXT, deadline TEXT, generation INTEGER NOT NULL DEFAULT 0,
 checkpoint TEXT NOT NULL DEFAULT '{}', publication_state TEXT NOT NULL DEFAULT 'pending',
 retry_after TEXT, attempt INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS bot_model_cooldowns(
 scope TEXT PRIMARY KEY, limited_until TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_model_probes(
 scope TEXT PRIMARY KEY, id TEXT NOT NULL, bot_id TEXT NOT NULL REFERENCES bots(id),
 state TEXT NOT NULL, lease_until TEXT, invalidated INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS bot_attentions(
 id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id), work_id TEXT, run_id TEXT,
 kind TEXT NOT NULL, dedupe_key TEXT NOT NULL, revision INTEGER NOT NULL,
 title TEXT NOT NULL, question TEXT NOT NULL, choices TEXT NOT NULL,
 uncertainty TEXT NOT NULL DEFAULT '', evidence_refs TEXT NOT NULL DEFAULT '[]',
 payload TEXT, payload_sha256 TEXT, expires_at TEXT,
 state TEXT NOT NULL, answer TEXT, resolution TEXT,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS bot_attentions_bot_state ON bot_attentions(bot_id,state,created_at);
CREATE TABLE IF NOT EXISTS bot_conditional_orders(
 attention_id TEXT PRIMARY KEY REFERENCES bot_attentions(id),
 bot_id TEXT NOT NULL, account TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
 quantity INTEGER NOT NULL, price_min REAL NOT NULL, price_max REAL NOT NULL,
 payload_sha256 TEXT NOT NULL, expires_at TEXT NOT NULL, state TEXT NOT NULL,
 last_seen_price REAL, last_checked_at TEXT, trade_id TEXT, error TEXT, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS bot_conditional_orders_active ON bot_conditional_orders(state,expires_at);
CREATE TABLE IF NOT EXISTS bot_labs(
 id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id), work_id TEXT,
 name TEXT NOT NULL, hypothesis TEXT NOT NULL, initial_capital REAL NOT NULL,
 state TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_responsibilities(
 id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, revision INTEGER NOT NULL,
 spec TEXT NOT NULL, state TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_close_plans(
 responsibility_id TEXT PRIMARY KEY REFERENCES bot_responsibilities(id), next_due_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_close_checks(
 responsibility_id TEXT NOT NULL REFERENCES bot_responsibilities(id), responsibility_revision INTEGER NOT NULL,
 day TEXT NOT NULL, state TEXT NOT NULL, started_at TEXT NOT NULL, work_id TEXT UNIQUE REFERENCES bot_work_items(id),
 result_run_id TEXT REFERENCES bot_runs(run_id), version INTEGER, judgment TEXT, artifact_id TEXT, verification TEXT,
 PRIMARY KEY(responsibility_id,day));
CREATE TABLE IF NOT EXISTS bot_triggers(
 id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, responsibility_id TEXT, work_id TEXT,
 spec TEXT NOT NULL, next_due_at TEXT, enabled INTEGER NOT NULL,
 source_cursor TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_price_observers(
 responsibility_id TEXT PRIMARY KEY REFERENCES bot_responsibilities(id),
 next_due_at TEXT NOT NULL, last_match INTEGER, last_state TEXT);
CREATE INDEX IF NOT EXISTS bot_price_observers_due ON bot_price_observers(next_due_at);
CREATE TABLE IF NOT EXISTS bot_intraday_watches(
 work_id TEXT PRIMARY KEY REFERENCES bot_work_items(id), work_revision INTEGER NOT NULL,
 bot_id TEXT NOT NULL REFERENCES bots(id), event_id TEXT NOT NULL REFERENCES bot_events(id), spec TEXT NOT NULL,
 next_due_at TEXT NOT NULL, started_at TEXT NOT NULL, cursor TEXT,
 progress TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'awaiting_data');
CREATE INDEX IF NOT EXISTS bot_intraday_watch_due ON bot_intraday_watches(next_due_at);
CREATE TABLE IF NOT EXISTS bot_price_observers(
 responsibility_id TEXT PRIMARY KEY REFERENCES bot_responsibilities(id),
 next_due_at TEXT NOT NULL, last_match INTEGER, last_state TEXT);
CREATE INDEX IF NOT EXISTS bot_price_observers_due ON bot_price_observers(next_due_at);
CREATE TABLE IF NOT EXISTS bot_announcement_observers(
 responsibility_id TEXT PRIMARY KEY REFERENCES bot_responsibilities(id),
 next_due_at TEXT NOT NULL, cursor TEXT, last_state TEXT);
CREATE INDEX IF NOT EXISTS bot_announcement_observers_due ON bot_announcement_observers(next_due_at);
CREATE TABLE IF NOT EXISTS bot_holding_announcement_scopes(
 responsibility_id TEXT PRIMARY KEY REFERENCES bot_responsibilities(id),
 next_due_at TEXT NOT NULL, state TEXT);
CREATE INDEX IF NOT EXISTS bot_holding_announcement_scopes_due ON bot_holding_announcement_scopes(next_due_at);
CREATE TABLE IF NOT EXISTS bot_holding_announcement_permissions(
 responsibility_id TEXT PRIMARY KEY REFERENCES bot_holding_announcement_scopes(responsibility_id),
 responsibility_revision INTEGER NOT NULL, granted_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_holding_announcement_symbols(
 responsibility_id TEXT NOT NULL REFERENCES bot_holding_announcement_scopes(responsibility_id),
 symbol TEXT NOT NULL, entered_at TEXT NOT NULL, next_due_at TEXT NOT NULL,
 cursor TEXT, last_state TEXT, PRIMARY KEY(responsibility_id,symbol));
CREATE INDEX IF NOT EXISTS bot_holding_announcement_symbols_due ON bot_holding_announcement_symbols(next_due_at);
CREATE TABLE IF NOT EXISTS bot_price_alert_grants(
 responsibility_id TEXT NOT NULL REFERENCES bot_price_observers(responsibility_id),
 responsibility_revision INTEGER NOT NULL,
 attention_id TEXT NOT NULL UNIQUE REFERENCES bot_attentions(id),
 granted_at TEXT NOT NULL,
 PRIMARY KEY(responsibility_id,responsibility_revision));
CREATE TABLE IF NOT EXISTS bot_price_analysis_grants(
 attention_id TEXT PRIMARY KEY REFERENCES bot_attentions(id),
 responsibility_id TEXT NOT NULL REFERENCES bot_price_observers(responsibility_id),
 spec TEXT NOT NULL, granted_at TEXT NOT NULL, revoked_at TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS bot_price_analysis_active ON bot_price_analysis_grants(responsibility_id)
 WHERE revoked_at IS NULL;
CREATE TABLE IF NOT EXISTS bot_price_analysis_items(
 event_id TEXT PRIMARY KEY REFERENCES bot_events(id),
 analysis_id TEXT NOT NULL REFERENCES bot_events(id),
 approval_id TEXT NOT NULL REFERENCES bot_price_analysis_grants(attention_id), state TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS bot_price_analysis_batch ON bot_price_analysis_items(analysis_id);
CREATE TABLE IF NOT EXISTS bot_event_dispositions(
 event_id TEXT PRIMARY KEY REFERENCES bot_events(id),
 responsibility_id TEXT NOT NULL REFERENCES bot_responsibilities(id),
 responsibility_revision INTEGER NOT NULL, outcome TEXT NOT NULL,
 observed_at TEXT, analyzed_at TEXT, notified_at TEXT);
CREATE INDEX IF NOT EXISTS bot_event_dispositions_observed ON bot_event_dispositions(responsibility_id,observed_at);
CREATE TABLE IF NOT EXISTS bot_signal_observers(
 responsibility_id TEXT PRIMARY KEY REFERENCES bot_responsibilities(id), next_due_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_risk_observers(
 responsibility_id TEXT PRIMARY KEY REFERENCES bot_responsibilities(id), account_id TEXT NOT NULL,
 account_name TEXT NOT NULL, account_opened_at TEXT NOT NULL, next_due_at TEXT NOT NULL, checkpoint TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS bot_risk_observers_due ON bot_risk_observers(next_due_at);
CREATE TABLE IF NOT EXISTS bot_suspension_observers(
 responsibility_id TEXT PRIMARY KEY REFERENCES bot_responsibilities(id), scope TEXT NOT NULL,
 next_due_at TEXT NOT NULL, checkpoint TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS bot_suspension_observers_due ON bot_suspension_observers(next_due_at);
CREATE TABLE IF NOT EXISTS bot_suspension_alert_grants(
 responsibility_id TEXT NOT NULL REFERENCES bot_suspension_observers(responsibility_id), responsibility_revision INTEGER NOT NULL,
 attention_id TEXT NOT NULL UNIQUE REFERENCES bot_attentions(id), granted_at TEXT NOT NULL,
 PRIMARY KEY(responsibility_id,responsibility_revision));
CREATE TABLE IF NOT EXISTS bot_suspension_alerts(
 event_id TEXT PRIMARY KEY REFERENCES bot_event_dispositions(event_id), bot_id TEXT NOT NULL REFERENCES bots(id),
 approval_id TEXT NOT NULL REFERENCES bot_suspension_alert_grants(attention_id), message_id TEXT NOT NULL, expires_at TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'queued', published_at TEXT, notifications_done INTEGER NOT NULL DEFAULT 0, next_at TEXT);
CREATE INDEX IF NOT EXISTS bot_suspension_alerts_pending ON bot_suspension_alerts(state,notifications_done,next_at);
CREATE TABLE IF NOT EXISTS bot_risk_alert_grants(
 responsibility_id TEXT NOT NULL REFERENCES bot_risk_observers(responsibility_id), responsibility_revision INTEGER NOT NULL,
 attention_id TEXT NOT NULL UNIQUE REFERENCES bot_attentions(id), PRIMARY KEY(responsibility_id,responsibility_revision));
CREATE TABLE IF NOT EXISTS bot_watchdog_scans(owner_id TEXT PRIMARY KEY, next_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_watchdog_sources(
 responsibility_id TEXT NOT NULL REFERENCES bot_responsibilities(id), source TEXT NOT NULL,
 started_at TEXT NOT NULL, PRIMARY KEY(responsibility_id,source));
CREATE TABLE IF NOT EXISTS bot_announcement_reviews(
 id TEXT PRIMARY KEY REFERENCES bot_events(id), bot_id TEXT NOT NULL REFERENCES bots(id),
 symbol TEXT NOT NULL, ready_at TEXT NOT NULL, finding TEXT);
CREATE INDEX IF NOT EXISTS bot_announcement_reviews_ready ON bot_announcement_reviews(bot_id,symbol,ready_at);
CREATE TABLE IF NOT EXISTS bot_announcement_review_items(
 event_id TEXT PRIMARY KEY REFERENCES bot_events(id), review_id TEXT NOT NULL REFERENCES bot_announcement_reviews(id));
CREATE INDEX IF NOT EXISTS bot_announcement_review_items_batch ON bot_announcement_review_items(review_id);
CREATE TABLE IF NOT EXISTS bot_announcement_review_grants(
 event_id TEXT NOT NULL REFERENCES bot_announcement_review_items(event_id),
 observation_id TEXT NOT NULL REFERENCES bot_event_dispositions(event_id),
 PRIMARY KEY(event_id,observation_id));
CREATE TABLE IF NOT EXISTS bot_announcement_alert_grants(
 approval_id TEXT PRIMARY KEY REFERENCES bot_attentions(id),
 responsibility_id TEXT NOT NULL REFERENCES bot_holding_announcement_permissions(responsibility_id),
 responsibility_revision INTEGER NOT NULL, granted_at TEXT NOT NULL, revoked_at TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS bot_announcement_alert_active ON bot_announcement_alert_grants(responsibility_id)
 WHERE revoked_at IS NULL;
CREATE TABLE IF NOT EXISTS bot_announcement_alerts(
 review_id TEXT PRIMARY KEY REFERENCES bot_announcement_reviews(id),
 bot_id TEXT NOT NULL REFERENCES bots(id), event_id TEXT NOT NULL REFERENCES bot_events(id),
 observation_id TEXT NOT NULL REFERENCES bot_events(id), approval_id TEXT NOT NULL REFERENCES bot_announcement_alert_grants(approval_id),
 symbol TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, state TEXT NOT NULL,
 next_at TEXT, attempts INTEGER NOT NULL DEFAULT 0, published_at TEXT);
CREATE INDEX IF NOT EXISTS bot_announcement_alerts_pending ON bot_announcement_alerts(state,next_at,created_at);
CREATE TABLE IF NOT EXISTS bot_work_subscriptions(
 responsibility_id TEXT PRIMARY KEY REFERENCES bot_responsibilities(id),
 work_id TEXT NOT NULL REFERENCES bot_work_items(id), after_seq INTEGER NOT NULL, problem TEXT);
CREATE INDEX IF NOT EXISTS bot_work_subscriptions_work ON bot_work_subscriptions(work_id);
CREATE TABLE IF NOT EXISTS bot_work_event_batches(
 id TEXT PRIMARY KEY, work_id TEXT NOT NULL REFERENCES bot_work_items(id),
 responsibility_id TEXT NOT NULL REFERENCES bot_work_subscriptions(responsibility_id),
 symbol TEXT NOT NULL, ready_at TEXT NOT NULL, state TEXT NOT NULL,
 analyzed_at TEXT, result_run_id TEXT REFERENCES bot_runs(run_id));
CREATE INDEX IF NOT EXISTS bot_work_event_batches_queue ON bot_work_event_batches(work_id,state,ready_at);
CREATE TABLE IF NOT EXISTS bot_work_event_links(
 event_id TEXT NOT NULL REFERENCES bot_events(id), work_id TEXT NOT NULL REFERENCES bot_work_items(id),
 batch_id TEXT NOT NULL REFERENCES bot_work_event_batches(id), PRIMARY KEY(work_id,event_id));
CREATE INDEX IF NOT EXISTS bot_work_event_links_event ON bot_work_event_links(event_id);
CREATE INDEX IF NOT EXISTS bot_work_event_links_batch ON bot_work_event_links(batch_id);
CREATE TABLE IF NOT EXISTS bot_work_event_runs(
 run_id TEXT PRIMARY KEY REFERENCES bot_runs(run_id), batch_id TEXT NOT NULL REFERENCES bot_work_event_batches(id),
 read_at TEXT);
CREATE TABLE IF NOT EXISTS bot_sources(
 id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, collection TEXT NOT NULL,
 logical_id TEXT NOT NULL, name TEXT NOT NULL, sha256 TEXT NOT NULL,
 path TEXT NOT NULL, media_type TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS bot_sources_scope ON bot_sources(bot_id,collection,logical_id);
CREATE TABLE IF NOT EXISTS bot_evidence_reads(
 run_id TEXT NOT NULL REFERENCES bot_runs(run_id),
 source_id TEXT NOT NULL REFERENCES bot_sources(id),
 read_at TEXT NOT NULL, PRIMARY KEY(run_id,source_id));
CREATE INDEX IF NOT EXISTS bot_runs_evidence_work ON bot_runs(work_id);
CREATE INDEX IF NOT EXISTS bot_runs_evidence_event ON bot_runs(event_id);
CREATE TABLE IF NOT EXISTS bot_source_assets(
 source_id TEXT PRIMARY KEY REFERENCES bot_sources(id), path TEXT NOT NULL, sha256 TEXT NOT NULL, extraction TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_artifacts(
 id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, work_id TEXT NOT NULL, run_id TEXT NOT NULL,
 revision INTEGER NOT NULL, title TEXT NOT NULL, kind TEXT NOT NULL,
 path TEXT NOT NULL, sha256 TEXT NOT NULL, evidence_state TEXT NOT NULL,
 source_refs TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_outbox(
 id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, session_id TEXT NOT NULL,
 payload TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
 attempt INTEGER NOT NULL DEFAULT 0, next_retry_at TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_memories(
 id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, revision INTEGER NOT NULL,
 content TEXT NOT NULL, pinned INTEGER NOT NULL, state TEXT NOT NULL,
 source_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_operations(
 id TEXT PRIMARY KEY, run_id TEXT NOT NULL, tool TEXT NOT NULL,
 args_digest TEXT NOT NULL, state TEXT NOT NULL, receipt TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_memory_revisions(
 memory_id TEXT NOT NULL, revision INTEGER NOT NULL, snapshot TEXT NOT NULL,
 created_at TEXT NOT NULL, PRIMARY KEY(memory_id,revision));
CREATE TABLE IF NOT EXISTS task_bot_assignments(
 owner_id TEXT NOT NULL,job_id TEXT NOT NULL,step_id TEXT NOT NULL,
 bot_id TEXT,revision INTEGER NOT NULL,updated_at TEXT NOT NULL,
 PRIMARY KEY(owner_id,job_id,step_id));
CREATE TABLE IF NOT EXISTS bot_workflow_links(
 work_id TEXT PRIMARY KEY,bot_id TEXT NOT NULL,parent_run_id TEXT NOT NULL,
 workflow_run_id TEXT NOT NULL,step_id TEXT NOT NULL,root_step_id TEXT NOT NULL,
 managed INTEGER NOT NULL DEFAULT 1,
 UNIQUE(parent_run_id,root_step_id));
CREATE TABLE IF NOT EXISTS bot_workflow_reports(
 run_id TEXT PRIMARY KEY,work_id TEXT NOT NULL,artifact_id TEXT NOT NULL,verification TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_delegations(
 id TEXT PRIMARY KEY, main_bot_id TEXT NOT NULL, specialist_bot_id TEXT NOT NULL,
 main_work_id TEXT NOT NULL UNIQUE, child_work_id TEXT NOT NULL UNIQUE,
 deadline TEXT NOT NULL, scope TEXT NOT NULL, state TEXT NOT NULL,
 result_run_id TEXT, result_artifact_id TEXT UNIQUE);
"""


class BotService:
    def __init__(self, data_dir: Path, memory_dir: Path, *, owner_id: str = "local"):
        self.data_dir, self.memory_dir, self.owner_id = Path(data_dir), Path(memory_dir), owner_id
        self.db_path = self.data_dir / "scheduler.db"
        self._rule_journal = self.data_dir / f".rule-approval-{digest(owner_id)}.json"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with file_transaction(self.data_dir / ".bot-schema.lock"):
            SqliteRunStore(self.db_path)
            with self.connect() as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(_SCHEMA)
            self._migrate_run_budget()
            self._migrate_attentions()
            self._migrate_shared_capabilities()
        self.sessions = SessionStore(self.data_dir / "agent_sessions")
        self.decisions = DecisionStore(self.memory_dir, committed_cards=self._committed_card_decisions)

    def _migrate_run_budget(self):
        with self.connect(write=True) as db:
            if db.execute("SELECT 1 FROM bot_schema WHERE version=2").fetchone():
                return
            for row in db.execute("SELECT * FROM bots").fetchall():
                bot = {**dict(row), "spec": json.loads(row["spec"])}
                if bot["spec"].get("budget", {}).get("run_seconds") == 900:
                    continue
                db.execute("INSERT OR IGNORE INTO bot_revisions VALUES(?,?,?,?)", (bot["id"], bot["revision"], encode(bot), now()))
                bot["spec"].setdefault("budget", {})["run_seconds"] = 900
                self._save_bot(db, bot)
            db.execute("INSERT INTO bot_schema VALUES(2)")

    def _migrate_shared_capabilities(self):
        capabilities = primary_capabilities().model_dump()
        with self.connect(write=True) as db:
            if db.execute("SELECT 1 FROM bot_schema WHERE version=4").fetchone():
                return
            for row in db.execute("SELECT * FROM bots").fetchall():
                spec = json.loads(row["spec"])
                if spec.get("capabilities") == capabilities:
                    continue
                bot = {**dict(row), "spec": spec}
                db.execute("INSERT OR IGNORE INTO bot_revisions VALUES(?,?,?,?)",
                           (bot["id"], bot["revision"], encode(bot), now()))
                spec["capabilities"] = capabilities
                self._save_bot(db, bot)
            db.execute("INSERT INTO bot_schema VALUES(4)")

    def _migrate_attentions(self):
        """Replace legacy bot_requests with unified bot_attentions without losing existing rows."""
        with self.connect(write=True) as db:
            # An older executable can recreate the legacy table and add questions after migration.
            has_legacy = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bot_requests'").fetchone()
            if has_legacy:
                for row in db.execute("SELECT * FROM bot_requests").fetchall():
                    r = dict(row)
                    stamp = r["created_at"]
                    db.execute(
                        "INSERT OR IGNORE INTO bot_attentions(id,bot_id,work_id,run_id,kind,dedupe_key,revision,"
                        "title,question,choices,uncertainty,evidence_refs,payload,payload_sha256,expires_at,"
                        "state,answer,resolution,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,'','[]',NULL,NULL,NULL,?,?,NULL,?,?)",
                        (
                            r["id"],
                            r["bot_id"],
                            r.get("work_id"),
                            None,
                            "question",
                            f"legacy:{r['id']}",
                            r["revision"],
                            "需要你决定",
                            r["question"],
                            r["choices"],
                            r["state"],
                            r.get("answer"),
                            stamp,
                            stamp,
                        ),
                    )
                db.execute("DROP TABLE bot_requests")
            db.execute("INSERT OR IGNORE INTO bot_schema VALUES(3)")

    @contextmanager
    def connect(self, *, write=False):
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            if write or self._rule_journal.exists():
                db.execute("BEGIN IMMEDIATE")
                while self._rule_journal.exists():
                    # Serialize recovery with all Bot writers. Keep the journal until
                    # the command is known to be durable, including after a crash.
                    if not self._recover_rule_approval(db):
                        self._rule_journal.unlink()
                        break
                    db.commit()
                    db.execute("BEGIN IMMEDIATE")
                if not write:
                    db.commit()
            with calendar_root(self.data_dir):
                yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _primary_bot_id(self, db) -> str | None:
        row = db.execute("SELECT primary_bot_id FROM bot_owner_settings WHERE owner_id=?", (self.owner_id,)).fetchone()
        return row["primary_bot_id"] if row else None

    def ensure_primary_bot(self) -> str | None:
        """Idempotently provision the primary Chief Bot on first portal entry.

        Preserves existing user-created Bots untouched and stores an initialization
        receipt so archiving or replacing the primary Bot survives restart.
        """
        with self.connect(write=True) as db:
            setting = db.execute("SELECT * FROM bot_owner_settings WHERE owner_id=?", (self.owner_id,)).fetchone()
            if setting and setting["initialized"]:
                return setting["primary_bot_id"]
            stamp = now()
            bot_id = uuid4().hex
            spec = PRIMARY_BOT_SPEC.model_dump()
            db.execute(
                "INSERT INTO bots VALUES(?,?,?,?,?,?,?,?)",
                (bot_id, self.owner_id, 1, "active", f"bot-{bot_id}", encode(spec), stamp, stamp),
            )
            bot = self._bot(db, bot_id, primary_id=bot_id)
            db.execute("INSERT INTO bot_revisions VALUES(?,?,?,?)", (bot_id, 1, encode(bot), stamp))
            self._event(db, bot_id, "bot_created", f"primary-init:{self.owner_id}", {"is_primary": True}, state="consumed")
            db.execute(
                "INSERT INTO bot_owner_settings(owner_id,primary_bot_id,initialized,updated_at) VALUES(?,?,1,?) "
                "ON CONFLICT(owner_id) DO UPDATE SET primary_bot_id=excluded.primary_bot_id,initialized=1,updated_at=excluded.updated_at",
                (self.owner_id, bot_id, stamp),
            )
            return bot_id

    def primary_bot_id(self) -> str | None:
        with self.connect() as db:
            return self._primary_bot_id(db)

    def _bot(self, db, bot_id, *, primary_id: str | None = ...):
        row = db.execute("SELECT * FROM bots WHERE id=? AND owner_id=?", (bot_id, self.owner_id)).fetchone()
        if row is None:
            raise BotError("not_found", "找不到这位 Bot", 404)
        resolved_primary = self._primary_bot_id(db) if primary_id is ... else primary_id
        return {
            **dict(row),
            "spec": BotSpec.model_validate_json(row["spec"]).model_dump(),
            "is_primary": row["id"] == resolved_primary,
        }

    def _owned(self, db, table, bot_id, record_id):
        self._bot(db, bot_id)
        row = db.execute(f"SELECT * FROM {table} WHERE id=? AND bot_id=?", (record_id, bot_id)).fetchone()
        if row is None:
            raise BotError("not_found", "找不到这条记录", 404)
        return dict(row)

    def _command(self, db, request_id, payload):
        row = db.execute("SELECT * FROM bot_commands WHERE owner_id=? AND request_id=?", (self.owner_id, request_id)).fetchone()
        if row:
            if row["digest"] != digest(payload):
                raise BotError("request_conflict", "同一请求编号不能提交不同内容")
            return json.loads(row["result"])
        return None

    def _remember(self, db, request_id, payload, result):
        db.execute("INSERT INTO bot_commands VALUES(?,?,?,?)", (self.owner_id, request_id, digest(payload), encode(result)))
        return result

    def _event(self, db, bot_id, kind, key, payload, *, state="pending", created_at=None):
        return record_event(db, bot_id, kind, key, payload, state=state, created_at=created_at)

    def _publish(self, db, bot, message_id, role, content, **metadata):
        payload = {"role": role, "content": content, "message_id": message_id, "bot_id": bot["id"], **metadata}
        db.execute(
            "INSERT OR IGNORE INTO bot_outbox(id,bot_id,session_id,payload,created_at) VALUES(?,?,?,?,?)",
            (message_id, bot["id"], bot["main_session_id"], encode(payload), now()),
        )

    def create(self, request: CreateBot):
        payload = {"op": "create", **request.model_dump(mode="json")}
        with self.connect(write=True) as db:
            previous = self._command(db, request.request_id, payload)
            if previous is not None:
                return previous
            bot_id, stamp = uuid4().hex, now()
            spec = BotSpec.model_validate(request.model_dump(exclude={"request_id"})).model_dump()
            spec["capabilities"] = primary_capabilities().model_dump()
            db.execute("INSERT INTO bots VALUES(?,?,?,?,?,?,?,?)", (bot_id, self.owner_id, 1, "active", f"bot-{bot_id}", encode(spec), stamp, stamp))
            bot = self._bot(db, bot_id)
            db.execute("INSERT INTO bot_revisions VALUES(?,?,?,?)", (bot_id, 1, encode(bot), stamp))
            self._event(db, bot_id, "bot_created", request.request_id, {}, state="consumed")
            return self._remember(db, request.request_id, payload, bot)

    def list(self):
        with self.connect() as db:
            primary_id = self._primary_bot_id(db)
            result = []
            rows = db.execute("SELECT id FROM bots WHERE owner_id=? ORDER BY created_at", (self.owner_id,)).fetchall()
            for row in rows:
                bot = self._bot(db, row[0], primary_id=primary_id)
                counts = {r["state"]: r["count"] for r in db.execute("SELECT state,COUNT(*) AS count FROM bot_work_items WHERE bot_id=? GROUP BY state", (bot["id"],))}
                open_attentions = db.execute(
                    f"SELECT COUNT(*) FROM bot_attentions WHERE bot_id=? AND state IN {_PENDING_ATTENTION_STATES}",
                    (bot["id"],),
                ).fetchone()[0]
                latest = db.execute("SELECT payload,created_at FROM bot_outbox WHERE bot_id=? AND state='delivered' ORDER BY created_at DESC LIMIT 20", (bot["id"],)).fetchall()
                activity = next(({"content": json.loads(r["payload"])["content"], "created_at": r["created_at"]} for r in latest if json.loads(r["payload"])["role"] == "assistant"), None)
                result.append({**bot, "work_counts": counts, "pending_attention_count": open_attentions, "activity": activity})
            result.sort(key=lambda item: (0 if item["is_primary"] else 1, item["created_at"]))
            return result

    def has_pending_attention(self) -> bool:
        with self.connect() as db:
            return db.execute(
                "SELECT 1 FROM bot_attentions a JOIN bots b ON b.id=a.bot_id WHERE b.owner_id=? "
                f"AND b.lifecycle<>'archived' AND a.state IN {_PENDING_ATTENTION_STATES} "
                "AND (a.expires_at IS NULL OR a.expires_at>?) LIMIT 1",
                (self.owner_id, now()),
            ).fetchone() is not None

    def get(self, bot_id):
        with self.connect() as db:
            return self._bot(db, bot_id)

    def _save_bot(self, db, bot):
        bot["revision"] += 1
        bot["updated_at"] = now()
        from trade_compass_agent.bots.intraday_watch import resume_observation

        resume_observation(db, bot)
        db.execute(
            "UPDATE bots SET revision=?,lifecycle=?,spec=?,updated_at=? WHERE id=?",
            (bot["revision"], bot["lifecycle"], encode(bot["spec"]), bot["updated_at"], bot["id"]),
        )
        db.execute("INSERT INTO bot_revisions VALUES(?,?,?,?)", (bot["id"], bot["revision"], encode(bot), now()))
        self._event(db, bot["id"], "bot_updated", f"revision:{bot['revision']}", {}, state="consumed")

    def update(self, bot_id, request: UpdateBot):
        payload = {"op": "update", "bot": bot_id, **request.model_dump(mode="json")}
        with self.connect(write=True) as db:
            bot = self._bot(db, bot_id)
            previous = self._command(db, request.request_id, payload)
            if previous is not None:
                return previous
            self._revision(bot, request.expected_revision)
            bot["spec"] = BotSpec.model_validate(request.model_dump(exclude={"request_id", "expected_revision"})).model_dump()
            bot["spec"]["capabilities"] = primary_capabilities().model_dump()
            self._save_bot(db, bot)
            return self._remember(db, request.request_id, payload, bot)

    @staticmethod
    def _revision(record, expected):
        if record["revision"] != expected:
            raise BotError("revision_conflict", "记录已更新，请保留草稿并查看最新内容")

    def _prepare_sources(self, sources):
        prepared = []
        for source in sources:
            if source.media_type.startswith("text/"):
                if len(source.content) > TEXT_SOURCE_LIMIT:
                    raise BotError("source_too_large", "文本资料超过 20 万字，请拆分后上传", 422)
                prepared.append((source, None, None))
                continue
            try:
                raw = base64.b64decode(source.content.split(";base64,")[-1], validate=True)
            except ValueError as exc:
                raise BotError("invalid_source", "附件编码无效", 422) from exc
            if len(raw) > 2 * 1024 * 1024:
                raise BotError("source_too_large", "附件超过 2 MB，请缩小后上传", 422)
            if source.media_type == "application/pdf":
                from trade_compass_agent.runtime.pdf_evidence import extract_pdf

                extracted = extract_pdf(raw, max_chars=100000)
                if extracted["status"] == "unavailable":
                    raise BotError("unreadable_source", "PDF 未读成功，可能需要 OCR。请提供可读取的文字或原图。", 422)
                content = "\n\n".join(f"[第 {p['page']} 页]\n{p['text']}" for p in extracted["pages"])
            else:
                import io
                from PIL import Image

                try:
                    with Image.open(io.BytesIO(raw)) as image:
                        if image.format not in {"PNG", "JPEG", "WEBP"} or getattr(image, "is_animated", False):
                            raise ValueError("unsupported image")
                        image.verify()
                except (OSError, ValueError, SyntaxError) as exc:
                    raise BotError("invalid_image", "请上传有效的静态 PNG、JPEG 或 WebP 图片", 422) from exc
                content = "[图片原件：" + source.name + "] 图片需通过视觉模型读取，不能把这个占位说明当作图片内容。"
                extracted = {"status": "requires_vision"}
            prepared.append((source.model_copy(update={"content": content}), raw, extracted))
        return prepared

    def _store_sources(self, db, bot_id, sources, *, announce=True, recovered_id=None):
        ids = []
        for source, raw, extracted in sources:
            checksum = hashlib.sha256(source.content.encode()).hexdigest()
            source_id = recovered_id or uuid4().hex
            relative = f"bots/{bot_id}/sources/{source_id}.txt"
            atomic_write(self.data_dir / relative, source.content)
            db.execute(
                "INSERT INTO bot_sources VALUES(?,?,?,?,?,?,?,?,?)",
                (source_id, bot_id, source.collection, source.logical_id or source.name, source.name, checksum, relative, source.media_type, now()),
            )
            if raw is not None:
                original = f"bots/{bot_id}/sources/{source_id}.asset"
                target = self.data_dir / original
                temporary = target.with_suffix(".tmp")
                temporary.write_bytes(raw)
                temporary.replace(target)
                db.execute("INSERT INTO bot_source_assets VALUES(?,?,?,?)", (source_id, original, hashlib.sha256(raw).hexdigest(), encode(extracted)))
            ids.append(source_id)
            if not announce:
                continue
            self._event(
                db,
                bot_id,
                "source_changed",
                f"source:{source.collection}:{source.logical_id or source.name}:{checksum}",
                {"source_id": source_id, "collection": source.collection, "sha256": checksum},
                state="observed",
            )
        return ids

    def _read_main(self, session_id):
        """Do not repair or replace a published transcript while reading it."""
        try:
            session = self.sessions.get(session_id)
            index = {}
            for message in session.messages if session else ():
                key = message.message_id
                if key is not None:
                    if not isinstance(key, str) or key in index:
                        return None, None
                    index[key] = message
            return session, index
        except (AttributeError, KeyError, OSError, TypeError, ValueError, OverflowError):
            return None, None

    def _conversation(self, db, bot, *, history=None):
        from trade_compass_agent.bots.discovery_delivery import check_receipts, receipts

        # Read receipts before the file. A simultaneous append may add to the transcript.
        if history is None:
            history = receipts(db, bot["id"])
        session_id = bot["main_session_id"]
        session, index = self._read_main(session_id)
        if index is None:
            return None, "unreadable_message"
        check_receipts(self, history, {session_id: index})
        issues = {"research-" + key: r["status"] for key, r in history.items()
                  if "recorded_delivery" in r and r["session"] == session_id}
        if issues:
            if session:
                session.messages = [m for m in session.messages if m.message_id not in issues]
            return session, "unreadable_message" if "unreadable_message" in issues.values() else "missing_message"
        if not (session and session.messages) and db.execute(
            "SELECT 1 FROM bot_outbox WHERE bot_id=? AND session_id=? AND state='delivered' LIMIT 1",
            (bot["id"], session_id),
        ).fetchone():
            return session, "missing_message"
        return session, None

    def send(self, bot_id, request: MessageInput, *, actor="web", device_id=None):
        payload = {"op": "message", "bot": bot_id, **request.model_dump(mode="json")}
        if request.task_context is None:
            payload.pop("task_context")
        specialist_id = request.specialist_id
        if specialist_id is None:
            payload.pop("specialist_id")
        if not request.specialist_mentions:
            payload.pop("specialist_mentions")
        if (specialist_id or request.specialist_mentions) and actor not in {"web", "mobile_pwa"}:
            raise BotError("unauthorized_surface", "请在桌面 Web 或已配对手机 PWA 点名 Bot", 403)
        reply = request.reply_to_question
        if reply is None:
            payload.pop("reply_to_question")
        elif actor not in {"web", "mobile_pwa"}:
            raise BotError("unauthorized_surface", "请在桌面 Web 或已配对手机 PWA 回复", 403)
        with self.connect() as db:
            bot = self._bot(db, bot_id)
            previous = self._command(db, request.request_id, payload)
            if previous is not None:
                return previous
            if self._conversation(db, bot)[1]:
                raise BotError("history_unavailable", "主对话记录暂不可用，请恢复记录后再发送")
        sources = list(request.sources)
        if request.task_context:
            from trade_compass_agent.bots.task_context import task_source
            from trade_compass_agent.ops.task_workspace import TaskWorkspaceError

            try:
                sources.append(SourceInput(**task_source(self.data_dir, request.task_context)))
            except TaskWorkspaceError as exc:
                raise BotError("task_context_unavailable", str(exc), 409) from exc
        task_context = request.task_context.model_dump() if request.task_context else None
        prepared = self._prepare_sources([SourceInput(name="用户消息", content=request.content, collection="conversation", logical_id=request.request_id), *sources])
        with self.connect(write=True) as db:
            bot = self._bot(db, bot_id)
            previous = self._command(db, request.request_id, payload)
            if previous is not None:
                return previous
            if bot["lifecycle"] == "archived":
                raise BotError("archived", "恢复 Bot 后可以继续交流")
            mention = {}
            if specialist_id or request.specialist_mentions:
                if not bot["is_primary"] or bot["lifecycle"] != "active":
                    raise BotError("specialist_unavailable", "请在启用的主 Bot 对话里选择 Bot")
                seat_ids = [specialist_id] if specialist_id else [item.id for item in request.specialist_mentions]
                seats = {}
                for seat_id in dict.fromkeys(seat_ids):
                    specialist = self._bot(db, seat_id)
                    if specialist["is_primary"] or specialist["lifecycle"] != "active":
                        raise BotError("specialist_unavailable", "点名的 Bot 已停用或不可用，请重新选择")
                    seats[seat_id] = {"id": seat_id, "name": specialist["spec"]["name"]}
                if specialist_id:
                    mention = {"specialist": seats[specialist_id]}
                else:
                    end = 0
                    mentions = []
                    for item in request.specialist_mentions:
                        seat = seats[item.id]
                        label = "@" + seat["name"]
                        if item.start < end or not request.content.startswith(label, item.start):
                            raise BotError("specialist_changed", "点名的 Bot 已变更，请重新选择", 409)
                        mentions.append({**seat, "start": item.start})
                        end = item.start + len(label)
                    mention = {"specialist_mentions": mentions}
            question = self._reply_target(db, bot_id, reply) if reply else None
            work_id = question["work_id"] if question else request.work_id
            work_revision = None
            if work_id:
                work = self._owned(db, "bot_work_items", bot_id, work_id)
                if question is None:
                    self._revision(work, request.expected_work_revision)
                if work["state"] in {"cancelled", "completed"}:
                    raise BotError("work_closed", "这项工作已结束，请交办新的工作")
                self._revise_work(db, work, request.content)
                work_revision = work["revision"]
            if question:
                stamp = now()
                resolution = {
                    "actor": actor, "device_id": device_id, "decision": "answer",
                    "answer": request.content, "resolved_at": stamp,
                }
                db.execute(
                    "UPDATE bot_attentions SET state='resolved',answer=?,resolution=?,revision=revision+1,updated_at=? WHERE id=?",
                    (request.content, encode(resolution), stamp, question["id"]),
                )
            source_ids = self._store_sources(db, bot_id, prepared)
            origin = None
            if question and not work_id:
                row = db.execute(
                    "SELECT e.id FROM bot_runs r JOIN bot_events e ON e.id=r.event_id "
                    "WHERE r.run_id=? AND r.bot_id=? AND e.bot_id=r.bot_id AND e.kind='user_message'",
                    (question["run_id"], bot_id),
                ).fetchone()
                origin = row["id"] if row else None
            from trade_compass_agent.bots.discovery_chat import bind
            reference = bind(self, db, bot, request)
            event_id = self._event(
                db,
                bot_id,
                "user_message",
                request.request_id,
                {"content": request.content, "source_ids": source_ids, "work_id": work_id, **mention, **reference,
                 **({"question": question["question"], "attention_id": question["id"]} if question else {}),
                 **({"clarifies_event_id": origin} if origin else {}),
                 **({"work_revision": work_revision} if work_revision else {}), **({"task_context": task_context} if task_context else {})},
                state="consumed" if question and work_id else "pending",
            )
            message_id = f"input:{event_id}"
            self._publish(
                db,
                bot,
                message_id,
                "user",
                request.content,
                source_ids=source_ids,
                **mention,
                work_id=work_id,
                **({"reply_to_question": question["id"]} if question else {}),
                **({"task_context": task_context} if task_context else {}),
            )
            result = {"event_id": event_id, "message_id": message_id, "state": "queued", "source_ids": source_ids}
            self._remember(db, request.request_id, payload, result)
        self.flush_outbox()
        return result

    def _reply_target(self, db, bot_id, reply):
        question = self._owned(db, "bot_attentions", bot_id, reply.attention_id)
        if question["kind"] != "question":
            raise BotError("invalid_reply_target", "只能回复 Bot 提出的普通问题", 422)
        if question["state"] != "open":
            raise BotError("request_closed", "这个问题已结束，请在对话中查看最新进展")
        if question["expires_at"] and question["expires_at"] <= now():
            raise BotError("attention_expired", "这个问题已过期，请在对话中查看最新进展")
        self._revision(question, reply.expected_revision)
        return question

    def _clarification_inputs(self, db, bot_id, payload):
        """Find the user messages that led to the current clarification, oldest first."""
        inputs = [payload]
        previous = payload.get("clarifies_event_id")
        seen = set()
        while previous and previous not in seen:
            seen.add(previous)
            row = db.execute(
                "SELECT payload FROM bot_events WHERE bot_id=? AND id=? AND kind='user_message'",
                (bot_id, previous),
            ).fetchone()
            if row is None:
                break
            item = json.loads(row["payload"])
            if item.get("taint") == "external":
                break
            inputs.append({**item, "event_id": previous})
            previous = item.get("clarifies_event_id")
        return inputs[::-1]

    def _revise_work(self, db, work, content):
        from trade_compass_agent.bots.delegation import for_work

        if for_work(db, work["id"]):
            raise BotError("delegation_scope", "如需补充专员研究，请停止原委派后重新交办。")
        if self._queue_state(db, work["id"]) == "close_queued":
            raise BotError("close_review_scope", "如需修改复查命题，请重新交办并确认。")
        cascades.withdraw_timers(db, work["id"], keep_recurring=True)
        db.execute("UPDATE bot_work_event_batches SET state='pending' WHERE work_id=? AND state='attached'", (work["id"],))
        work["revision"] += 1
        work["objective"] += "\n\n用户补充：" + content
        work["state"], work["updated_at"] = "queued", now()
        db.execute(
            "UPDATE bot_work_items SET revision=?,objective=?,state='queued',updated_at=? WHERE id=?",
            (work["revision"], work["objective"], work["updated_at"], work["id"]),
        )
        db.execute("INSERT INTO bot_work_revisions VALUES(?,?,?,?)", (work["id"], work["revision"], encode(work), now()))
        db.execute("UPDATE bot_attentions SET state='superseded',updated_at=? WHERE work_id=? AND state='open' AND kind='question'", (now(), work["id"]))
        self._event(db, work["bot_id"], "work_plan_revised", f"plan-revised:{work['id']}:{work['revision']}",
                    {"work_id": work["id"], "work_revision": work["revision"]}, state="consumed")

    def work_input(self, bot_id, work_id):
        """Reconstruct user instructions from authoritative events, never a plan."""
        with self.connect() as db:
            work = self._owned(db, "bot_work_items", bot_id, work_id)
            events = [dict(row) for row in db.execute("SELECT * FROM bot_events WHERE bot_id=? ORDER BY seq", (bot_id,))]
            linked = {json.loads(row["payload"])["event_id"] for row in events if row["kind"] == "work_instruction" and json.loads(row["payload"]).get("work_id") == work_id}
            instructions, source_ids = [], []
            for event in events:
                payload = json.loads(event["payload"])
                if event["kind"] == "discovery_input" and (
                        event["state"] != "consumed" or payload["work_revision"] != work["revision"]):
                    continue
                original = event["id"] == work["origin_event_id"]
                if not (original or event["id"] in linked or payload.get("work_id") == work_id):
                    continue
                if event["kind"] in {"user_message", "workflow_assignment"} and payload.get("taint") != "external":
                    for item in self._clarification_inputs(db, bot_id, {**payload, "event_id": event["id"]}):
                        instructions.append({"event_id": item["event_id"], "content": item["content"], "question": item.get("question")})
                        source_ids.extend(item.get("source_ids", []))
                else:
                    source_ids.extend(payload.get("source_ids", []))
            responsibility = None
            if work["responsibility_id"]:
                row = self._owned(db, "bot_responsibilities", bot_id, work["responsibility_id"])
                responsibility = json.loads(row["spec"])["objective"]
        order = {event["id"]: event["seq"] for event in events}
        distinct = {item["event_id"]: item for item in instructions}
        instructions = sorted(distinct.values(), key=lambda item: order[item["event_id"]])
        return {"instructions": instructions, "responsibility": responsibility, "source_ids": list(dict.fromkeys(source_ids))}

    @staticmethod
    def _format_attention(row: dict, stamp: str) -> dict:
        record = dict(row)
        if record["kind"] == "skill":
            record["state"] = {"skill_review": "open", "skill_applying": "applying", "skill_save_paused": "save_paused"}.get(
                record["state"], record["state"],
            )
        if record["state"] == "delegation_review":
            record["state"] = "open"
        for field_name in ("choices", "evidence_refs", "payload", "resolution"):
            if record.get(field_name):
                record[field_name] = json.loads(record[field_name])
            elif field_name in {"choices", "evidence_refs"}:
                record[field_name] = []
        if record["kind"] == "order_card" and isinstance(record["payload"], dict) and isinstance(record["payload"].get("symbol"), str):
            from trade_compass_agent.bots.orders import display_order_title
            from trade_compass_agent.portfolio.market_rules import security_quantity_unit

            record["quantity_unit"] = security_quantity_unit(record["payload"]["symbol"])
            record["title"] = display_order_title(record["title"], record["payload"])
            if _order_deadline_reached(record, stamp):
                record["deadline_reached"] = True
        return record

    def snapshot(self, bot_id, *, config=None, message_request_id: str | None = None):
        from trade_compass_agent.bots import discovery_book
        from trade_compass_agent.bots.labs import snapshot_lab
        from trade_compass_agent.bots.model_recovery import status as model_probe_status

        receipt_message_id = None
        with self.connect() as db:
            bot = self._bot(db, bot_id)
            result = {"bot": bot}
            if discovery_book.exists(db, bot_id):
                result["has_discovery"] = True
            if message_request_id is not None:
                receipt = db.execute(
                    "SELECT 'input:' || e.id FROM bot_commands c "
                    "JOIN bot_events e ON e.id=json_extract(c.result,'$.event_id') "
                    "WHERE c.owner_id=? AND c.request_id=? AND e.bot_id=? AND e.kind='user_message' "
                    "AND e.dedupe_key=c.request_id AND json_extract(c.result,'$.message_id')='input:' || e.id",
                    (self.owner_id, message_request_id, bot_id),
                ).fetchone()
                if receipt:
                    receipt_message_id = receipt[0]
            discovery_links, work_references = {}, set()
            if result.get("has_discovery"):
                for link in db.execute("SELECT payload,state FROM bot_events WHERE bot_id=? "
                                       "AND kind='discovery_input' ORDER BY seq DESC", (bot_id,)):
                    ref = json.loads(link["payload"])
                    work_references.update(ref["source_ids"])
                    discovery_links.setdefault(ref["work_id"], []).append(dict(
                        report_id=ref["report_id"], study_id=ref["study_id"], day=ref["day"],
                        revision=ref["work_revision"], pending=link["state"] == "deferred"))
            followup_history = cascades.work_history(db, bot_id)
            watches = {row["work_id"]: row for row in db.execute(
                "SELECT work_id,work_revision,status FROM bot_intraday_watches WHERE bot_id=?", (bot_id,),
            )}
            tracking_times = dict(db.execute(
                "SELECT work_id,next_due_at FROM bot_triggers WHERE bot_id=? AND enabled=1 "
                "AND work_id IS NOT NULL AND json_extract(spec,'$.kind')='daily'", (bot_id,),
            ))
            close_states = {
                row["work_id"]: {"day": row["day"], "state": row["state"], "version": row["version"]}
                for row in db.execute(
                    "SELECT c.work_id,c.day,c.state,c.version FROM bot_close_checks c "
                    "JOIN bot_work_items w ON w.id=c.work_id WHERE w.bot_id=?", (bot_id,),
                )
            }
            delegation_work = dict(db.execute(
                "SELECT main_work_id,state FROM bot_delegations WHERE main_bot_id=? "
                "UNION ALL SELECT child_work_id,state FROM bot_delegations WHERE specialist_bot_id=?", (bot_id, bot_id),
            ))
            work_verification = dict(db.execute(
                "SELECT w.id, (SELECT json_extract(e.payload,'$.verification_status') "
                "FROM bot_runs r JOIN bot_events e ON e.bot_id=r.bot_id AND e.dedupe_key='result:' || r.run_id "
                "WHERE r.bot_id=w.bot_id AND r.work_id=w.id AND r.work_revision=w.revision "
                "AND e.kind='work_updated' ORDER BY e.seq DESC LIMIT 1) "
                "FROM bot_work_items w WHERE w.bot_id=? AND w.state='completed'",
                (bot_id,),
            ))
            for key, table in (
                ("work", "bot_work_items"),
                ("responsibilities", "bot_responsibilities"),
                ("artifacts", "bot_artifacts"),
                ("sources", "bot_sources"),
                ("memory", "bot_memories"),
            ):
                records = [dict(r) for r in db.execute(f"SELECT * FROM {table} WHERE bot_id=? ORDER BY created_at DESC", (bot_id,))]
                for record in records:
                    for field_name in ("spec", "source_refs"):
                        if field_name in record and record[field_name] is not None:
                            record[field_name] = json.loads(record[field_name])
                    record.pop("path", None)
                    if key == "work" and record["state"] in {"close_queued", "delegation_queued"}:
                        record["state"] = "queued"
                    if key == "work" and record["state"] == "delegation_active":
                        record["state"] = "active"
                    if key == "work" and record["id"] in delegation_work:
                        record["delegation_state"] = delegation_work[record["id"]]
                    if key == "work" and record["id"] in close_states:
                        record["close_review"] = close_states[record["id"]]
                    if key == "work" and record["id"] in followup_history:
                        record["has_followup_history"] = True
                    if key == "work" and (watch := watches.get(record["id"])) and record["revision"] == watch["work_revision"]:
                        record["intraday_watch_status"] = watch["status"]
                    if key == "sources" and record["id"] in work_references:
                        record["work_reference"] = True
                    if key == "work" and record["id"] in discovery_links:
                        record["discovery_links"] = discovery_links[record["id"]]
                    if key == "work" and record["id"] in tracking_times:
                        record["next_review_at"] = tracking_times[record["id"]]
                    if key == "work" and record.get("origin_event_id"):
                        origin = db.execute("SELECT payload FROM bot_events WHERE id=? AND bot_id=?", (record["origin_event_id"], bot_id)).fetchone()
                        if origin and (reference := json.loads(origin["payload"]).get("task_context")):
                            record["task_context"] = reference
                            artifact = db.execute(
                                "SELECT evidence_state FROM bot_artifacts WHERE work_id=? AND bot_id=? ORDER BY created_at DESC LIMIT 1",
                                (record["id"], bot_id),
                            ).fetchone()
                            if artifact:
                                record["evidence_state"] = artifact["evidence_state"]
                    if key == "work" and work_verification.get(record["id"]) == "incomplete":
                        record["evidence_state"] = "partial"
                    if key == "responsibilities" and record["spec"].get("trigger", {}).get("kind") == "work_events":
                        subscription = db.execute(
                            "SELECT problem FROM bot_work_subscriptions WHERE responsibility_id=?", (record["id"],),
                        ).fetchone()
                        if subscription and subscription["problem"]:
                            record["subscription_problem"] = subscription["problem"]
                result[key] = records
            attention_read_at = now()
            attentions = [
                self._format_attention(dict(r), attention_read_at)
                for r in db.execute("SELECT * FROM bot_attentions WHERE bot_id=? ORDER BY COALESCE(expires_at,'9999'), created_at DESC", (bot_id,))
            ]
            result["attentions"] = attentions
            lab_rows = [dict(r) for r in db.execute("SELECT * FROM bot_labs WHERE bot_id=? ORDER BY created_at DESC", (bot_id,))]
            result["labs"] = []
            for lab in lab_rows:
                try:
                    result["labs"].append(snapshot_lab(self, bot_id, lab))
                except (OSError, ValueError, KeyError, TypeError):
                    result.setdefault("unavailable_labs", []).append({"id": lab["id"], "name": lab["name"], "work_id": lab["work_id"]})
            result["runs"] = [
                self._snapshot_run(r)
                for r in db.execute(
                    "SELECT (SELECT activity FROM bot_run_activity WHERE run_id=r.run_id) AS activity,"
                    "r.run_id,r.work_id,r.purpose,r.execution_session_id,j.status,j.created_at,j.finished_at,j.error,j.message "
                    "FROM bot_runs r JOIN job_runs j ON j.id=r.run_id WHERE r.bot_id=? ORDER BY j.created_at DESC LIMIT 60",
                    (bot_id,),
                )
            ]
            budget = self._run_allowance(db, bot)
            used, reset_at = budget["used"], budget["reset_at"]
            retry = db.execute("SELECT MIN(retry_after) FROM bot_runs WHERE bot_id=? AND retry_after>?", (bot_id, now())).fetchone()[0]
            stamp = now()
            limited = self._model_limited_until(db, config, stamp)
            result["execution"] = {
                "runs_used": used,
                "daily_limit": bot["spec"]["budget"]["runs_per_day"],
                "reset_at": reset_at,
                "retry_after": retry,
                "limited_until": limited,
                "model_probe": model_probe_status(db, self._model_scope(config), stamp) if limited else None,
                "budget_exhausted": False,  # Compatibility for older clients.
            }
            result["cursor"] = db.execute("SELECT COALESCE(MAX(seq),0) FROM bot_events WHERE bot_id=?", (bot_id,)).fetchone()[0]
            session, issue = self._conversation(db, bot)
            if issue:
                result["conversation_issue"] = issue
        result["decisions"] = self.decisions.list_records()
        result["messages"] = [self.sessions._message_payload(m, m.timestamp or datetime.now()) for m in session.messages] if session else []
        if message_request_id is not None:
            # Confirm delivery only once the same response can show the published message.
            visible = receipt_message_id is not None and any(
                message["role"] == "user" and message.get("message_id") == receipt_message_id
                for message in result["messages"]
            )
            result["message_receipt"] = (
                {"request_id": message_request_id, "message_id": receipt_message_id} if visible else None
            )
        return result

    def attention_target(self, attention_id: str) -> dict:
        with self.connect() as db:
            row = db.execute(
                "SELECT a.bot_id FROM bot_attentions a JOIN bots b ON b.id=a.bot_id WHERE a.id=? AND b.owner_id=?",
                (attention_id, self.owner_id),
            ).fetchone()
            if not row:
                raise BotError("not_found", "找不到这张卡片", 404)
            return {"bot_id": row["bot_id"], "attention_id": attention_id}

    def attention_reminder_deadline(self, attention_id: str, message_id: str, deadline: float) -> float | None:
        with self.connect() as db:
            card = db.execute(
                "SELECT a.run_id,a.state,a.expires_at,b.lifecycle FROM bot_attentions a "
                "JOIN bots b ON b.id=a.bot_id WHERE a.id=? AND b.owner_id=?",
                (attention_id, self.owner_id),
            ).fetchone()
        if card is None:
            return None
        # Only the opening message asks for a decision. Later results can
        # point to the same card even after it has been handled.
        if not card["run_id"] or message_id != f"result:{card['run_id']}":
            return deadline
        if card["lifecycle"] == "archived" or card["state"] not in {"open", "skill_review", "delegation_review"}:
            return None
        if card["expires_at"]:
            return min(deadline, datetime.fromisoformat(card["expires_at"]).timestamp())
        return deadline

    def labs(self, bot_id: str, lab_id: str | None = None, *, config=None) -> dict:
        from trade_compass_agent.bots.labs import read_labs
        from trade_compass_agent.runtime.market_stack import MarketStack

        return read_labs(self, bot_id, stack=MarketStack.from_config(config) if lab_id else None, lab_id=lab_id)

    def events(self, bot_id, after=0):
        with self.connect() as db:
            self._bot(db, bot_id)
            rows = [dict(r) for r in db.execute("SELECT * FROM bot_events WHERE bot_id=? AND seq>? ORDER BY seq LIMIT 200", (bot_id, after))]
            for row in rows:
                row["payload"] = json.loads(row["payload"])
            return rows

    def why(self, bot_id: str, *, event_id: str | None = None, before: int | None = None, work_id: str | None = None,
            day: str | None = None, suppressed: bool = False, responsibility_id: str | None = None):
        from trade_compass_agent.bots.observations import replay
        from trade_compass_agent.bots import why

        if sum(value is not None for value in (event_id, work_id, day, responsibility_id)) + suppressed > 1 or (work_id is not None and before is not None):
            raise BotError("invalid_replay_selection", "请在去向查询中选择一种查询方式", 422)
        if suppressed:
            return why.suppressed_index(self, bot_id, before)
        if day is not None:
            return why.date_index(self, bot_id, day, before)
        if work_id is not None or event_id is not None:
            return why.replay(self, bot_id, event_id=event_id, work_id=work_id, before=before)
        return replay(self, bot_id, before=before, responsibility_id=responsibility_id)

    def change_price_alerts(self, bot_id, responsibility_id, request):
        from trade_compass_agent.bots.observations import change_alerts

        return change_alerts(self, bot_id, responsibility_id, request)

    def change_price_analysis(self, bot_id, responsibility_id, request):
        from trade_compass_agent.bots.price_analysis import change

        return change(self, bot_id, responsibility_id, request)

    def change_observation_alerts(self, bot_id, responsibility_id, request):
        from trade_compass_agent.bots.announcement_alerts import change
        from trade_compass_agent.bots import risk_observations

        with self.connect() as db:
            duty = self._owned(db, "bot_responsibilities", bot_id, responsibility_id)
        kind = json.loads(duty["spec"])["trigger"]["kind"]
        if kind == "holding_announcements":
            return change(self, bot_id, responsibility_id, request)
        if kind == "holding_suspension":
            from trade_compass_agent.bots.suspension_alerts import change

            return change(self, bot_id, responsibility_id, request)
        if kind in risk_observations.KINDS:
            return risk_observations.change_alerts(self, bot_id, responsibility_id, request)
        return self.change_price_alerts(bot_id, responsibility_id, request)

    def announcement_target(self, review_id):
        from trade_compass_agent.bots.announcement_alerts import target

        return target(self, review_id)

    def suspension_target(self, event_id):
        from trade_compass_agent.bots.suspension_alerts import target

        return target(self, event_id)

    def validate_study_references(self, db, bot_id, study):
        for index, item in enumerate(study.claims, start=1):
            try:
                source = self._owned(db, "bot_sources", bot_id, item.source_id)
                original = self._read_verified(source)
            except BotError as exc:
                raise BotError(exc.code, f"第 {index} 条观点的原始资料不可核对：{exc}", exc.status) from exc
            except (OSError, UnicodeError) as exc:
                raise BotError("source_unavailable", f"第 {index} 条观点的原始资料无法读取", 422) from exc
            if item.quote not in original:
                raise BotError("invalid_evidence", f"第 {index} 条观点的引文无法在原始资料中找到")
            for experiment_id in item.experiment_ids:
                receipt = db.execute(
                    "SELECT receipt FROM bot_operations o JOIN bot_runs r ON r.run_id=o.run_id WHERE o.id=? AND r.bot_id=? AND o.state='completed'",
                    (experiment_id, bot_id),
                ).fetchone()
                if not receipt:
                    raise BotError("invalid_evidence", "验证回执不存在或不属于这位 Bot")
                evidence = json.loads(receipt["receipt"])
                if evidence.get("claim_id") != item.id or evidence.get("source_id") != item.source_id:
                    raise BotError("invalid_evidence", "验证回执与观点或原文不匹配")
                if item.assessment in {"supported", "contradicted"} and (evidence.get("is_sample") or evidence.get("status") == "no_events"):
                    raise BotError("invalid_evidence", "样例数据或没有事件样本不能支持投资判断")
            if item.testability == "quantifiable" and item.assessment in {"supported", "contradicted"} and not item.experiment_ids:
                raise BotError("missing_experiment", "量化判断需要实际验证回执")

    def read_source(self, bot_id, source_id, *, claim=None):
        with self.connect() as db:
            record = self._owned(db, "bot_sources", bot_id, source_id)
            if claim is not None and record["collection"] == "discovery_reference":
                # A user-provided attachment may have the same collection. Only the server event binds it.
                bound = db.execute(
                    "SELECT 1 FROM bot_events WHERE bot_id=? AND kind='discovery_input' "
                    "AND EXISTS (SELECT 1 FROM json_each(payload,'$.source_ids') WHERE value=?)",
                    (bot_id, source_id),
                ).fetchone()
                if bound and not any(source_id in ref["source_ids"] for ref in claim.get("discovery_inputs", [])):
                    raise BotError("scope_violation", "这份判断未附入本轮工作。", 403)
            asset = db.execute("SELECT extraction FROM bot_source_assets WHERE source_id=?", (source_id,)).fetchone()
            # The first source of an authenticated message is written by the server.
            # A client's attachment can supply its own collection and logical_id.
            authored = record["collection"] == "conversation" and db.execute(
                "SELECT 1 FROM bot_events WHERE bot_id=? AND dedupe_key=? "
                "AND kind IN ('user_message','attention_resolved') "
                "AND COALESCE(json_extract(payload,'$.taint'),'internal')!='external' "
                "AND json_extract(payload,'$.source_ids[0]')=?",
                (bot_id, record["logical_id"], source_id),
            ).fetchone()
        return {**record, "authority": "user_input" if authored else "evidence",
                "content": self._read_verified(record), "extraction": json.loads(asset[0]) if asset else None}

    def record_evidence_read(self, claim, source_id):
        with self.connect(write=True) as db:
            if not self._valid(db, claim):
                raise BotError("stale_run", "执行状态已失效")
            self._owned(db, "bot_sources", claim["bot"]["id"], source_id)
            db.execute("INSERT OR IGNORE INTO bot_evidence_reads VALUES(?,?,?)", (claim["run_id"], source_id, now()))
        claim["taint"] = "external"

    def archive_evidence(self, claim, name, raw):
        bot_id = claim["bot"]["id"]
        key = hashlib.sha256(raw.encode()).hexdigest()
        with self.connect(write=True) as db:
            if not self._valid(db, claim):
                raise BotError("stale_run", "执行状态已失效")
            source = db.execute(
                "SELECT id FROM bot_sources WHERE bot_id=? AND collection='external' AND logical_id=? AND sha256=? ORDER BY created_at LIMIT 1",
                (bot_id, key, key),
            ).fetchone()
            if source:
                source_id = source["id"]
            else:
                data = SourceInput(name=name, content=raw, collection="external", logical_id=key)
                source_id = self._store_sources(db, bot_id, [(data, None, None)], announce=False)[0]
            db.execute("INSERT OR IGNORE INTO bot_evidence_reads VALUES(?,?,?)", (claim["run_id"], source_id, now()))
        claim["taint"] = "external"
        return source_id

    def image_attachments(self, bot_id, source_ids, *, claim=None):
        attachments = []
        evidence_ids = []
        with self.connect() as db:
            for source_id in source_ids:
                source = self._owned(db, "bot_sources", bot_id, source_id)
                if not source["media_type"].startswith("image/"):
                    continue
                asset = db.execute("SELECT * FROM bot_source_assets WHERE source_id=?", (source_id,)).fetchone()
                raw_path = self.data_dir / asset["path"]
                if not raw_path.resolve().is_relative_to(self.data_dir.resolve() / "bots" / bot_id):
                    raise BotError("invalid_source", "图片资料路径不可用", 422)
                raw = raw_path.read_bytes()
                if hashlib.sha256(raw).hexdigest() != asset["sha256"]:
                    raise BotError("invalid_source", "图片原件校验失败", 422)
                attachments.append({"type": "image", "mime": source["media_type"], "content": base64.b64encode(raw).decode()})
                evidence_ids.append(source_id)
        if claim:
            for source_id in evidence_ids:
                self.record_evidence_read(claim, source_id)
        return attachments

    def source_original(self, bot_id, source_id):
        with self.connect() as db:
            source = self._owned(db, "bot_sources", bot_id, source_id)
            asset = db.execute("SELECT * FROM bot_source_assets WHERE source_id=?", (source_id,)).fetchone()
        if asset is None:
            return self._read_verified(source).encode(), source["media_type"], source["name"]
        path = self.data_dir / asset["path"]
        if not path.resolve().is_relative_to(self.data_dir.resolve() / "bots" / bot_id):
            raise BotError("invalid_source", "资料路径不可用", 422)
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != asset["sha256"]:
            raise BotError("source_changed", "资料原件校验失败", 409)
        return raw, source["media_type"], source["name"]

    def read_artifact(self, bot_id, artifact_id):
        from trade_compass_agent.bots.delegation import read_report
        from trade_compass_agent.bots.delegation_artifacts import verified

        with self.connect() as db:
            record = self._owned(db, "bot_artifacts", bot_id, artifact_id)
            can_propose = self._bot(db, bot_id)["is_primary"] and record["evidence_state"] == "validated"
            if record["kind"] == "delegation_report":
                result = read_report(self, db, bot_id, artifact_id)
                return {**result, **({"can_delegate": True} if can_propose else {})}
            if can_propose:
                try:
                    verified(self, db, bot_id, artifact_id)
                except BotError:
                    pass
                else:
                    record["can_delegate"] = True
        return {**record, "content": json.loads(self._read_verified(record))}

    def read_weekly_report(self, bot_id, run_id):
        from trade_compass_agent.bots.weekly_review import read_report

        return read_report(self, bot_id, run_id)

    def read_premarket_report(self, bot_id, run_id):
        from trade_compass_agent.bots.premarket import read_report

        return read_report(self, bot_id, run_id)

    def _read_verified(self, record):
        raw = self.data_dir.resolve() / record["path"]
        path = raw.resolve()
        root = self.data_dir.resolve() / "bots" / record["bot_id"]
        if not path.is_relative_to(root) or any(p.is_symlink() for p in (raw, *raw.parents) if p.is_relative_to(root)):
            raise BotError("invalid_path", "资料路径不可用", 422)
        content = path.read_text(encoding="utf-8")
        if hashlib.sha256(content.encode()).hexdigest() != record["sha256"]:
            raise BotError("source_changed", "原始资料校验失败", 409)
        return content

    def _notify_external_im_reminder(self, *, bot_id: str | None = None, attention_id: str | None = None,
                                     message_id: str | None = None) -> None:
        """Send fixed reminder text to the configured channels."""
        try:
            from trade_compass_agent.channels.base import ChannelMessage
            from trade_compass_agent.config import load_app_config
            from trade_compass_agent.ops.delivery import send_bot_reminder

            cfg = load_app_config()
            if cfg.data_dir.resolve() != self.data_dir.resolve() or not cfg.notifications.enabled:
                return
            if attention_id and message_id:
                deadline = self.attention_reminder_deadline(attention_id, message_id, float("inf"))
                if deadline is None or deadline <= datetime.now(timezone.utc).timestamp():
                    return
            kind = self._reminder_kind(bot_id, attention_id) if bot_id and attention_id else None
            if kind == "question":
                text = "投资幕僚有个问题等你回复，请在已配对的手机或桌面端「我的 Bot」查看。"
                title = "Norel · 待你回复"
            elif kind in {*HUMAN_APPROVAL_KINDS, "order_card"}:
                text = "投资幕僚有一项待你决定的事项，请在已配对的手机或桌面端「我的 Bot」处理。"
                title = "Norel · 待你决定"
            else:
                text = "投资幕僚有一条新消息，请在已配对的手机或桌面端「我的 Bot」查看。"
                title = "Norel · 进展更新"
            send_bot_reminder(ChannelMessage(title=title, content=text, severity="info"))
        except Exception as exc:
            logger.debug("IM reminder skipped: %s", exc)

    @staticmethod
    def _publication_metadata(payload):
        return {k: v for k, v in payload.items() if k not in {"role", "content", "message_id"}}

    def _materialize_publication(self, row, payload, *, notification_id=None, bot=None):
        self.sessions.append_once(
            row["session_id"],
            SessionMessageRecord(
                role=payload["role"], content=payload["content"], message_id=row["id"],
                metadata=self._publication_metadata(payload),
                timestamp=datetime.fromisoformat(row["created_at"]),
            ),
        )
        if payload.get("notify"):
            from trade_compass_agent.domain import Notification
            from trade_compass_agent.ops.notifications import JsonNotificationStore

            bot = bot or self.get(row["bot_id"])
            attention_id = payload.get("attention_id")
            if notification_id is None:
                notification_id = f"bot-attention:{attention_id}:{row['id']}" if attention_id else f"bot-update:{row['id']}"
            JsonNotificationStore(self.data_dir / "notifications.jsonl").append(
                Notification(channel=f"bot:{bot['id']}", title=bot["spec"]["name"], message=payload["content"],
                             severity="warning" if attention_id else "info"),
                event_id=notification_id, once=True, created_at=datetime.fromisoformat(row["created_at"]),
            )
        return bot

    def flush_outbox(self):
        from trade_compass_agent.bots.announcement_alerts import flush
        from trade_compass_agent.bots.intraday_watch import materialize_notice
        from trade_compass_agent.bots.observations import settle_unauthorized_price_alert
        from trade_compass_agent.bots.premarket import deliver as deliver_premarket
        from trade_compass_agent.bots.private_skills import flush as flush_skills
        from trade_compass_agent.bots.risk_observations import deliver
        from trade_compass_agent.bots.suspension_alerts import flush as flush_suspensions
        from trade_compass_agent.bots.weekly_review import flush as flush_weekly

        with file_transaction(self.data_dir / ".bot-publisher.lock"):
            with self.connect() as db:
                pending = [
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM bot_outbox WHERE state NOT IN ('delivered','withdrawn') AND (next_retry_at IS NULL OR next_retry_at<=?) ORDER BY created_at,id LIMIT 100",
                        (now(),),
                    )
                ]
            for row in pending:
                try:
                    payload = json.loads(row["payload"])
                    if payload.get("risk_alert_event"):
                        deliver(self, row, payload, now())
                        continue
                    if payload.get("premarket_run_id"):
                        deliver_premarket(self, row, payload)
                        continue
                    if settle_unauthorized_price_alert(self, row, payload):
                        continue
                    if payload.get("watch_revision") is not None:
                        bot = materialize_notice(self, row, payload)
                        if bot is None:
                            continue
                    else:
                        bot = self._materialize_publication(row, payload)
                    if bot is not None:
                        self._notify_external_im_reminder(
                            bot_id=row["bot_id"], attention_id=payload.get("attention_id"), message_id=row["id"],
                        )
                    with self.connect(write=True) as db:
                        db.execute("UPDATE bot_outbox SET state='delivered',attempt=attempt+1 WHERE id=?", (row["id"],))
                        self._event(db, row["bot_id"], "message_published", "published:" + row["id"], {"message_id": row["id"]}, state="consumed")
                        if observation := payload.get("observation_event_id"):
                            db.execute("UPDATE bot_event_dispositions SET notified_at=? WHERE event_id=?", (now(), observation))
                except (OSError, ValueError):
                    retry = datetime.now(timezone.utc) + timedelta(seconds=min(300, 2 ** min(row["attempt"] + 1, 8)))
                    with self.connect(write=True) as db:
                        db.execute("UPDATE bot_outbox SET state='retrying',attempt=attempt+1,next_retry_at=? WHERE id=?", (retry.isoformat(), row["id"]))
                    break
            flush(self)
            flush_suspensions(self)
            flush_weekly(self)
            flush_skills(self)

    def _reminder_kind(self, bot_id: str, attention_id: str) -> str | None:
        with self.connect() as db:
            card = db.execute(
                "SELECT kind FROM bot_attentions WHERE bot_id=? AND id=? "
                "AND state IN ('open','skill_review','delegation_review') "
                "AND (expires_at IS NULL OR expires_at>?)",
                (bot_id, attention_id, now()),
            ).fetchone()
        return card["kind"] if card else None

    @staticmethod
    def _stop_work(db, work_id):
        from trade_compass_agent.bots.work_events import end_work_subscriptions

        stamp = now()
        db.execute("UPDATE job_runs SET status='skipped',finished_at=?,error='用户停止' WHERE status='running' "
                   "AND id IN (SELECT run_id FROM bot_runs WHERE work_id=?)", (stamp, work_id))
        db.execute("UPDATE bot_work_items SET state='cancelled',continuation_count=0,updated_at=? WHERE id=?",
                   (stamp, work_id))
        end_work_subscriptions(db, work_id)
        db.execute("UPDATE bot_close_checks SET state='withdrawn' WHERE work_id=? AND state='queued'", (work_id,))
        db.execute("UPDATE bot_attentions SET state='superseded',updated_at=? WHERE work_id=? "
                   "AND state='open' AND kind='question'", (stamp, work_id))
        cascades.withdraw_timers(db, work_id)

    def control(self, bot_id, request: ControlInput, *, config=None):
        from trade_compass_agent.bots import model_recovery
        from trade_compass_agent.bots.work_events import withdraw

        payload = {"op": "control", "bot": bot_id, **request.model_dump(mode="json")}
        lock = nullcontext()
        if request.action == "archive_lab":
            from trade_compass_agent.bots.labs import lab_ledger_path
            from trade_compass_agent.portfolio.trading_policy import portfolio_transaction

            with self.connect() as db:
                lab = self._owned(db, "bot_labs", bot_id, request.target_id)
            lock = portfolio_transaction(lab_ledger_path(self.data_dir, bot_id, lab["id"]))
        with lock, self.connect(write=True) as db:
            bot = self._bot(db, bot_id)
            previous = self._command(db, request.request_id, payload)
            if previous is not None:
                return previous
            self._revision(bot, request.expected_revision)
            action = request.action
            if action == "retry_model":
                result = model_recovery.queue(self, db, bot, config, request.request_id)
                return self._remember(db, request.request_id, payload, result)
            if action in {"pause_autonomy", "resume_autonomy"}:
                bot["spec"]["autonomy_enabled"] = action == "resume_autonomy"
            elif action in {"pause_all", "resume_all", "archive", "restore"}:
                if bot["lifecycle"] == "archived" and action in {"pause_all", "resume_all"}:
                    raise BotError("archived", "请先恢复这位 Bot，再管理后台工作")
                bot["lifecycle"] = {"pause_all": "paused", "resume_all": "active", "archive": "archived", "restore": "active"}[action]
                if action in {"pause_all", "archive"}:
                    model_recovery.stop_for_bot(db, bot_id)
                    db.execute("UPDATE job_runs SET status='skipped',finished_at=?,error='用户暂停' WHERE status='running' AND id IN (SELECT run_id FROM bot_runs WHERE bot_id=? AND purpose='work')", (now(), bot_id))
                    db.execute("UPDATE bot_work_items SET state='paused' WHERE bot_id=? AND state IN ('queued','close_queued','active','waiting_source')", (bot_id,))
                else:
                    # defer_model stamps both records in one transaction. A later
                    # work-level decision supersedes that specific pause.
                    db.execute(
                        "UPDATE bot_work_items AS work SET state=CASE WHEN EXISTS (SELECT 1 FROM bot_close_checks c "
                        "WHERE c.work_id=work.id) THEN 'close_queued' ELSE 'queued' END, "
                        "continuation_count=0 WHERE work.bot_id=? AND work.state='paused' "
                        "AND NOT EXISTS (SELECT 1 FROM bot_events e WHERE e.bot_id=? AND e.kind='cascade_stopped' "
                        "AND e.dedupe_key='cascade-stopped:' || work.id) "
                        "AND NOT EXISTS (SELECT 1 FROM bot_runs r JOIN job_runs j ON j.id=r.run_id "
                        "JOIN bot_operations o ON o.run_id=r.run_id "
                        "WHERE r.work_id=work.id AND r.work_revision=work.revision "
                        "AND ((j.status='model_limited' AND j.finished_at=work.updated_at "
                        "AND (o.state='unknown' OR o.tool IN (?,?))) "
                        "OR (o.tool='bot_trade_lab' AND j.finished_at=work.updated_at AND (o.state='unknown' "
                        "OR (o.state='completed' AND j.status NOT IN ('running','completed'))))))",
                        (bot_id, bot_id, *_MODEL_RESUME_REVIEW_TOOLS),
                    )
                    from trade_compass_agent.bots.intraday_watch import resume_for_bot

                    resume_for_bot(db, bot_id, now())
            elif action in {"stop_work", "resume_work"}:
                from trade_compass_agent.bots.delegation import for_work

                work = self._owned(db, "bot_work_items", bot_id, request.target_id)
                if for_work(db, work["id"]) and (
                    action == "resume_work" or work["state"] in {"completed", "failed", "cancelled"}
                ):
                    raise BotError("delegation_scope", "这次委派已结束，请重新交办。")
                if action == "resume_work" and work["state"] not in {"failed", "paused", "waiting_source"}:
                    raise BotError("invalid_transition", "这项工作当前不能恢复")
                if action == "resume_work":
                    from trade_compass_agent.bots.close_review import active as close_active, context as close_context

                    if (close := close_context(db, work["id"])) and not close_active(close, bot, now()):
                        raise BotError("close_review_expired", "本次收盘复查已结束，可从长期职责查看后续安排。")
                    link = db.execute("SELECT j.status FROM bot_workflow_links l LEFT JOIN job_runs j ON j.id=l.parent_run_id WHERE l.work_id=? AND l.managed=1", (work["id"],)).fetchone()
                    if link and link["status"] not in {"running", "queued"}:
                        db.execute("UPDATE bot_workflow_links SET managed=0 WHERE work_id=?", (work["id"],))
                    if db.execute(
                        "SELECT 1 FROM bot_work_event_batches WHERE work_id=? AND state='attached'", (work["id"],),
                    ).fetchone():
                        work.update(revision=work["revision"] + 1, state="queued", continuation_count=0, updated_at=now())
                        db.execute("UPDATE bot_work_items SET revision=? WHERE id=?", (work["revision"], work["id"]))
                        db.execute("INSERT INTO bot_work_revisions VALUES(?,?,?,?)", (work["id"], work["revision"], encode(work), work["updated_at"]))
                if action == "stop_work":
                    self._stop_work(db, work["id"])
                else:
                    db.execute("UPDATE job_runs SET status='skipped',finished_at=?,error='用户停止' WHERE status='running' AND id IN (SELECT run_id FROM bot_runs WHERE work_id=?)", (now(), work["id"]))
                    from trade_compass_agent.bots.intraday_watch import resume as resume_watch

                    state = "waiting_source" if resume_watch(db, work, now()) else self._queue_state(db, work["id"])
                    db.execute("UPDATE bot_work_items SET state=?,continuation_count=0,updated_at=? WHERE id=?", (state, now(), work["id"]))
                    db.execute("UPDATE bot_attentions SET state='superseded',updated_at=? WHERE work_id=? AND state='open' AND kind='question'", (now(), work["id"]))
                    cascades.withdraw_timers(db, work["id"], keep_recurring=True)
            elif action == "set_primary":
                if bot["lifecycle"] == "archived":
                    raise BotError("archived", "请先恢复这位 Bot，再设为主幕僚")
                db.execute(
                    "INSERT INTO bot_owner_settings(owner_id,primary_bot_id,initialized,updated_at) VALUES(?,?,1,?) "
                    "ON CONFLICT(owner_id) DO UPDATE SET primary_bot_id=excluded.primary_bot_id,initialized=1,updated_at=excluded.updated_at",
                    (self.owner_id, bot_id, now()),
                )
                bot["is_primary"] = True
            elif action == "archive_lab":
                lab = self._owned(db, "bot_labs", bot_id, request.target_id)
                db.execute("UPDATE bot_labs SET state='archived',updated_at=? WHERE id=?", (now(), lab["id"]))
                for row in db.execute(
                    "SELECT id FROM bot_responsibilities WHERE bot_id=? AND state='active' "
                    "AND json_extract(spec,'$.trigger.lab_id')=?", (bot_id, lab["id"]),
                ).fetchall():
                    db.execute("UPDATE bot_responsibilities SET state='ended',revision=revision+1 WHERE id=?", (row["id"],))
                    withdraw(db, responsibility_id=row["id"])
            else:
                self._owned(db, "bot_responsibilities", bot_id, request.target_id)
                db.execute("UPDATE bot_responsibilities SET state='ended',revision=revision+1 WHERE id=?", (request.target_id,))
                db.execute("UPDATE bot_triggers SET enabled=0 WHERE responsibility_id=?", (request.target_id,))
                withdraw(db, responsibility_id=request.target_id)
            if action not in {"stop_work", "resume_work", "end_responsibility", "set_primary", "archive_lab"}:
                self._save_bot(db, bot)
            else:
                self._event(db, bot_id, "control_applied", request.request_id, {"action": action, "target_id": request.target_id}, state="consumed")
                bot = self._bot(db, bot_id)
            from trade_compass_agent.bots.delegation import reconcile

            reconcile(self, db, now())
            return self._remember(db, request.request_id, payload, bot)

    @staticmethod
    def _next_due(trigger: Trigger, after: datetime):
        if trigger.kind == "source_changed":
            return None
        if trigger.kind == "once":
            return trigger.at.astimezone(timezone.utc).isoformat()
        local = after.astimezone(ZoneInfo(trigger.timezone))
        hour, minute = map(int, trigger.time.split(":"))
        candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= local:
            candidate += timedelta(days=1)
        if trigger.kind == "weekly":
            candidate += timedelta(days=(trigger.weekday - candidate.weekday()) % 7)
        return candidate.astimezone(timezone.utc).isoformat()

    @staticmethod
    def _check_once_time(trigger):
        if isinstance(trigger, Trigger) and trigger.kind == "once" and trigger.at <= datetime.now(timezone.utc):
            raise BotError("schedule_expired", "执行时间已过，请选择未来的时间。", 409)

    def validate_responsibility_proposal(self, db, bot, spec):
        self._check_once_time(spec.trigger)
        if isinstance(spec.trigger, WorkEventsTrigger):
            from trade_compass_agent.bots.work_events import validate_subscription

            return validate_subscription(self, db, bot, spec.trigger)
        if isinstance(spec.trigger, (RiskTrigger, HoldingSuspensionTrigger)) and spec.trigger.account is not None:
            from trade_compass_agent.bots.risk_observations import bind_account

            return bind_account(self, spec.trigger)

    def _responsibility(self, db, bot_id, spec: ResponsibilitySpec, *, risk_scope=None):
        self._check_once_time(spec.trigger)
        if isinstance(spec.trigger, CloseReviewTrigger):
            caps = self._bot(db, bot_id)["spec"]["capabilities"]
            if not (caps["market_data"] or caps["web_research"]):
                raise BotError("close_read_disabled", "收盘复查需要已授权的行情或公开资料", 422)
        if isinstance(spec.trigger, SignalReviewTrigger):
            caps = self._bot(db, bot_id)["spec"]["capabilities"]
            if not (caps["signal_evaluations"] and caps["market_data"]):
                raise BotError("signal_read_disabled", "启用信号复盘和行情权限后可以观察到期信号", 422)
        if isinstance(spec.trigger, (PriceTrigger, AnnouncementTrigger, HoldingAnnouncementsTrigger)):
            capabilities = self._bot(db, bot_id)["spec"]["capabilities"]
            if isinstance(spec.trigger, PriceTrigger) and not capabilities["market_data"]:
                raise BotError("market_data_disabled", "启用行情权限后可以创建价格观察", 422)
            if isinstance(spec.trigger, (AnnouncementTrigger, HoldingAnnouncementsTrigger)) and not capabilities["web_research"]:
                raise BotError("web_research_disabled", "启用公开资料研究权限后可以创建公告观察", 422)
            if isinstance(spec.trigger, HoldingAnnouncementsTrigger) and not capabilities["portfolio_readonly"]:
                raise BotError("portfolio_read_disabled", "启用模拟持仓只读权限后可以观察持仓公告", 422)
            if isinstance(spec.trigger, HoldingAnnouncementsTrigger) and spec.trigger.review_documents and not capabilities["pdf_filing_evidence"]:
                raise BotError("filing_read_disabled", "启用 PDF 公告取证权限后可以核对公告正文", 422)
        rid = uuid4().hex
        stamp = now()
        review_documents = isinstance(spec.trigger, HoldingAnnouncementsTrigger) and spec.trigger.review_documents
        stored = spec.model_copy(update={"trigger": spec.trigger.model_copy(update={"review_documents": False})}) if review_documents else spec
        db.execute("INSERT INTO bot_responsibilities VALUES(?,?,?,?,?,?)", (rid, bot_id, 1, stored.model_dump_json(), "active", stamp))
        if isinstance(spec.trigger, CloseReviewTrigger):
            from trade_compass_agent.bots.close_review import register

            register(db, rid, stamp)
            return rid
        if isinstance(spec.trigger, PriceTrigger):
            db.execute("INSERT INTO bot_price_observers(responsibility_id,next_due_at) VALUES(?,?)", (rid, stamp))
            return rid
        if isinstance(spec.trigger, AnnouncementTrigger):
            db.execute("INSERT INTO bot_announcement_observers(responsibility_id,next_due_at) VALUES(?,?)", (rid, stamp))
            return rid
        if isinstance(spec.trigger, HoldingAnnouncementsTrigger):
            db.execute("INSERT INTO bot_holding_announcement_scopes(responsibility_id,next_due_at) VALUES(?,?)", (rid, stamp))
            if review_documents:
                db.execute("INSERT INTO bot_holding_announcement_permissions VALUES(?,?,?)", (rid, 1, stamp))
            return rid
        if isinstance(spec.trigger, SignalReviewTrigger):
            db.execute("INSERT INTO bot_signal_observers VALUES(?,?)", (rid, stamp))
            return rid
        if isinstance(spec.trigger, HoldingSuspensionTrigger):
            from trade_compass_agent.bots.suspension_observations import register

            register(self, db, self._bot(db, bot_id), rid, spec.trigger, risk_scope, stamp)
            return rid
        if isinstance(spec.trigger, RiskTrigger):
            from trade_compass_agent.bots.risk_observations import register

            register(self, db, self._bot(db, bot_id), rid, spec.trigger, risk_scope, stamp)
            return rid
        if isinstance(spec.trigger, WorkEventsTrigger):
            from trade_compass_agent.bots.work_events import register

            register(self, db, self._bot(db, bot_id), rid, spec.trigger)
            return rid
        cursor = db.execute("SELECT COALESCE(MAX(seq),0) FROM bot_events WHERE bot_id=?", (bot_id,)).fetchone()[0]
        db.execute(
            "INSERT INTO bot_triggers VALUES(?,?,?,?,?,?,?,?,?)",
            (uuid4().hex, bot_id, rid, None, spec.trigger.model_dump_json(), self._next_due(spec.trigger, datetime.now(timezone.utc)), 1, str(cursor), now()),
        )
        return rid

    def add_responsibility(self, bot_id, request: ResponsibilityInput):
        """Return receipts issued by the former direct assignment endpoint."""
        payload = {"op": "responsibility", "bot": bot_id, **request.model_dump(mode="json")}
        with self.connect() as db:
            self._bot(db, bot_id)
            previous = self._command(db, request.request_id, payload)
            if previous is not None:
                return previous
        raise BotError("responsibility_requires_conversation", "请在 Bot 对话中发送长期委托，并在确认卡上确认。", 410)

    def order_quote(self, bot_id: str, attention_id: str, *, config=None) -> dict:
        from trade_compass_agent.bots.orders import OrderCardPayload, live_quote_status
        from trade_compass_agent.config import load_app_config
        from trade_compass_agent.runtime.market_stack import MarketStack

        def response(row, status=None, *, changed=False):
            state, expires = row["state"], row["expires_at"]
            expired = state == "expired" or _order_deadline_reached(row, now())
            blocked = expired or changed or state not in {"open", "waiting_price"}
            if blocked:
                rejection = json.loads(row["resolution"]) if state == "rejected_execution" and row["resolution"] else {}
                status = {
                    "available": False, "market_open": None, "current_price": None, "price_as_of": None, "in_band": False,
                    "code": "attention_expired" if expired else rejection.get("code") or "order_state_changed",
                    "status_text": "订单已到截止时间，请查看订单状态。" if expired else rejection.get("error") or "订单状态已更新，请查看原订单。",
                }
                if suspension := rejection.get("suspension"):
                    status["suspension"] = suspension
            if status is None:
                return None
            return {**status, "attention_id": attention_id, "state": state, "expires_at": expires, "actionable": not blocked}

        with self.connect() as db:
            attention = self._owned(db, "bot_attentions", bot_id, attention_id)
        if attention["kind"] != "order_card" or not attention.get("payload"):
            raise BotError("not_order_card", "该卡片不是绑定订单卡片", 422)
        card = OrderCardPayload.model_validate_json(attention["payload"])
        if digest(json.loads(attention["payload"])) != attention["payload_sha256"]:
            raise BotError("card_tampered", "订单卡片内容校验失败", 409)
        if unavailable := response(attention):
            return unavailable
        app_cfg = config or load_app_config()
        stack = MarketStack.from_config(app_cfg)
        status = live_quote_status(stack, card)
        with self.connect() as db:
            current = self._owned(db, "bot_attentions", bot_id, attention_id)
        changed = any(current[key] != attention[key] for key in ("revision", "state", "expires_at", "payload", "payload_sha256"))
        return response(current, status, changed=changed)

    def resolve(
        self,
        bot_id: str,
        attention_id: str,
        request: ResolveAttentionInput,
        *,
        actor: str = "web",
        device_id: str | None = None,
        config=None,
    ):
        """Resolve an Attention: supports question answers and bound order cards."""
        from trade_compass_agent.bots.delegation import REVIEW as DELEGATION_REVIEW
        from trade_compass_agent.bots.private_skills import REVIEW, retry_save

        if actor not in {"web", "mobile_pwa", "cli"}:
            raise BotError("unauthorized_surface", "请在桌面 Web、已配对手机 PWA 或本机命令行处理该事项", 403)
        payload = {"op": "resolve_attention", "bot": bot_id, "attention": attention_id, **request.model_dump(mode="json")}
        if request.decision == "retry_skill":
            if actor not in {"web", "mobile_pwa"}:
                raise BotError("unauthorized_surface", "请在桌面 Web 或已配对手机 PWA 重试保存", 403)
            return retry_save(self, bot_id, attention_id, request, payload)
        with self.connect() as db:
            self._bot(db, bot_id)
            previous = self._command(db, request.request_id, payload)
            if previous is not None:
                return self._confirmed_decision_result(previous)
            target = self._owned(db, "bot_attentions", bot_id, attention_id)

        if target["kind"] == "order_card":
            if actor not in {"web", "mobile_pwa"}:
                raise BotError("unauthorized_surface", "请在桌面 Web 或已配对手机 PWA 上处理绑定订单卡片", 403)
            result = self._resolve_order_attention(
                bot_id, attention_id, request, payload_digest_body=payload, actor=actor, device_id=device_id, config=config
            )
            if isinstance(result, BotError):
                self.flush_outbox()
                raise result
            self._confirmed_decision_result(result)
            self.flush_outbox()
            return result

        if target["kind"] in HUMAN_APPROVAL_KINDS:
            if actor not in {"web", "mobile_pwa"}:
                raise BotError("unauthorized_surface", "请在桌面 Web 或已配对手机 PWA 处理这张卡片", 403)
            if request.decision not in {"approve", "reject"}:
                raise BotError("invalid_resolution", "请明确同意或拒绝这项修改", 422)
        skill_card = target["kind"] == "skill"
        if skill_card and request.record_decision is not None:
            raise BotError("invalid_resolution", "私有 Skill 的每次修改都需要你单独同意", 422)
        delegation_card = target["kind"] == "delegation"
        if delegation_card and request.record_decision is not None:
            raise BotError("invalid_resolution", "专员委派需要逐项确认。", 422)
        acknowledgement = target["kind"] in ACKNOWLEDGEMENT_KINDS
        if acknowledgement and (request.decision != "approve" or request.record_decision is not None):
            raise BotError("invalid_resolution", "这张卡片只需确认已知悉", 422)
        answer_text = "已知悉" if acknowledgement else request.answer.strip() or ("同意" if request.decision == "approve" else "不同意")
        prepared = self._prepare_sources([SourceInput(name="用户决定", content=answer_text, collection="conversation", logical_id=request.request_id)])
        with self.connect(write=True) as db:
            bot = self._bot(db, bot_id)
            previous = self._command(db, request.request_id, payload)
            if previous is not None:
                return self._confirmed_decision_result(previous)
            attention = self._owned(db, "bot_attentions", bot_id, attention_id)
            self._revision(attention, request.expected_revision)
            expected_state = REVIEW if skill_card else DELEGATION_REVIEW if delegation_card else "open"
            if attention["state"] != expected_state:
                raise BotError("request_closed", "这张卡片已经处理或已过期")
            if attention["expires_at"] and attention["expires_at"] <= now():
                db.execute("UPDATE bot_attentions SET state='expired',revision=revision+1,updated_at=? WHERE id=?", (now(), attention_id))
                raise BotError("attention_expired", "这张卡片已超过截止时间，未执行")
            if request.decision not in {"answer", "approve", "reject"}:
                raise BotError("invalid_resolution", "这张卡片不支持此操作", 422)
            decision_stamp = now() if request.record_decision is not None else None
            saved_decision = self._record_card_decision(attention, request, actor, decision_stamp) if decision_stamp else None
            saving_skill = skill_card and request.decision == "approve"
            if saving_skill:
                if bot["lifecycle"] == "archived" or not bot["spec"]["capabilities"]["private_memory"]:
                    raise BotError("skill_disabled", "当前无法保存这位 Bot 的私有 Skill", 403)
                if digest(json.loads(attention["payload"])) != attention["payload_sha256"]:
                    raise BotError("card_tampered", "卡片内容校验失败，未保存 Skill")
            stamp = decision_stamp or now()
            journal = None
            if attention["kind"] == "rules" and request.decision == "approve":
                source_ids = self._store_sources(db, bot_id, prepared)
                journal = dict(payload=payload, actor=actor, device_id=device_id, stamp=stamp, source_id=source_ids[0],
                               answer=answer_text, saved_decision=saved_decision, card=attention["payload_sha256"])
            applied = None
            if request.decision == "approve" and not skill_card:
                applied = self._apply_attention(db, bot, attention, config=config, journal=journal)
            if journal is None:
                source_ids = self._store_sources(db, bot_id, prepared)
            result = self._finish_resolution(db, bot, attention, payload, actor, device_id, stamp,
                                             answer_text, saved_decision, source_ids, applied)
        self._confirmed_decision_result(result)
        self.flush_outbox()
        if saving_skill:
            with self.connect() as db:
                return self._command(db, request.request_id, payload)
        return result

    def _recover_rule_approval(self, db):
        """Recover only the SQLite side of an already committed human edit."""
        from trade_compass_agent.memory.rules_store import RulesStore

        journal = json.loads(self._rule_journal.read_text(encoding="utf-8"))
        payload = journal["payload"]
        if self._command(db, payload["request_id"], payload) is not None:
            return False
        version = RulesStore(self.memory_dir).approval_receipt(self.owner_id, digest(journal))
        if not version:
            return False
        bot = self._bot(db, payload["bot"])
        card = self._owned(db, "bot_attentions", bot["id"], payload["attention"])
        self._revision(card, payload["expected_revision"])
        if card["kind"] != "rules" or card["state"] != "open" or card["payload_sha256"] != journal["card"]:
            raise BotError("approval_conflict", "规则已保存，审批记录需要核对")
        prepared = self._prepare_sources([SourceInput(name="用户决定", content=journal["answer"],
                                                      collection="conversation", logical_id=payload["request_id"])])
        ids = self._store_sources(db, bot["id"], prepared, recovered_id=journal["source_id"])
        self._finish_resolution(db, bot, card, payload, journal["actor"], journal["device_id"], journal["stamp"],
                                journal["answer"], journal["saved_decision"], ids, {"rules_version": version})
        return True

    def _finish_resolution(self, db, bot, attention, payload, actor, device_id, stamp,
                           answer_text, saved_decision, source_ids, applied):
        from trade_compass_agent.bots.private_skills import APPLYING

        bot_id, attention_id = bot["id"], attention["id"]
        skill_card = attention["kind"] == "skill"
        delegation_card = attention["kind"] == "delegation"
        acknowledgement = attention["kind"] in ACKNOWLEDGEMENT_KINDS
        saving_skill = skill_card and payload["decision"] == "approve"
        work_revision = None
        if attention["work_id"] and not acknowledgement:
            work = self._owned(db, "bot_work_items", bot_id, attention["work_id"])
            self._revise_work(db, work, answer_text)
            work_revision = work["revision"]
        resolution = {
            "actor": actor,
            "device_id": device_id,
            "decision": payload["decision"],
            "answer": answer_text,
            "resolved_at": stamp,
            **({"request_id": payload["request_id"]} if saving_skill else {}),
            **({"applied": applied} if applied is not None else {}),
            **({"decision_record_id": saved_decision["id"]} if saved_decision else {}),
        }
        if attention["kind"] == watchdog.CARD_KIND and attention["resolution"]:
            pending = json.loads(attention["resolution"]).get("diagnostic_pending_keys")
            if pending is not None:
                resolution["diagnostic_pending_keys"] = pending
        db.execute(
            "UPDATE bot_attentions SET state=?,answer=?,resolution=?,revision=revision+1,updated_at=? WHERE id=?",
            (APPLYING if saving_skill else "resolved", answer_text, encode(resolution), stamp, attention_id),
        )
        record_only = acknowledgement or attention["kind"] in HUMAN_APPROVAL_KINDS
        event = self._event(
            db,
            bot_id,
            "attention_resolved" if record_only else "user_message",
            payload["request_id"],
            {"content": answer_text, "question": attention["question"], "work_id": attention["work_id"], "source_ids": source_ids,
             "attention_id": attention_id, **({"work_revision": work_revision} if work_revision else {})},
            state="consumed" if record_only else "pending",
        )
        self._publish(db, bot, f"input:{event}", "user", answer_text, attention_id=attention_id, source_ids=source_ids)
        return self._remember(
            db,
            payload["request_id"],
            payload,
            {"event_id": event, "state": "recorded" if acknowledgement or skill_card or (delegation_card and not applied) else "queued", "source_ids": source_ids,
             **({"work_id": applied["work_id"]} if delegation_card and applied else {}),
             "attention_state": "applying" if saving_skill else "resolved", "decision_record": saved_decision},
        )

    def _apply_attention(self, db, bot, attention, *, config=None, journal=None):
        if attention["kind"] not in HUMAN_APPROVAL_KINDS:
            return None
        if bot["lifecycle"] == "archived":
            raise BotError("archived", "请先恢复这位 Bot 再处理")
        proposal = json.loads(attention["payload"])
        if digest(proposal) != attention["payload_sha256"]:
            raise BotError("card_tampered", "卡片内容校验失败，未执行")
        if attention["kind"] == "delegation":
            from trade_compass_agent.bots.delegation import approve

            return approve(self, db, bot, attention["id"], proposal)
        if attention["kind"] == "responsibility":
            if proposal.get("price_analysis") is True:
                from trade_compass_agent.bots.price_analysis import approve

                return approve(self, db, bot, attention["id"], proposal)
            if proposal.get("price_alert") is True:
                from trade_compass_agent.bots.observations import approve_alerts

                return approve_alerts(self, db, bot, attention["id"], proposal)
            if proposal.get("announcement_alert") is True:
                from trade_compass_agent.bots.announcement_alerts import approve

                return approve(self, db, bot, attention["id"], proposal)
            if proposal.get("risk_alert") is True:
                from trade_compass_agent.bots.risk_observations import approve_alerts

                return approve_alerts(self, db, bot, attention["id"], proposal)
            if proposal.get("suspension_alert") is True:
                from trade_compass_agent.bots.suspension_alerts import approve

                return approve(self, db, bot, attention["id"], proposal)
            risk_scope = proposal.pop("risk_scope", None)
            spec = ResponsibilitySpec.model_validate(proposal)
            return {"responsibility_id": self._responsibility(db, bot["id"], spec, risk_scope=risk_scope)}
        from trade_compass_agent.config import load_app_config
        from trade_compass_agent.memory.rules_store import RulesStore

        config = config or load_app_config()
        rules = RulesStore(self.memory_dir, char_limit=config.rules.char_limit)
        with rules.transaction():
            # Never interpret a legacy whole-document proposal as an entry edit.
            if "entry_id" not in proposal or rules.version() != proposal["version"]:
                raise BotError("rules_changed", "规则已有新版本，请重新核对修改内容")
            if not journal:
                raise BotError("approval_required", "请先确认规则修改")
            atomic_write(self._rule_journal, encode(journal))
            with self._rule_journal.open("rb") as handle:
                os.fsync(handle.fileno())
            approval = (self.owner_id, digest(journal))
            entry_id = proposal["entry_id"]
            if entry_id is None:
                result = rules.add(proposal["after"], actor="user", expected_version=proposal["version"], approval=approval)
            else:
                result = rules.replace(entry_id, proposal["after"], actor="user", expected_version=proposal["version"], approval=approval)
            if not result["ok"]:
                raise BotError("invalid_rules", str(result["error"]), 422)
        return {"rules_version": result["version"]}

    def _resolve_order_attention(
        self,
        bot_id: str,
        attention_id: str,
        request: ResolveAttentionInput,
        *,
        payload_digest_body: dict,
        actor: str,
        device_id: str | None,
        config=None,
    ) -> dict | BotError:
        from dataclasses import replace
        from trade_compass_agent.bots.orders import (
            OrderCardPayload,
            order_caption,
            validate_same_day_expiry,
        )
        from trade_compass_agent.config import load_app_config
        from trade_compass_agent.portfolio.market_rules import daily_price_limits, infer_market_rules, security_quantity_unit
        from trade_compass_agent.portfolio.trading_policy import portfolio_transaction
        from trade_compass_agent.runtime.market_stack import MarketStack

        app_cfg = config or load_app_config()
        if Path(app_cfg.data_dir).resolve() != self.data_dir.resolve():
            app_cfg = replace(app_cfg, data_dir=self.data_dir, memory_dir=self.memory_dir)
        stack = MarketStack.from_config(app_cfg)
        ledger_path = self.data_dir / "paper_trades.jsonl"

        # Acquire portfolio_transaction outer lock whenever filling or withdrawing so
        # conditional-order polling and user withdrawal/approval are strictly serialized.
        with portfolio_transaction(ledger_path):
            with self.connect(write=True) as db:
                bot = self._bot(db, bot_id)
                previous = self._command(db, request.request_id, payload_digest_body)
                if previous is not None:
                    return previous
                attention = self._owned(db, "bot_attentions", bot_id, attention_id)
                self._revision(attention, request.expected_revision)
                card = OrderCardPayload.model_validate_json(attention["payload"])
                if digest(json.loads(attention["payload"])) != attention["payload_sha256"]:
                    raise BotError("card_tampered", "订单卡片内容校验失败，拒绝执行", 409)

                stamp = now()
                if request.decision == "answer":
                    raise BotError("invalid_resolution", "请选择同意、拒绝或撤单", 422)
                if request.record_decision is not None and request.decision != "reject":
                    raise BotError("invalid_resolution", "订单决定只能随拒绝操作保存", 422)
                if request.decision == "withdraw":
                    if self._recover_order_fill(db, stack, attention, card):
                        return self._remember(db, request.request_id, payload_digest_body, {
                            "attention_id": attention_id, "attention_state": "resolved",
                        })
                    if attention["expires_at"] <= stamp:
                        if attention["state"] == "waiting_price":
                            self._save_order_outcome(db, attention, {"status": "expired"}, "订单已过期，未成交。", notify=True)
                        elif attention["state"] == "open":
                            self._expire_open_attention(db, bot, attention, stamp)
                        return BotError("attention_expired", "订单已过截止时间", 409)
                    if attention["state"] == "resolved":
                        raise BotError("already_filled", "该订单已成交，无法撤销", 409)
                    if attention["state"] not in {"open", "waiting_price"}:
                        raise BotError("request_closed", f"当前卡片状态（{attention['state']}）不支持撤销", 409)
                    result = self._save_order_outcome(db, attention, {
                        "status": "withdrawn", "withdrawn_by": actor, "withdrawn_device_id": device_id,
                    }, f"已撤销 {card.symbol} 的待执行订单。")
                    return self._remember(db, request.request_id, payload_digest_body, result)

                if attention["state"] != "open":
                    raise BotError("request_closed", "这张订单卡片已处理，不会重复下单", 409)
                if attention["expires_at"] and attention["expires_at"] <= stamp:
                    # Return the conflict so the transaction can commit the terminal state first.
                    self._expire_open_attention(db, bot, attention, stamp)
                    return BotError("attention_expired", "订单卡片已超过当日有效期，未执行下单", 409)

                if request.decision == "reject":
                    saved_decision = self._record_card_decision(attention, request, actor, stamp)
                    reason_note = request.answer.strip() or "不同意执行该笔模拟订单"
                    res = {
                        "actor": actor,
                        "device_id": device_id,
                        "decision": "reject",
                        "reason": reason_note,
                        "resolved_at": stamp,
                        **({"decision_record_id": saved_decision["id"]} if saved_decision else {}),
                    }
                    db.execute(
                        "UPDATE bot_attentions SET state='resolved',answer=?,resolution=?,revision=revision+1,updated_at=? WHERE id=?",
                        (reason_note, encode(res), stamp, attention_id),
                    )
                    self._publish(db, bot, f"order-rejected:{attention_id}", "user", f"不执行 {card.symbol} 订单卡片：{reason_note}", attention_id=attention_id)
                    return self._remember(
                        db,
                        request.request_id,
                        payload_digest_body,
                        {"attention_id": attention_id, "attention_state": "resolved", "decision": "reject", "decision_record": saved_decision},
                    )

                target_attention_id = attention_id
                active_card = card
                if request.decision == "modify":
                    rules = infer_market_rules(card.symbol)
                    new_qty = request.quantity if request.quantity is not None else card.quantity
                    if card.side == "buy" and (new_qty < rules.min_lot or (rules.board not in ("科创板", "北交所") and new_qty % rules.min_lot)):
                        unit = security_quantity_unit(card.symbol)
                        raise BotError("invalid_lot_size", f"买入数量须符合 {rules.board} 最小交易单位（{rules.min_lot} {unit}）", 422)
                    p_min = request.price_min if request.price_min is not None else card.price_min
                    p_max = request.price_max if request.price_max is not None else card.price_max
                    if card.previous_close:
                        down_lim, up_lim = daily_price_limits(card.symbol, card.previous_close, rules.price_limit_pct)
                        if p_min < down_lim - 1e-9 or p_max > up_lim + 1e-9:
                            raise BotError("price_out_of_limits", f"修改后的价格区间超出当日涨跌停范围 [{down_lim}, {up_lim}]", 422)
                    try:
                        exp_iso = (
                            validate_same_day_expiry(request.expires_at).isoformat()
                            if request.expires_at is not None
                            else card.expires_at
                        )
                    except ValueError as exc:
                        raise BotError("invalid_expiry", str(exc), 422) from exc
                    active_card = card.model_copy(
                        update={
                            "quantity": new_qty,
                            "price_min": p_min,
                            "price_max": p_max,
                            "expires_at": exp_iso,
                            "supersedes_attention_id": attention_id,
                        }
                    )
                    new_id = uuid4().hex
                    new_sha = digest(active_card.model_dump(mode="json"))
                    db.execute(
                        "UPDATE bot_attentions SET state='modified_superseded',resolution=?,revision=revision+1,updated_at=? WHERE id=?",
                        (encode({"actor": actor, "device_id": device_id, "superseded_by": new_id, "resolved_at": stamp}), stamp, attention_id),
                    )
                    title = f"{order_caption(active_card.symbol, active_card.side, active_card.quantity)}（已按你的修改更新）"
                    db.execute(
                        "INSERT INTO bot_attentions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            new_id,
                            bot_id,
                            attention["work_id"],
                            attention["run_id"],
                            "order_card",
                            attention["dedupe_key"],
                            1,
                            title,
                            active_card.rationale,
                            "[]",
                            attention["uncertainty"],
                            attention["evidence_refs"],
                            encode(active_card.model_dump(mode="json")),
                            new_sha,
                            active_card.expires_at,
                            "open",
                            None,
                            None,
                            stamp,
                            stamp,
                        ),
                    )
                    target_attention_id = new_id

                # Commit the user's authorization before touching the separate JSONL ledger.
                res = {
                    "actor": actor, "device_id": device_id, "decision": request.decision,
                    "status": "waiting_price", "approved_at": stamp, "request_id": request.request_id,
                }
                db.execute(
                    "UPDATE bot_attentions SET state='waiting_price',resolution=?,revision=revision+1,updated_at=? WHERE id=?",
                    (encode(res), stamp, target_attention_id),
                )
                db.execute(
                    "INSERT INTO bot_conditional_orders(attention_id,bot_id,account,symbol,side,quantity,"
                    "price_min,price_max,payload_sha256,expires_at,state,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,'waiting_price',?)",
                    (target_attention_id, bot_id, active_card.account, active_card.symbol, active_card.side,
                     active_card.quantity, active_card.price_min, active_card.price_max,
                     digest(active_card.model_dump(mode="json")), active_card.expires_at, stamp),
                )
                self._remember(db, request.request_id, payload_digest_body, {
                    "attention_id": target_attention_id, "attention_state": "waiting_price",
                })

            return self._settle_approved_order(stack, target_attention_id, initial=True)

    def _committed_card_decisions(self, candidates: dict[str, str]) -> dict[str, str]:
        with self.connect() as db:
            return dict(db.execute(
                "SELECT a.id,draft.value FROM json_each(?) draft JOIN bot_attentions a ON a.id=draft.key "
                "JOIN bots b ON b.id=a.bot_id WHERE b.owner_id=? AND a.state='resolved' "
                "AND json_extract(a.resolution,'$.decision_record_id')=draft.value",
                (encode(candidates), self.owner_id),
            ).fetchall())

    def _confirmed_decision_result(self, result: dict | None) -> dict | None:
        if result and result.get("decision_record"):
            try:
                self.decisions.recover_card_decisions()
            except OSError as exc:
                raise BotError("decision_save_pending", "卡片已确认，决定正在保存。请刷新后查看。", 503) from exc
        return result

    def _record_card_decision(self, attention, request, actor, stamp):
        spec = request.record_decision
        if spec is None:
            return None
        if spec.scope_type != "attention_key" or spec.scope_value != attention["dedupe_key"]:
            raise BotError("invalid_decision_scope", "决定范围须和当前卡片一致", 422)
        try:
            return self.decisions.stage_card_decision(
                DecisionSpec(**spec.model_dump(), origin_attention_id=attention["id"]),
                actor=actor, request_id=request.request_id, stamp=stamp,
            )
        except ValueError as exc:
            raise BotError("invalid_decision", str(exc), 422) from exc

    def _expire_open_attention(self, db, bot, attention, stamp):
        attention_id = attention["id"]
        db.execute(
            "UPDATE bot_attentions SET state='expired',revision=revision+1,updated_at=? WHERE id=?",
            (stamp, attention_id),
        )
        self._publish(
            db, bot, f"att-expired:{attention_id}", "assistant", f"「{attention['title']}」已过期，未执行。",
            attention_id=attention_id,
        )

    def _save_order_outcome(self, db, attention, outcome, message, *, notify=False):
        stamp = now()
        attention_id = attention["id"]
        state, order_state = {
            "executed": ("resolved", "filled"),
            "waiting_price": ("waiting_price", "waiting_price"),
            "expired": ("expired", "expired"),
            "withdrawn": ("withdrawn", "withdrawn"),
            "rejected": ("rejected_execution", "rejected"),
        }[outcome["status"]]
        resolution = {**(json.loads(attention["resolution"]) if attention["resolution"] else {}), **outcome}
        if state != "waiting_price":
            resolution["resolved_at"] = stamp
        db.execute(
            "UPDATE bot_attentions SET state=?,resolution=?,revision=revision+1,updated_at=? WHERE id=?",
            (state, encode(resolution), stamp, attention_id),
        )
        db.execute(
            "UPDATE bot_conditional_orders SET state=?,last_seen_price=?,last_checked_at=?,trade_id=?,error=?,updated_at=? WHERE attention_id=?",
            (order_state, outcome.get("current_price") or outcome.get("executed_price"), stamp,
             outcome.get("trade_id"), outcome.get("error"), stamp, attention_id),
        )
        bot = self._bot(db, attention["bot_id"])
        self._publish(db, bot, f"order-{order_state}:{attention_id}", "assistant", message, attention_id=attention_id, notify=notify)
        result = {"attention_id": attention_id, "attention_state": state, **outcome}
        if request_id := resolution.get("request_id"):
            db.execute(
                "UPDATE bot_commands SET result=? WHERE owner_id=? AND request_id=?",
                (encode(result), self.owner_id, request_id),
            )
        return result

    def _recover_order_fill(self, db, stack, attention, card, *, notify=True):
        from trade_compass_agent.runtime.tools.portfolio import _get_portfolio

        if attention["state"] != "waiting_price":
            return None
        portfolio = _get_portfolio(stack)
        trade = next((item for item in portfolio.trades if item.trade_id in {
            f"card-{attention['id']}", f"card-{attention['id'][:12]}",
        }), None)
        if trade is None:
            return None
        if (trade.symbol, trade.account.value, trade.side, trade.quantity) != (
            card.symbol, card.account, card.side, card.quantity,
        ) or not card.price_min <= trade.price <= card.price_max:
            raise BotError("ledger_conflict", "成交回执与订单卡片不一致，请核对流水")
        return self._record_order_fill(db, attention, card, {
            "trade_id": trade.trade_id, "price": trade.price, "quantity": trade.quantity,
            "fee": portfolio.estimate_fee(trade),
        }, notify=notify)

    def _record_order_fill(self, db, attention, card, fill, *, notify):
        from trade_compass_agent.bots.orders import order_caption

        order = order_caption(card.symbol, card.side, fill["quantity"])
        summary = f"订单已成交：{order}，成交价 {fill['price']} 元（费用 {fill['fee']} 元）。"
        return self._save_order_outcome(db, attention, {
            "status": "executed", "trade_id": fill["trade_id"], "executed_price": fill["price"],
            "quantity": fill["quantity"], "fee": fill["fee"],
        }, summary, notify=notify)

    def _settle_approved_order(self, stack, attention_id: str, *, initial=False):
        """Call under the portfolio lock. Check the ledger before every recovery or retry."""
        from trade_compass_agent.bots.orders import OrderCardPayload, execute_bound_order_card
        from trade_compass_agent.data.providers import ProviderError
        from trade_compass_agent.portfolio.trading_policy import TradeRejected
        from trade_compass_agent.runtime.tools.portfolio import _latest_execution_price

        with self.connect(write=True) as db:
            row = db.execute("SELECT * FROM bot_attentions WHERE id=? AND state='waiting_price'", (attention_id,)).fetchone()
            if row is None:
                return None
            attention = dict(row)
            card = OrderCardPayload.model_validate_json(attention["payload"])
            if digest(json.loads(attention["payload"])) != attention["payload_sha256"]:
                return self._save_order_outcome(db, attention, {"status": "rejected", "error": "订单卡片内容校验失败"}, "订单卡片内容校验失败，未执行。", notify=not initial)
            if recovered := self._recover_order_fill(db, stack, attention, card, notify=not initial):
                return recovered
            if card.expires_at <= now():
                return self._save_order_outcome(db, attention, {"status": "expired"}, "订单已过期，未成交。", notify=True)

        if not initial:
            try:
                live_price, _ = _latest_execution_price(stack, card.symbol)
            except (ProviderError, ValueError, OSError):
                return None
            if not card.price_min <= live_price <= card.price_max:
                return None

        def check_expiry():
            if card.expires_at <= now():
                raise TradeRejected("订单已过截止时间", "expired")

        fill = execute_bound_order_card(
            stack, card, trade_id=f"card-{attention_id}", decision_id=f"cdec-{attention_id}",
            execution_guard=check_expiry,
        )
        with self.connect(write=True) as db:
            if fill.get("status") == "executed":
                return self._record_order_fill(db, attention, card, fill, notify=not initial)
            code = fill.get("code", "")
            if code == "expired":
                return self._save_order_outcome(db, attention, {"status": "expired"}, "订单已过期，未成交。", notify=not initial)
            if code in {"outside_price_band", "market_closed"}:
                if not initial:
                    return None
                return self._save_order_outcome(db, attention, {
                    "status": "waiting_price", "current_price": fill.get("current_price"),
                }, f"已批准 {card.symbol} 订单，等待价格进入区间 [{card.price_min}, {card.price_max}]。")
            if not initial and code in {"stale_quote", "sample_quote", "no_market_trades", "quote_unavailable"}:
                return None
            error = str(fill.get("error") or "订单未满足模拟成交校验条件")
            if not initial and code == "security_suspended":
                db.execute("UPDATE bot_conditional_orders SET error=?,last_checked_at=? WHERE attention_id=?",
                           (error, now(), attention_id))
                return None
            details = {"suspension": fill["suspension"]} if code == "security_suspended" else {}
            return self._save_order_outcome(db, attention, {"status": "rejected", "error": error, "code": code, **details},
                                            f"同意后未能成交：{error}", notify=not initial)

    def create_decision(self, request: DecisionCreateInput, *, actor: str = "web") -> dict:
        try:
            return self.decisions.add(DecisionSpec(**request.model_dump(exclude={"request_id"})), actor=actor, request_id=request.request_id)
        except PermissionError as exc:
            raise BotError("forbidden", str(exc), 403) from exc
        except ValueError as exc:
            raise BotError("invalid_decision", str(exc), 409) from exc

    def update_decision(self, decision_id: str, request: DecisionUpdateInput, *, actor: str = "web") -> dict:
        try:
            return self.decisions.update(
                decision_id,
                expected_revision=request.expected_revision,
                actor=actor,
                user_quote=request.user_quote,
                enabled=request.enabled,
                request_id=request.request_id,
            )
        except PermissionError as exc:
            raise BotError("forbidden", str(exc), 403) from exc
        except KeyError as exc:
            raise BotError("not_found", "找不到这条决定记录", 404) from exc
        except ValueError as exc:
            raise BotError("revision_conflict", str(exc), 409) from exc

    def remove_decision(self, decision_id: str, request: DecisionRemoveInput, *, actor: str = "web") -> dict:
        try:
            return self.decisions.remove(decision_id, expected_revision=request.expected_revision, actor=actor, request_id=request.request_id)
        except PermissionError as exc:
            raise BotError("forbidden", str(exc), 403) from exc
        except KeyError as exc:
            raise BotError("not_found", "找不到这条决定记录", 404) from exc
        except ValueError as exc:
            raise BotError("revision_conflict", str(exc), 409) from exc

    def save_memory(self, bot_id, request: MemoryInput, memory_id=None):
        payload = {"op": "memory", "bot": bot_id, "id": memory_id, **request.model_dump(mode="json")}
        with self.connect(write=True) as db:
            self._bot(db, bot_id)
            previous = self._command(db, request.request_id, payload)
            if previous is not None:
                return previous
            if memory_id:
                old = self._owned(db, "bot_memories", bot_id, memory_id)
                self._revision(old, request.expected_revision)
                if old["state"] != "active":
                    raise BotError("memory_removed", "这条记忆已移除")
                db.execute("INSERT OR IGNORE INTO bot_memory_revisions VALUES(?,?,?,?)", (memory_id, old["revision"], encode(old), now()))
                revision = old["revision"] + 1
                db.execute("UPDATE bot_memories SET content=?,pinned=?,revision=?,updated_at=? WHERE id=?", (request.content, request.pinned, revision, now(), memory_id))
            else:
                memory_id, revision = uuid4().hex, 1
                db.execute("INSERT INTO bot_memories VALUES(?,?,?,?,?,?,?,?,?)", (memory_id, bot_id, 1, request.content, request.pinned, "active", None, now(), now()))
            self._event(db, bot_id, "memory_updated", request.request_id, {"memory_id": memory_id}, state="consumed")
            db.execute("INSERT INTO bot_memory_revisions VALUES(?,?,?,?)", (memory_id, revision, encode(self._owned(db, "bot_memories", bot_id, memory_id)), now()))
            return self._remember(db, request.request_id, payload, {"id": memory_id, "revision": revision})

    def remove_memory(self, bot_id, memory_id, request: RevisionCommand):
        payload = {"op": "remove_memory", "bot": bot_id, "id": memory_id, **request.model_dump()}
        with self.connect(write=True) as db:
            previous = self._command(db, request.request_id, payload)
            if previous is not None:
                return previous
            old = self._owned(db, "bot_memories", bot_id, memory_id)
            self._revision(old, request.expected_revision)
            db.execute("INSERT OR IGNORE INTO bot_memory_revisions VALUES(?,?,?,?)", (memory_id, old["revision"], encode(old), now()))
            db.execute("UPDATE bot_memories SET state='removed',revision=revision+1,updated_at=? WHERE id=?", (now(), memory_id))
            result = self._owned(db, "bot_memories", bot_id, memory_id)
            db.execute("INSERT INTO bot_memory_revisions VALUES(?,?,?,?)", (memory_id, result["revision"], encode(result), now()))
            self._event(db, bot_id, "memory_removed", request.request_id, {"memory_id": memory_id}, state="consumed")
            return self._remember(db, request.request_id, payload, result)

    def _new_work(self, db, bot_id, title, objective, *, event_id=None, responsibility_id=None):
        work_id, stamp = uuid4().hex, now()
        db.execute(
            "INSERT INTO bot_work_items(id,bot_id,responsibility_id,title,objective,state,revision,origin_event_id,created_at,updated_at) VALUES(?,?,?,?,?,'queued',1,?,?,?)",
            (work_id, bot_id, responsibility_id, title, objective, event_id, stamp, stamp),
        )
        work = dict(db.execute("SELECT * FROM bot_work_items WHERE id=?", (work_id,)).fetchone())
        db.execute("INSERT INTO bot_work_revisions VALUES(?,?,?,?)", (work_id, 1, encode(work), stamp))
        return work_id

    @staticmethod
    def _queue_state(db, work_id):
        from trade_compass_agent.bots.delegation import QUEUED, for_child

        if for_child(db, work_id):
            return QUEUED
        return "close_queued" if db.execute("SELECT 1 FROM bot_close_checks WHERE work_id=?", (work_id,)).fetchone() else "queued"

    @staticmethod
    def interrupted_lab_trades(db, work, *, exclude_operation=None):
        if not work:
            return []
        return [dict(row) for row in db.execute(
            "SELECT json_extract(o.receipt,'$.lab_id') AS lab_id,o.args_digest AS trade_id "
            "FROM bot_operations o JOIN bot_runs r ON r.run_id=o.run_id JOIN job_runs j ON j.id=r.run_id "
            "WHERE r.work_id=? AND r.work_revision=? AND o.tool='bot_trade_lab' AND o.id!=COALESCE(?, '') "
            "AND (o.state='unknown' OR (o.state='completed' AND j.status NOT IN ('running','completed'))) "
            "ORDER BY o.created_at,o.id",
            (work["id"], work["revision"], exclude_operation),
        )]

    @staticmethod
    def _lab_trade_in_run(db, run_id):
        return db.execute(
            "SELECT 1 FROM bot_operations WHERE run_id=? AND tool='bot_trade_lab' AND state IN ('unknown','completed')",
            (run_id,),
        ).fetchone() is not None

    def _retry_state(self, db, run):
        if run["event_id"]:
            attempts = db.execute(
                "SELECT COUNT(*) FROM bot_runs r JOIN job_runs j ON j.id=r.run_id WHERE r.event_id=? AND j.status NOT IN ('model_limited','interrupted')",
                (run["event_id"],),
            ).fetchone()[0]
        else:
            attempts = db.execute(
                "SELECT COUNT(*) FROM bot_runs r JOIN job_runs j ON j.id=r.run_id WHERE r.work_id=? AND r.work_revision=? "
                "AND (j.status IN ('running','failed','timed_out') OR (j.status='skipped' AND EXISTS ("
                "SELECT 1 FROM bot_delegations WHERE child_work_id=r.work_id)))",
                (run["work_id"], run["work_revision"]),
            ).fetchone()[0]
        unknown = db.execute("SELECT 1 FROM bot_operations WHERE run_id=? AND state='unknown'", (run["run_id"],)).fetchone()
        retry = attempts < 2 and not unknown
        if retry:
            db.execute("UPDATE bot_runs SET retry_after=? WHERE run_id=?", ((datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(), run["run_id"]))
        return retry

    def read_experiment(self, bot_id, experiment_id):
        with self.connect() as db:
            self._bot(db, bot_id)
            row = db.execute("SELECT o.* FROM bot_operations o JOIN bot_runs r ON r.run_id=o.run_id WHERE o.id=? AND r.bot_id=?", (experiment_id, bot_id)).fetchone()
            if row is None:
                raise BotError("not_found", "找不到这次验证", 404)
            return {**dict(row), "receipt": json.loads(row["receipt"]) if row["receipt"] else None}

    def _maintain_attentions_and_conditional_orders(self, *, config=None) -> None:
        from dataclasses import replace
        from trade_compass_agent.config import load_app_config
        from trade_compass_agent.portfolio.trading_policy import portfolio_transaction
        from trade_compass_agent.runtime.market_stack import MarketStack

        stamp = now()
        with self.connect(write=True) as db:
            expired = db.execute(
                "SELECT * FROM bot_attentions WHERE state='open' AND expires_at IS NOT NULL AND expires_at<=?",
                (stamp,),
            ).fetchall()
            for row in expired:
                self._expire_open_attention(db, self._bot(db, row["bot_id"]), row, stamp)
            waiting = db.execute("SELECT attention_id FROM bot_conditional_orders WHERE state='waiting_price'").fetchall()
        if not waiting:
            return

        app_cfg = config or load_app_config()
        if Path(app_cfg.data_dir).resolve() != self.data_dir.resolve():
            app_cfg = replace(app_cfg, data_dir=self.data_dir, memory_dir=self.memory_dir)
        stack = MarketStack.from_config(app_cfg)
        ledger_path = self.data_dir / "paper_trades.jsonl"
        for row in waiting:
            with portfolio_transaction(ledger_path):
                self._settle_approved_order(stack, row["attention_id"])

    def maintain(self, *, automatic=True, research_automatic=False, config=None):
        from trade_compass_agent.bots.announcement_review import PENDING, RUNNING
        from trade_compass_agent.bots.close_review import expire_queued, schedule
        from trade_compass_agent.bots.delegation import reconcile
        from trade_compass_agent.bots.market_assessment import reset_running
        from trade_compass_agent.bots.price_analysis import settle_pending as settle_price_analyses
        from trade_compass_agent.bots.workflow import recover_workflow_work
        from trade_compass_agent.bots.work_events import maintain_work_subscriptions, run_batch

        with self.connect(write=True) as db:
            recover_workflow_work(db)
        stamp = now()
        with self.connect(write=True) as db:
            # Earlier scheduler versions could close a live lease as an orphan.
            # Settle its pending event/work once without replaying possible writes.
            expired = db.execute("""
                SELECT r.*, j.status FROM bot_runs r JOIN job_runs j ON j.id=r.run_id
                WHERE (r.lease_until<? OR r.deadline<=?) AND (
                    j.status='running' OR (j.status='failed' AND j.error LIKE 'stale run reaped:%'
                        AND r.lease_token IS NOT NULL AND NOT EXISTS (
                            SELECT 1 FROM bot_runs newer WHERE newer.rowid>r.rowid AND
                            (newer.event_id=r.event_id OR newer.work_id=r.work_id))))
            """, (stamp, stamp)).fetchall()
            for run in expired:
                if run["purpose"] == "work" and not run["work_id"] and json.loads(run["checkpoint"]).get("stage") == "discovery":
                    db.execute("UPDATE job_runs SET status='timed_out',finished_at=?,error='研究运行租约已到期' "
                               "WHERE id=?", (stamp, run["run_id"]))
                    continue
                review_lab_trade = self._lab_trade_in_run(db, run["run_id"])
                legacy = run["status"] == "failed"
                retry = not legacy and not review_lab_trade and self._retry_state(db, run)
                if legacy:
                    db.execute("UPDATE bot_runs SET lease_token=NULL WHERE run_id=?", (run["run_id"],))
                else:
                    db.execute("UPDATE job_runs SET status='timed_out',finished_at=?,error='执行中断，租约或期限已到' WHERE id=?", (stamp, run["run_id"]))
                message = _LAB_TRADE_REVIEW if review_lab_trade else "执行中断，已有记录已保留"
                if run["work_id"]:
                    db.execute(
                        "UPDATE bot_work_items SET state=?,outcome=?,updated_at=? WHERE id=? AND revision=? AND state IN ('active','delegation_active')",
                        (self._queue_state(db, run["work_id"]) if retry else "paused" if review_lab_trade else "failed",
                         message, stamp, run["work_id"], run["work_revision"]),
                    )
                if run["event_id"]:
                    review = run["purpose"] == "assessment"
                    db.execute("UPDATE bot_events SET state=? WHERE id=? AND state=?", (
                        (PENDING if review else "pending") if retry else "failed",
                        run["event_id"], RUNNING if review else "processing",
                    ))
                    if review:
                        reset_running(db, run["event_id"], PENDING if retry else "failed")
                if run["purpose"] != "assessment" and self._queue_state(db, run["work_id"]) == "queued" and run_batch(db, run["run_id"]) is None:
                    bot = self._bot(db, run["bot_id"])
                    self._publish(db, bot, f"interrupted:{run['run_id']}", "assistant",
                                  message if review_lab_trade else "刚才的处理已中断，已有资料和记录已保留。",
                                  work_id=run["work_id"])
            reconcile(self, db, stamp)
            reviews = db.execute(
                "SELECT o.id,o.receipt,j.status FROM bot_operations o JOIN job_runs j ON j.id=o.run_id WHERE o.tool='bot_review_experiment' AND o.state='running' AND j.status!='running'"
            ).fetchall()
            for review in reviews:
                audit = json.loads(review["receipt"])
                audit.update(finished_at=stamp, diagnostics={"cause": "ExecutionInterrupted", "run_status": review["status"], "issues": []})
                db.execute("UPDATE bot_operations SET state='failed',receipt=? WHERE id=?", (encode(audit), review["id"]))

        self._maintain_attentions_and_conditional_orders(config=config)
        if automatic or research_automatic:
            with self.connect(write=True) as db:
                tracking.release_due(self, db, now())
        if not automatic:
            return

        maintain_work_subscriptions(self)
        stamp = now()
        with self.connect(write=True) as db:
            settle_price_analyses(db, self.owner_id, stamp)
            expire_queued(db, stamp)
            schedule(self, db, stamp)
            for row in db.execute(
                "SELECT t.* FROM bot_triggers t JOIN bots b ON b.id=t.bot_id WHERE t.enabled=1 AND b.lifecycle='active' AND b.owner_id=?",
                (self.owner_id,),
            ).fetchall():
                bot = self._bot(db, row["bot_id"])
                if not bot["spec"]["autonomy_enabled"]:
                    continue
                trigger = Trigger.model_validate_json(row["spec"])
                if row["work_id"] and trigger.kind == "daily":
                    continue
                payload = None
                cursor = int(row["source_cursor"] or 0)
                if trigger.kind == "source_changed":
                    events = db.execute("SELECT * FROM bot_events WHERE bot_id=? AND kind='source_changed' AND seq>? ORDER BY seq LIMIT 100", (bot["id"], cursor)).fetchall()
                    relevant = [r for r in events if json.loads(r["payload"])["collection"] == trigger.collection]
                    if relevant:
                        payload = {"source_ids": [json.loads(r["payload"])["source_id"] for r in relevant], "event_ids": [r["id"] for r in relevant]}
                    if events:
                        db.execute("UPDATE bot_triggers SET source_cursor=? WHERE id=?", (str(events[-1]["seq"]), row["id"]))
                elif row["next_due_at"] and row["next_due_at"] <= stamp:
                    payload = {"due_at": row["next_due_at"], "observed_at": stamp}
                    if trigger.kind == "once":
                        db.execute("UPDATE bot_triggers SET enabled=0 WHERE id=?", (row["id"],))
                    else:
                        db.execute("UPDATE bot_triggers SET next_due_at=? WHERE id=?", (self._next_due(trigger, datetime.now(timezone.utc)), row["id"]))
                if payload is None:
                    continue
                if row["work_id"]:
                    cascades.release(self, db, row, stamp)
                else:
                    responsibility = self._owned(db, "bot_responsibilities", bot["id"], row["responsibility_id"])
                    if responsibility["state"] != "active":
                        continue
                    spec = ResponsibilitySpec.model_validate_json(responsibility["spec"])
                    payload.update(objective=spec.objective, responsibility_id=responsibility["id"],
                                   responsibility_revision=responsibility["revision"], condition=spec.trigger.model_dump(mode="json"))
                    self._event(db, bot["id"], "trigger", f"trigger:{row['id']}:{digest(payload)}", payload)
        watchdog.maintain(self, stamp=stamp, config=config)

    @staticmethod
    def _budget_day():
        local = datetime.now(ZoneInfo("Asia/Shanghai")).replace(hour=0, minute=0, second=0, microsecond=0)
        return local.astimezone(timezone.utc).isoformat(), (local + timedelta(days=1)).astimezone(timezone.utc).isoformat()

    def _run_allowance(self, db, bot, *, discovery=False):
        """Same admission decision for a claim and for an owner reading a paused queue."""
        day_start, reset_at = self._budget_day()
        used = db.execute(
            "SELECT COUNT(*) FROM bot_runs r JOIN job_runs j ON j.id=r.run_id "
            "WHERE r.bot_id=? AND j.created_at>=? AND j.status!='model_limited'",
            (bot["id"], day_start),
        ).fetchone()[0]
        limit = bot["spec"]["budget"]["runs_per_day"]
        return dict(used=used, limit=limit, reset_at=reset_at, available=used+int(discovery) < limit)

    def last_discovery_bot(self) -> str | None:
        """Resume rotation from an admitted run, including interrupted research.

        Only discovery claims the work lane without a work item. Checkpoints
        can change on failure or provider cooldown, but this binding cannot.
        """
        with self.connect() as db:
            row = db.execute(
                "SELECT r.bot_id FROM bot_runs r JOIN bots b ON b.id=r.bot_id "
                "JOIN job_runs j ON j.id=r.run_id WHERE b.owner_id=? "
                "AND r.purpose='work' AND r.work_id IS NULL AND r.event_id IS NULL "
                "ORDER BY j.created_at DESC, r.rowid DESC LIMIT 1",
                (self.owner_id,),
            ).fetchone()
        return row[0] if row else None

    def discovery_wait(self, db, bot):
        budget = self._run_allowance(db, bot, discovery=True)
        if budget["available"]:
            return None
        if budget["limit"] <= 1:
            return dict(reason="reserved_for_user")
        return dict(reason="daily_limit", reset_at=budget["reset_at"])

    def claim(self, purpose: str, *, work_id: str | None = None, parent_deadline: str | None = None, config=None, discovery=None):
        from trade_compass_agent.bots import market_assessment
        from trade_compass_agent.bots.announcement_review import RUNNING
        from trade_compass_agent.bots.close_review import active as close_active, context as close_context
        from trade_compass_agent.bots.delegation import ACTIVE, eligible, for_child
        from trade_compass_agent.bots.price_analysis import KIND as PRICE_ANALYSIS
        from trade_compass_agent.bots.work_events import live_batch, pending_batch
        from trade_compass_agent.ops.trading_calendar import is_trading_day

        if purpose not in {"coordinate", "work", "assessment"}:
            raise ValueError("Invalid execution purpose")
        if discovery is not None:
            if purpose != "work" or work_id:
                raise ValueError("Discovery requires the background work slot")
            discovery.check_service(self)
        if work_id and purpose != "work":
            raise ValueError("A specific work item requires work execution")
        stamp = now()
        if purpose == "assessment" and not is_trading_day(datetime.now(ZoneInfo("Asia/Shanghai")).date()):
            return None
        with self.connect(write=True) as db:
            if self._model_limited_until(db, config, stamp):
                return None
            busy = db.execute("SELECT COUNT(*) FROM bot_runs r JOIN job_runs j ON j.id=r.run_id WHERE r.purpose=? AND j.status='running'", (purpose,)).fetchone()[0]
            if busy >= (1 if purpose == "assessment" else 2):
                return None
            work_filter = (
                "w.id=? AND w.state IN ('queued','close_queued','delegation_queued')"
                if work_id
                else "(w.state IN ('queued','close_queued','delegation_queued') OR (w.state='waiting_source' AND EXISTS ("
                     "SELECT 1 FROM bot_work_event_batches x WHERE x.work_id=w.id AND x.state='pending' AND x.ready_at<=?))) "
                     "AND NOT EXISTS (SELECT 1 FROM bot_workflow_links l WHERE l.work_id=w.id AND l.managed=1)"
            )
            if discovery is not None:
                # Native research has its own workspace. Reserve one work slot for
                # explicit jobs, without making an active conversation a veto.
                if db.execute("SELECT 1 FROM bot_runs r JOIN job_runs j ON r.run_id=j.id "
                              "WHERE j.status='running' AND ((? AND r.purpose='coordinate') OR "
                              "(r.purpose='work' AND r.work_id IS NULL)) LIMIT 1",
                              (not discovery.native_research,)).fetchone():
                    return None
                if db.execute("SELECT 1 FROM bot_model_probes WHERE state IN ('queued','running')").fetchone():
                    return None
                candidates = [{"bot_id": discovery.bot_id, "event_id": None, "work_id": None}]
            elif purpose == "assessment":
                candidates = market_assessment.candidates(db, self.owner_id, stamp)
            else:
                candidates = db.execute(
                    "SELECT e.bot_id,e.id AS event_id,NULL AS work_id FROM bot_events e JOIN bots b ON b.id=e.bot_id WHERE e.state='pending' AND b.lifecycle!='archived' AND b.owner_id=? ORDER BY e.seq"
                    if purpose == "coordinate"
                    else f"SELECT w.bot_id,NULL AS event_id,w.id AS work_id FROM bot_work_items w JOIN bots b ON b.id=w.bot_id WHERE {work_filter} AND b.lifecycle='active' AND b.owner_id=? ORDER BY w.created_at",
                    (self.owner_id,) if purpose == "coordinate" else (work_id or stamp, self.owner_id),
                ).fetchall()
            for candidate in candidates:
                bot = self._bot(db, candidate["bot_id"])
                assessment_events = None
                assessment_parts = []
                price_assessment = purpose == "assessment" and candidate["kind"] == PRICE_ANALYSIS
                cooldown = db.execute("SELECT 1 FROM bot_runs WHERE (event_id=? OR work_id=?) AND retry_after>?", (candidate["event_id"], candidate["work_id"], stamp)).fetchone()
                if cooldown:
                    continue
                if not (discovery and discovery.native_research) and db.execute(
                    "SELECT 1 FROM bot_runs r JOIN job_runs j ON j.id=r.run_id WHERE r.bot_id=? "
                    "AND r.purpose=? AND j.status='running' AND (? OR r.work_id IS NOT NULL "
                    "OR COALESCE(json_extract(r.checkpoint,'$.stage'),'')!='discovery')",
                    (bot["id"], purpose, discovery is not None or purpose != "work"),
                ).fetchone():
                    continue
                if discovery is not None and not discovery.native_research and self.discovery_wait(db, bot):
                    continue
                work = self._owned(db, "bot_work_items", bot["id"], candidate["work_id"]) if candidate["work_id"] else None
                assignment = for_child(db, work["id"]) if work else None
                if assignment and not eligible(self, db, assignment, stamp):
                    continue
                close = close_context(db, work["id"]) if work else None
                if close and not close_active(close, bot, stamp):
                    continue
                batch_id = pending_batch(db, work, stamp) if work else None
                if batch_id and not live_batch(db, batch_id):
                    continue
                if work and work["state"] == "waiting_source":
                    if not batch_id:
                        continue
                    work.update(revision=work["revision"] + 1, continuation_count=0, state="queued", updated_at=stamp)
                    db.execute("UPDATE bot_work_items SET revision=?,continuation_count=0 WHERE id=?", (work["revision"], work["id"]))
                    db.execute("INSERT INTO bot_work_revisions VALUES(?,?,?,?)", (work["id"], work["revision"], encode(work), stamp))
                    db.execute("UPDATE bot_work_event_batches SET state='attached' WHERE id=?", (batch_id,))
                followup = cascades.delayed_followup(db, work, stamp) if work and not batch_id else None
                plan = tracking.work_plan(db, work)
                research_tracking = tracking.context(plan)
                if research_tracking and research_tracking["recurring"]:
                    focus = tracking.latest_focus(db, work)
                    if focus:
                        research_tracking["latest_focus"] = {key: focus[key] for key in ("checks", "reason")}
                    due = db.execute(
                        "SELECT payload FROM bot_events WHERE bot_id=? AND kind='research_review_due' "
                        "AND json_extract(payload,'$.work_id')=? AND json_extract(payload,'$.work_revision')=? "
                        "ORDER BY seq DESC LIMIT 1", (bot["id"], work["id"], work["revision"]),
                    ).fetchone()
                    if due:
                        payload = json.loads(due["payload"])
                        research_tracking["current_review"] = {
                            key: payload[key] for key in ("scheduled_for", "actual_wake_at")
                        }
                plan_is_current = plan and (plan.get("handoff") or research_tracking) and not db.execute(
                    "SELECT 1 FROM bot_events WHERE bot_id=? AND kind='work_plan_revised' "
                    "AND json_extract(payload,'$.work_id')=? LIMIT 1", (bot["id"], work["id"]),
                ).fetchone()
                if purpose == "assessment":
                    selection = market_assessment.select(self, db, candidate, candidates, bot, stamp)
                    if selection is None:
                        continue
                    event, assessment_events, assessment_parts = selection
                    db.executemany("UPDATE bot_events SET state=? WHERE id=?", [(RUNNING, part["id"]) for part, _ in assessment_parts])
                else:
                    event = dict(db.execute("SELECT * FROM bot_events WHERE id=?", (candidate["event_id"],)).fetchone()) if candidate["event_id"] else None
                    if event:
                        event["payload"] = json.loads(event["payload"])
                        payload = event["payload"]
                        if purpose == "coordinate" and payload.get("clarifies_event_id"):
                            inputs = self._clarification_inputs(db, bot["id"], payload)
                            payload["current_reply"] = payload["content"]
                            payload["content"] = "\n\n用户补充：".join(item["content"] for item in inputs)
                            payload["source_ids"] = list(dict.fromkeys(sid for item in inputs for sid in item.get("source_ids", [])))
                            if not payload.get("task_context"):
                                for item in reversed(inputs):
                                    if item.get("task_context"):
                                        payload["task_context"] = item["task_context"]
                                        break
                offer = handoff.offered_research(db, event)
                if event:
                    if event["kind"] == "trigger" and not bot["spec"]["autonomy_enabled"]:
                        continue
                    db.execute("UPDATE bot_events SET state=? WHERE id=?", (RUNNING if purpose == "assessment" else "processing", event["id"]))
                if work:
                    db.execute("UPDATE bot_work_items SET state=?,updated_at=? WHERE id=?",
                               (ACTIVE if assignment else "active", stamp, work["id"]))
                run_id, token = uuid4().hex, uuid4().hex
                # Renewable leases establish ownership. Only business and parent
                # deadlines can expire an otherwise healthy execution.
                deadlines = []
                review_claim = {}
                if discovery is not None:
                    review_claim = discovery.reserve(db, bot, run_id, config)
                    if not review_claim:
                        continue
                    if not review_claim["packet"].get("native_research"):
                        # Only legacy, fixed-step replays retain their original deadline.
                        seconds = min(bot["spec"]["budget"]["run_seconds"], 90)
                        deadlines.append((datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat())
                if price_assessment and not assessment_parts:
                    deadlines.append(candidate["expiry"])
                if assignment:
                    deadlines.append(assignment["deadline"])
                if parent_deadline:
                    deadlines.append(parent_deadline)
                if close:
                    local = datetime.fromisoformat(stamp).astimezone(ZoneInfo("Asia/Shanghai"))
                    midnight = (local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).astimezone(timezone.utc)
                    deadlines.append(midnight.isoformat())
                deadline = min(deadlines, default=None)
                lease = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()
                db.execute("INSERT INTO job_runs(id,job_id,trigger,status,started_at,created_at) VALUES(?,?,?,'running',?,?)", (run_id, f"bot:{bot['id']}", "agent", stamp, stamp))
                db.execute(
                    "INSERT INTO bot_runs(run_id,bot_id,work_id,purpose,bot_revision,work_revision,event_id,execution_session_id,lease_token,lease_until,deadline,generation) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
                    (run_id, bot["id"], work["id"] if work else None, purpose, bot["revision"], work["revision"] if work else None, event["id"] if event else None, f"bot-run-{run_id}", token, lease, deadline),
                )
                if review_claim:
                    db.execute("UPDATE bot_runs SET checkpoint=? WHERE run_id=?",
                               (encode({"stage": "discovery"}), run_id))
                if batch_id:
                    db.execute("INSERT INTO bot_work_event_runs(run_id,batch_id) VALUES(?,?)", (run_id, batch_id))
                link = db.execute("SELECT * FROM bot_workflow_links WHERE work_id=? AND bot_id=?", (work["id"], bot["id"])).fetchone() if work else None
                origin = db.execute("SELECT payload FROM bot_events WHERE id=? AND bot_id=?", (work["origin_event_id"], bot["id"])).fetchone() if work and work.get("origin_event_id") else None
                task_context = None
                if origin:
                    inputs = self._clarification_inputs(db, bot["id"], json.loads(origin["payload"]))
                    task_context = next((item["task_context"] for item in reversed(inputs) if item.get("task_context")), None)
                research_kind = "workflow" if link else "task" if task_context else "notes"
                research_inputs = []
                if (research_tracking and purpose == "work" and not batch_id and not assignment and not close
                        and not review_claim):
                    from trade_compass_agent.bots.discovery_work import attach_at_claim
                    research_inputs = attach_at_claim(self, db, bot, work)
                lab_trade_review = self.interrupted_lab_trades(db, work)
                return {
                    "run_id": run_id,
                    "bot": bot,
                    "work": work,
                    "event": event,
                    "token": token,
                    "deadline": deadline,
                    "session_id": f"bot-run-{run_id}",
                    "purpose": purpose,
                    **review_claim,
                    **({"close_review": close} if close else {}),
                    **({"assessment_events": assessment_events} if assessment_events is not None else {}),
                    **({"assessment_parts": assessment_parts} if assessment_parts else {}),
                    **({"event_batch": batch_id} if batch_id else {}),
                    **({"lab_trade_review": lab_trade_review} if lab_trade_review else {}),
                    **({"delayed_followup": followup} if followup else {}),
                    **({"work_plan": plan["plan"]} if plan_is_current else {}),
                    **({"research_tracking": research_tracking} if research_tracking else {}),
                    **({"discovery_inputs": research_inputs} if research_inputs else {}),
                    **({"research_offer": offer} if offer else {}),
                    "taint": "external" if review_claim or self._evidence_tainted(db, run_id) else "internal",
                    "research_kind": "delegation" if assignment else research_kind,
                    **({"delegation": json.loads(assignment["scope"])} if assignment else {}),
                    **({"workflow_link": dict(link)} if link else {}),
                }
        return None

    @staticmethod
    def _evidence_tainted(db, run_id):
        return db.execute(
            """
            WITH scope AS (
                SELECT r.bot_id, r.event_id, e.payload,
                       COALESCE(r.work_id, json_extract(e.payload,'$.work_id')) AS work_id
                FROM bot_runs r LEFT JOIN bot_events e ON e.id=r.event_id
                WHERE r.run_id=?
            )
            SELECT 1 FROM scope s
            LEFT JOIN bot_work_items w ON w.id=s.work_id AND w.bot_id=s.bot_id
            LEFT JOIN bot_events origin ON origin.id=w.origin_event_id
            WHERE json_extract(s.payload,'$.taint')='external'
               OR json_extract(origin.payload,'$.taint')='external'
               OR EXISTS (
                   SELECT 1 FROM bot_work_event_batches x JOIN bot_work_event_runs delivery ON delivery.batch_id=x.id
                   JOIN bot_work_event_links link ON link.batch_id=x.id JOIN bot_events external ON external.id=link.event_id
                   WHERE x.work_id=w.id AND json_extract(external.payload,'$.taint')='external'
               )
               OR EXISTS (
                   SELECT 1 FROM bot_runs history JOIN bot_evidence_reads seen ON seen.run_id=history.run_id
                   LEFT JOIN bot_events input ON input.id=history.event_id
                   WHERE history.bot_id=s.bot_id AND
                       (history.run_id=? OR history.work_id=w.id OR history.event_id IN (s.event_id,w.origin_event_id)
                        OR json_extract(input.payload,'$.work_id')=w.id OR EXISTS (
                            SELECT 1 FROM bot_events linked WHERE linked.bot_id=s.bot_id AND linked.kind='work_instruction'
                                AND json_extract(linked.payload,'$.work_id')=w.id
                                AND json_extract(linked.payload,'$.event_id')=history.event_id
                        ))
               )
            """,
            (run_id, run_id),
        ).fetchone() is not None

    def offer_is_reply_only(self, db, claim, action):
        # An external source may inform a reply, but cannot grant a new follow-up.
        return (action.kind == "offer_follow_up" and action.text.strip() and claim["purpose"] == "coordinate"
                and (claim.get("event") or {}).get("kind") == "user_message"
                and (claim.get("taint") == "external" or self._evidence_tainted(db, claim["run_id"])))

    def revision_target(self, db, claim, action):
        from trade_compass_agent.bots.delegation import for_work

        event = claim["event"]
        if not event or event["kind"] != "user_message":
            raise BotError("scope_violation", "修订需要当前用户输入", 403)
        linked = event["payload"].get("work_id")
        if linked and linked != action.work_id:
            raise BotError("scope_violation", "这条补充已绑定另一项工作")
        bot_id = claim["bot"]["id"]
        work = self._owned(db, "bot_work_items", bot_id, action.work_id)
        if work["state"] in {"cancelled", "completed"}:
            raise BotError("work_closed", "这项工作已结束")
        if for_work(db, work["id"]):
            raise BotError("delegation_scope", "这项委派只能按你同意的范围继续。", 403)
        current = None
        if not linked:
            if not action.work_reference:
                raise BotError("missing_work_revision", "请提供工作名称和当前版本", 422)
            # Only disclose the latest revision after binding the user's own words.
            current = action.work_reference.model_copy(update={"revision": work["revision"]})
            if not handoff.work_named_by_user(db, bot_id, event, current, work["id"]):
                raise BotError("scope_violation", "请只引用用户指明工作的原词。如果名称不能唯一匹配，请向用户确认。")
        return work["revision"], current

    def validate_memory_source(self, db, claim, action):
        bot, event = claim["bot"], claim["event"]
        if not bot["spec"]["capabilities"]["private_memory"] or not event or event["kind"] != "user_message":
            raise BotError("scope_violation", "记忆需要当前用户输入，且已开启私有记忆")
        sources = event["payload"].get("source_ids", [])
        if not sources or action.memory_source_id != sources[0]:
            raise BotError("invalid_evidence", "请使用当前用户消息的原文编号", 422)
        source = self._owned(db, "bot_sources", bot["id"], action.memory_source_id)
        if action.memory_quote not in self._read_verified(source):
            raise BotError("invalid_evidence", "记忆原文不属于当前用户消息")

    @staticmethod
    def validate_wakeup(claim, action, stamp):
        if claim["purpose"] != "work" or not claim["work"] or action.wake_at <= datetime.fromisoformat(stamp):
            raise BotError("invalid_wakeup", "跟进需要有效工作和未来时间")

    def require_internal_authority(self, db, claim):
        if claim.get("taint") == "external" or self._evidence_tainted(db, claim["run_id"]):
            raise BotError("external_taint", "当前工作包含外部资料，这项操作需要在对话中另行交办。", 403)
        if db.execute("SELECT 1 FROM bot_work_event_runs WHERE run_id=?", (claim["run_id"],)).fetchone():
            raise BotError("subscription_scope", "这次订阅只授权读取资料和继续原工作。", 403)

    def read_work_events(self, claim):
        from trade_compass_agent.bots.work_events import read_batch, run_batch

        with self.connect(write=True) as db:
            batch = run_batch(db, claim["run_id"])
            if batch is None or not self._valid(db, claim):
                raise BotError("subscription_scope", "当前工作没有可读取的订阅事件", 403)
            events = read_batch(db, batch["id"])
            db.execute("UPDATE bot_work_event_runs SET read_at=COALESCE(read_at,?) WHERE run_id=?", (now(), claim["run_id"]))
        return {"batch_id": batch["id"], "events": events}

    def check_work_event_source(self, claim, source_id):
        with self.connect() as db:
            if not self._valid(db, claim) or not db.execute(
                "SELECT 1 FROM bot_work_event_runs r JOIN bot_work_event_links l ON l.batch_id=r.batch_id "
                "JOIN bot_events e ON e.id=l.event_id WHERE r.run_id=? AND e.kind='announcement' "
                "AND json_extract(e.payload,'$.source_id')=?",
                (claim["run_id"], source_id),
            ).fetchone():
                raise BotError("subscription_scope", "这份资料不属于订阅工作本批次", 403)

    def valid(self, claim):
        with self.connect() as db:
            return self._valid(db, claim)

    def _valid(self, db, claim):
        from trade_compass_agent.bots.close_review import active as close_active, context as close_context
        from trade_compass_agent.bots.announcement_review import executable
        from trade_compass_agent.bots.delegation import ACTIVE, eligible, for_child
        from trade_compass_agent.bots.work_events import live_batch, run_batch

        if claim.get("parent_cancelled") and claim["parent_cancelled"]():
            return False
        row = db.execute(
            "SELECT r.*,j.status,b.revision,b.lifecycle,b.spec AS current_spec FROM bot_runs r JOIN job_runs j ON j.id=r.run_id JOIN bots b ON b.id=r.bot_id WHERE r.run_id=?",
            (claim["run_id"],),
        ).fetchone()
        if not row or row["status"] != "running" or row["lease_token"] != claim["token"] or row["lease_until"] < now() or (row["deadline"] is not None and row["deadline"] <= now()) or row["lifecycle"] == "archived":
            return False
        current_spec = BotSpec.model_validate_json(row["current_spec"]).model_dump()
        previous_spec = claim["bot"]["spec"]
        if row["purpose"] == "work" and not row["work_id"] and json.loads(row["checkpoint"]).get("stage") == "discovery":
            lane = claim.get("discovery")
            return bool(lane and row["bot_id"] == lane.bot_id and row["revision"] == row["bot_revision"]
                        and lane.authorized(self._bot(db, lane.bot_id)) and lane.valid(db, claim))
        if self._execution_policy(current_spec) != self._execution_policy(previous_spec):
            return False
        if row["purpose"] == "assessment":
            from trade_compass_agent.bots import market_assessment
            from trade_compass_agent.bots.observations import SHANGHAI, _market_phase
            from trade_compass_agent.bots.price_analysis import KIND, decisions

            if claim["event"]["kind"] == market_assessment.KIND or claim.get("assessment_parent"):
                if row["lifecycle"] != "active" or not current_spec["autonomy_enabled"]:
                    return False
                if claim.get("assessment_parent"):
                    return row["event_id"] == claim["assessment_parent"] and market_assessment.valid_part(
                        db, claim, row["event_id"], current_spec["capabilities"], now(),
                    )
                return row["event_id"] == claim["event"]["id"]
            if claim["event"]["kind"] == KIND:
                stamp = now()
                if (row["lifecycle"] != "active" or not current_spec["autonomy_enabled"]
                        or not current_spec["capabilities"]["market_data"]
                        or _market_phase(datetime.fromisoformat(stamp).astimezone(SHANGHAI)) != "trading"):
                    return False
                states = decisions(db, row["event_id"], claim["event"]["payload"]["expires_at"], stamp)
                return {event_id for event_id, item in states.items() if item["state"] == "eligible"} == set(claim["assessment_events"])
            return bool(row["lifecycle"] == "active" and current_spec["autonomy_enabled"]
                        and set(executable(db, row["event_id"])) == set(claim["assessment_events"]))
        if row["work_id"]:
            assignment = for_child(db, row["work_id"])
            if assignment and not eligible(self, db, assignment, now()):
                return False
            close = close_context(db, row["work_id"])
            if close and not close_active(close, {"id": row["bot_id"], "spec": current_spec}, now()):
                return False
            if (batch := run_batch(db, row["run_id"])) and not live_batch(db, batch["id"]):
                return False
            linked = db.execute("SELECT j.status FROM bot_workflow_links l LEFT JOIN job_runs j ON j.id=l.parent_run_id WHERE l.work_id=? AND l.managed=1", (row["work_id"],)).fetchone()
            if linked is not None and linked["status"] != "running":
                return False
            work = db.execute("SELECT * FROM bot_work_items WHERE id=?", (row["work_id"],)).fetchone()
            active_state = ACTIVE if assignment else "active"
            return bool(work and work["revision"] == row["work_revision"] and work["state"] == active_state and row["lifecycle"] == "active")
        return True

    def heartbeat(self, claim):
        with self.connect(write=True) as db:
            if not self._valid(db, claim):
                return False
            until = datetime.now(timezone.utc) + timedelta(seconds=30)
            if claim.get("discovery") and claim["packet"].get("native_research"):
                # _valid matched both lease tokens in this write transaction.
                from trade_compass_agent.bots.discovery_book import renew
                renew(db, claim["bot"]["id"], claim["run_id"], until.timestamp())
            db.execute("UPDATE bot_runs SET lease_until=? WHERE run_id=?", (until.isoformat(), claim["run_id"]))
            return True

    def execution_checkpoint(self, claim):
        with self.connect() as db:
            if not claim["work"]:
                event = claim.get("event")
                if claim["purpose"] != "coordinate" or not event or event["kind"] != "user_message":
                    return {}
                for row in db.execute(
                    "SELECT r.checkpoint FROM bot_runs r JOIN job_runs j ON j.id=r.run_id "
                    "WHERE r.bot_id=? AND r.event_id=? AND r.purpose='coordinate' "
                    "AND j.status IN ('interrupted','timed_out','running') "
                    "ORDER BY j.created_at DESC,r.rowid DESC",
                    (claim["bot"]["id"], event["id"]),
                ):
                    checkpoint = json.loads(row["checkpoint"])
                    if checkpoint.get("stage") == "tools" and checkpoint.get("policy") == self._checkpoint_policy(claim):
                        return checkpoint
                return {}
            rows = db.execute(
                "SELECT r.checkpoint,v.snapshot,j.status FROM bot_runs r JOIN job_runs j ON j.id=r.run_id JOIN bot_revisions v ON v.bot_id=r.bot_id AND v.revision=r.bot_revision "
                "WHERE r.work_id=? AND r.work_revision=? AND j.status IN ('completed','interrupted','timed_out') ORDER BY j.created_at DESC,r.rowid DESC",
                (claim["work"]["id"], claim["work"]["revision"]),
            ).fetchall()
            for row in rows:
                checkpoint = json.loads(row[0])
                # Only read-only delegated work can resume an expired lease's tool receipts.
                if row["status"] == "timed_out" and not (claim.get("delegation") and checkpoint.get("stage") == "tools"):
                    continue
                raw_prev_spec = json.loads(row["snapshot"])["spec"]
                normalized_prev = BotSpec.model_validate(raw_prev_spec).model_dump()
                legacy_policy = digest({k: v for k, v in raw_prev_spec.items() if k != "autonomy_enabled"})
                policy = self._checkpoint_policy({**claim, "bot": {"spec": normalized_prev}})
                compatible = {policy}
                if claim.get("research_kind") not in {"workflow", "task"} and not claim.get("event_batch"):
                    compatible.add(legacy_policy)
                if checkpoint.get("stage") in {"tools", "definition", "review"} and checkpoint.get("policy") in compatible and policy == self._checkpoint_policy(claim):
                    return checkpoint
        return {}

    @staticmethod
    def _execution_policy(spec):
        normalized = BotSpec.model_validate(spec).model_dump()
        return {**{k: v for k, v in normalized.items() if k != "autonomy_enabled"}, "budget": {k: v for k, v in normalized["budget"].items() if k != "run_seconds"}}

    @staticmethod
    def _checkpoint_policy(claim):
        policy = BotService._execution_policy(claim["bot"]["spec"])
        if claim.get("research_kind") in {"workflow", "task", "delegation"}:
            policy = {**policy, "research_contract": "workflow-report-v1"}
        if batch_id := claim.get("event_batch"):
            policy = {**policy, "event_batch": batch_id}
        return digest(policy)

    @staticmethod
    def _snapshot_run(row):
        run = dict(row)
        if not run["activity"]:
            run["activity"] = None
            return run
        activity = json.loads(run["activity"])
        if run["status"] != "running" and activity["outcome"] == "running":
            outcome = {
                "completed": "done", "degraded": "partial", "interrupted": "stopped",
                "skipped": "stopped", "model_limited": "stopped",
            }.get(run["status"], "failed")
            activity.update(outcome=outcome, revision=activity["revision"] + 1, phase=None, phase_kind=None)
            for entry in activity["entries"]:
                if entry["status"] == "running":
                    entry["status"] = "unknown"
        run["activity"] = activity
        return run

    def record_activity(self, claim, activity):
        if not activity:
            return
        with self.connect(write=True) as db:
            if self._valid(db, claim):
                db.execute("INSERT OR REPLACE INTO bot_run_activity(activity,run_id) VALUES (?,?)", (encode(activity), claim["run_id"]))

    def save_active_evidence(self, claim, evidence):
        with self.connect(write=True) as db:
            if not self._valid(db, claim):
                raise BotError("stale_run", "执行要求已改变，旧结果不发布")
            checkpoint = {"stage": "tools", "evidence": evidence, "policy": self._checkpoint_policy(claim), "action": None}
            db.execute("UPDATE bot_runs SET checkpoint=? WHERE run_id=?", (encode(checkpoint), claim["run_id"]))

    def checkpoint(self, claim, evidence, action=None, *, experiment=None, publication=None):
        with self.connect(write=True) as db:
            if not self._valid(db, claim) or not claim["work"]:
                raise BotError("stale_run", "执行要求已改变，旧结果不发布")
            if action and action.kind in AUTHORITY_ACTIONS:
                self.require_internal_authority(db, claim)
            work = self._owned(db, "bot_work_items", claim["bot"]["id"], claim["work"]["id"])
            count = work["continuation_count"] + 1
            state = self._queue_state(db, work["id"])
            if experiment and action:
                raise BotError("invalid_checkpoint", "实验提案与最终决定不能同时提交")
            checkpoint = {
                "stage": "definition" if experiment else "review" if action else "tools",
                "evidence": evidence,
                "policy": self._checkpoint_policy(claim),
                "action": action.model_dump(mode="json") if action else None,
            }
            if experiment:
                checkpoint["experiment"] = experiment.model_dump(mode="json")
            if publication is not None:
                if action is None or action.study is None or experiment is not None:
                    raise BotError("invalid_checkpoint", "报告进度需要关联研究原稿")
                checkpoint["publication"] = publication
            db.execute("UPDATE bot_runs SET checkpoint=?,publication_state='checkpoint' WHERE run_id=?", (encode(checkpoint), claim["run_id"]))
            db.execute("UPDATE job_runs SET status='completed',finished_at=?,message=? WHERE id=?", (now(), "研究进展已保存", claim["run_id"]))
            db.execute("UPDATE bot_work_items SET state=?,continuation_count=?,updated_at=? WHERE id=?", (state, count, now(), work["id"]))

    def _model_scope(self, config):
        llm = config.for_bot().llm
        # Native quota comes from the active account. API requests are grouped by configured model and key slot.
        profile = () if llm.provider == "codex" else (llm.model, llm.api_key_env)
        return digest((self.owner_id, llm.provider, profile))

    def _model_limited_until(self, db, config, stamp):
        if config is None:
            return None
        row = db.execute("SELECT limited_until FROM bot_model_cooldowns WHERE scope=? AND limited_until>?",
                         (self._model_scope(config), stamp)).fetchone()
        return row[0] if row else None

    def defer_model(self, claim, config, limited):
        from trade_compass_agent.bots.announcement_review import PENDING, RUNNING
        from trade_compass_agent.bots.market_assessment import KIND as MARKET_ASSESSMENT, reset_running
        from trade_compass_agent.bots.model_recovery import invalidate

        llm = config.for_bot().llm
        at = datetime.now(timezone.utc)
        if (limited.provider != llm.provider or (llm.provider != "codex" and limited.model != llm.model)
                or limited.until <= at):
            return False
        stamp = at.isoformat()
        until = limited.until.astimezone(timezone.utc).isoformat()
        outcome = "模型额度暂时受限，待恢复后继续。"
        with self.connect(write=True) as db:
            if not self._valid(db, claim):
                return False
            scope = self._model_scope(config)
            previous = self._model_limited_until(db, config, stamp)
            invalidate(db, scope, continuing=previous is not None)
            db.execute(
                "INSERT INTO bot_model_cooldowns VALUES(?,?) ON CONFLICT(scope) DO UPDATE SET limited_until=excluded.limited_until",
                (scope, max(previous or until, until)),
            )
            unsafe = db.execute(
                "SELECT 1 FROM bot_operations WHERE run_id=? AND (state='unknown' OR tool IN (?,?))",
                (claim["run_id"], *_MODEL_RESUME_REVIEW_TOOLS),
            ).fetchone()
            lane = claim.get("discovery")
            if lane:
                lane.release(db, claim, "model_limited")
            db.execute("UPDATE job_runs SET status='model_limited',message=?,finished_at=? WHERE id=?",
                       (outcome, stamp, claim["run_id"]))
            db.execute("UPDATE bot_runs SET checkpoint=? WHERE run_id=?",
                       (encode({"stage": "model_wait", "limited_until": until}), claim["run_id"]))
            bot = claim["bot"]
            if work := claim["work"]:
                if unsafe:
                    outcome = "模型额度暂时受限。已有操作记录，请核对后再继续这项工作。"
                    db.execute("UPDATE bot_work_items SET state='paused',outcome=?,updated_at=? WHERE id=?",
                               (outcome, stamp, work["id"]))
                else:
                    db.execute("UPDATE bot_work_items SET state=?,updated_at=? WHERE id=?", (self._queue_state(db, work["id"]), stamp, work["id"]))
            if event := claim["event"]:
                review = claim["purpose"] == "assessment"
                db.execute("UPDATE bot_events SET state=? WHERE id=? AND state=?",
                           ("failed" if unsafe else PENDING if review else "pending", event["id"],
                            RUNNING if review else "processing"))
                if event["kind"] == MARKET_ASSESSMENT:
                    reset_running(db, event["id"], "failed" if unsafe else PENDING)
            if not previous and not lane and not claim.get("close_review") and not claim.get("delegation"):
                resume = limited.until.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
                self._publish(db, bot, f"model-limit:{claim['run_id']}", "assistant",
                              f"模型额度暂时受限，待处理事项已保留。预计 {resume}（上海时间）后继续。",
                              limited_until=until)
            return True

    def interrupt_for_shutdown(self, claim):
        self.fail(claim, "服务正在重启，已有进度已保存。", interrupted=True, cause="ServiceShutdown")

    def fail(self, claim, reason, *, cancelled=False, timed_out=False, interrupted=False, cause="", stage=None):
        from trade_compass_agent.bots.delegation import reconcile
        from trade_compass_agent.bots.announcement_review import PENDING, RUNNING
        from trade_compass_agent.bots.market_assessment import KIND as MARKET_ASSESSMENT, reset_running
        from trade_compass_agent.bots.work_events import run_batch

        with self.connect(write=True) as db:
            row = db.execute("SELECT r.*,j.status FROM job_runs j JOIN bot_runs r ON r.run_id=j.id WHERE j.id=? AND r.lease_token=?", (claim["run_id"], claim["token"])).fetchone()
            if not row or row["status"] != "running" or (interrupted and not self._valid(db, claim)):
                return
            if lane := claim.get("discovery"):
                status = "interrupted" if interrupted else "timed_out" if timed_out else "skipped" if cancelled else "failed"
                lane.release(db, claim, "interrupted" if status != "failed" else "execution_failed")
                db.execute("UPDATE job_runs SET status=?,finished_at=?,error=? WHERE id=?",
                           (status, now(), reason, claim["run_id"]))
                return
            batch = run_batch(db, claim["run_id"])
            review = row["purpose"] == "assessment"
            interrupted_assignment = claim.get("delegation") and cancelled and self._valid(db, claim)
            review_lab_trade = self._lab_trade_in_run(db, claim["run_id"])
            if interrupted:
                unsafe = db.execute(
                    "SELECT 1 FROM bot_operations WHERE run_id=? AND (state='unknown' OR tool IN (?,?))",
                    (claim["run_id"], *_MODEL_RESUME_REVIEW_TOOLS),
                ).fetchone() is not None
                retry = not unsafe
                if unsafe and not review_lab_trade:
                    reason = "服务中断前有待核对的操作，请核对结果后再继续。"
                status = "interrupted"
            else:
                unsafe = False
                retry = not review_lab_trade and (review or not cancelled or interrupted_assignment) and self._retry_state(db, row)
                status = "timed_out" if timed_out else "skipped" if cancelled else "failed"
            stamp = now()
            db.execute("UPDATE job_runs SET status=?,error=?,finished_at=? WHERE id=?", (status, reason, stamp, claim["run_id"]))
            checkpoint = json.loads(row["checkpoint"]) if interrupted else {}
            checkpoint.setdefault("stage", stage or claim["purpose"])
            checkpoint.update(cause=cause, failed_at=stamp)
            db.execute("UPDATE bot_runs SET checkpoint=? WHERE run_id=?", (encode(checkpoint), claim["run_id"]))
            if claim["work"]:
                work = claim["work"]
                state = ("paused" if review_lab_trade or unsafe else self._queue_state(db, work["id"])
                         if retry or (batch and cancelled) else "failed")
                db.execute("UPDATE bot_work_items SET state=?,outcome=?,updated_at=? WHERE id=? AND revision=? AND state IN ('active','delegation_active')",
                           (state, _LAB_TRADE_REVIEW if review_lab_trade else reason, stamp, work["id"], work["revision"]))
            if claim["event"]:
                db.execute("UPDATE bot_events SET state=? WHERE id=? AND state=?", (
                    (PENDING if review else "pending") if retry else "failed", claim["event"]["id"],
                    RUNNING if review else "processing",
                ))
                if claim["event"]["kind"] == MARKET_ASSESSMENT:
                    reset_running(db, claim["event"]["id"], PENDING if retry else "failed")
            if claim.get("delegation"):
                reconcile(self, db, now())
            elif not review and batch is None and not claim.get("close_review") and not (interrupted and retry):
                bot = self._bot(db, claim["bot"]["id"])
                self._publish(db, bot, f"failed:{claim['run_id']}", "assistant", _LAB_TRADE_REVIEW if review_lab_trade else reason,
                              work_id=claim["work"]["id"] if claim["work"] else None)

    def _insert_attention(
        self,
        db,
        bot: dict,
        *,
        work_id: str | None,
        run_id: str | None,
        kind: str,
        dedupe_key: str,
        title: str,
        question: str,
        choices: list[str],
        uncertainty: str = "",
        evidence_refs: list[str] | None = None,
        payload_dict: dict | None = None,
        expires_at: str | None = None,
        symbol: str = "",
        responsibility_id: str = "",
        request_id: str | None = None,
    ) -> tuple[str | None, dict | None, bool]:
        """Insert a deduplicated Attention card unless suppressed by a human Decision Record."""
        suppressed = None if kind in {*ACKNOWLEDGEMENT_KINDS, "delegation"} else self.decisions.match_suppression(
            attention_kind=kind,
            dedupe_key=dedupe_key,
            symbol=symbol,
            responsibility_id=responsibility_id,
            action_category=kind,
        )
        if suppressed is not None:
            origin = suppressed.get("origin_attention_id")
            confirmed = origin and db.execute(
                "SELECT 1 FROM bot_attentions WHERE id=? AND bot_id=? AND state='resolved' "
                "AND json_extract(resolution,'$.decision_record_id')=?",
                (origin, bot["id"], suppressed["id"]),
            ).fetchone()
            proposal_key = digest([kind, dedupe_key])[:24]
            attempt = run_id or (f"request:{request_id}" if request_id is not None else f"proposal:{proposal_key}")
            self._event(
                db,
                bot["id"],
                "attention_suppressed",
                f"suppressed:{attempt}:{suppressed['id']}:{proposal_key}",
                {
                    "decision_id": suppressed["id"], "decision_kind": suppressed["kind"],
                    "decision_revision": suppressed.get("revision"), "user_quote": suppressed["user_quote"],
                    "kind": kind, "symbol": symbol, "title": title, "proposal_question": question,
                    "run_id": run_id, "work_id": work_id, "responsibility_id": responsibility_id or None,
                    **({"origin_attention_id": origin} if confirmed else {}),
                },
                state="consumed",
            )
            return None, suppressed, False

        existing = db.execute(
            "SELECT id FROM bot_attentions WHERE bot_id=? AND dedupe_key=? "
            "AND state IN ('open','waiting_price','skill_review','skill_applying','skill_save_paused','delegation_review') LIMIT 1",
            (bot["id"], dedupe_key),
        ).fetchone()
        if existing:
            return existing["id"], None, False

        aid = uuid4().hex
        stamp = now()
        payload_str = encode(payload_dict) if payload_dict is not None else None
        payload_sha = digest(payload_dict) if payload_dict is not None else None
        db.execute(
            "INSERT INTO bot_attentions(id,bot_id,work_id,run_id,kind,dedupe_key,revision,title,question,choices,"
            "uncertainty,evidence_refs,payload,payload_sha256,expires_at,state,answer,resolution,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,1,?,?,?,?,?,?,?,?,?,NULL,NULL,?,?)",
            (
                aid,
                bot["id"],
                work_id,
                run_id,
                kind,
                dedupe_key,
                title,
                question,
                encode(choices),
                uncertainty,
                encode(list(evidence_refs or [])),
                payload_str,
                payload_sha,
                expires_at,
                {"skill": "skill_review", "delegation": "delegation_review"}.get(kind, "open"),
                stamp,
                stamp,
            ),
        )
        return aid, None, True

    def _responsibility_attention(self, db, bot, run_id, spec):
        target = self.validate_responsibility_proposal(db, bot, spec)
        feedback = None
        title = "确认新增长期职责"
        proposal = spec.model_dump(mode="json")
        detail = spec.objective
        if isinstance(spec.trigger, AnnouncementTrigger):
            title = "确认观察证券公告"
            symbol = spec.trigger.symbol
            proposal["objective"] = f"观察 {symbol} 的全部新增公告"
            detail = f"同意后，{symbol} 的全部新增公告将记入观察回放。"
            feedback = "请确认公告观察的范围。"
        elif isinstance(spec.trigger, HoldingAnnouncementsTrigger):
            from trade_compass_agent.data.announcements import SOURCE

            title = "确认观察持仓公告"
            if spec.trigger.review_documents:
                proposal["objective"] = "核对持仓股公告正文"
                detail = "按当前模拟持仓观察公开公告，读取待复核公告的正文并核对重要事项。结果只写观察回放。"
            else:
                proposal["objective"] = "观察持仓股公告"
                detail = "按当前模拟持仓观察公开公告并标记待复核事项。结果记入观察回放。"
            detail += f"来源为{SOURCE}。新持仓从来源可核实的最近披露日建立基线。覆盖缺口会在回放中标明。"
            feedback = "请确认持仓公告观察的范围。"
        elif isinstance(spec.trigger, WorkEventsTrigger):
            trigger = spec.trigger
            title = "确认订阅观察事件"
            subject = (
                f"实验仓「{self._owned(db, 'bot_labs', bot['id'], trigger.lab_id)['name']}」的实际持仓"
                if trigger.lab_id else "、".join(trigger.symbols)
            )
            detail = f"{subject}的观察事件将送入「{target['title']}」，核对结果保存在原工作。"
        elif isinstance(spec.trigger, SignalReviewTrigger):
            title = "确认观察到期信号"
            proposal["objective"] = "观察信号到期后的价格表现"
            detail = "同意后跟进已记账、尚未到期的信号和此后的新信号。收盘后核对价格，结果记入观察回放。"
            feedback = "请确认信号观察的标的与周期。"
        elif isinstance(spec.trigger, CloseReviewTrigger):
            title = "确认收盘复查"
            detail = f"交易日 15:15（北京时间）后复查。只在同一判断有变化时更新。\n\n{spec.objective}"
            feedback = "请确认要持续复查的命题。"
        elif isinstance(spec.trigger, HoldingSuspensionTrigger):
            from trade_compass_agent.bots.risk_observations import supersede_changed_account_drafts

            trigger = spec.trigger
            subject = "全部模拟账户"
            if trigger.account is not None:
                scope = target
                supersede_changed_account_drafts(db, bot["id"], trigger, scope, now())
                proposal["risk_scope"] = scope
                subject = scope["account_name"]
            title = "确认观察持仓股停牌"
            proposal["objective"] = f"观察{subject}持仓股停牌"
            detail = "按当前股票持仓核对交易所公布的停牌时段。覆盖缺口也会记入回放。"
            feedback = "请确认停牌观察的账户范围。"
        elif isinstance(spec.trigger, RiskTrigger):
            from trade_compass_agent.bots.risk_observations import supersede_changed_account_drafts

            trigger = spec.trigger
            scope = target
            supersede_changed_account_drafts(db, bot["id"], trigger, scope, now())
            proposal["risk_scope"] = scope
            title = "确认观察账户风控"
            if trigger.kind == "account_drawdown":
                proposal["objective"] = f"观察{scope['account_name']}净值回撤"
                detail = "从本次观察开始累计有效净值峰值。账户资金或计费口径变化后重新建立基线。结果先记入回放。"
            else:
                proposal["objective"] = f"观察{scope['account_name']}的 {trigger.symbol} 止损价"
                detail = "当前账户持有该证券时，才核对价格是否达到止损线。结果先记入回放。"
            feedback = "请确认账户和观察阈值。"
        attention = self._insert_attention(
            db, bot, work_id=None, run_id=run_id, kind="responsibility",
            dedupe_key=f"responsibility:{digest(proposal)[:24]}", title=title, question=detail,
            choices=[], payload_dict=proposal,
        )
        return (*attention, feedback)

    def _paired_drawdown_attention(self, db, bot, run_id, drawdown, announcement_id, suppressed, announcement_new):
        if isinstance(drawdown, AccountDrawdownTrigger):
            try:
                risk_id, risk_suppressed, risk_new, feedback = self._responsibility_attention(
                    db, bot, run_id, ResponsibilitySpec(objective="观察账户净值回撤", trigger=drawdown),
                )
            except BotError as exc:
                if exc.code != "risk_account_unavailable":
                    raise
                drawdown = "needs_details"
            else:
                if announcement_new and risk_new:
                    self._publish(db, bot, f"result:{run_id}:drawdown", "assistant", feedback,
                                  run_id=run_id, attention_id=risk_id, notify=False)
                if announcement_new:
                    return announcement_id, None, True, "请确认持仓公告的观察范围。"
                if risk_new:
                    return risk_id, None, True, feedback
                return announcement_id or risk_id, suppressed or risk_suppressed, False, ""
        detail = {
            "market_permission": "启用行情权限后，可以继续交办账户净值回撤观察。",
            "needs_account": "请指定要观察回撤的模拟账户。",
            "needs_threshold": "请补充这个模拟账户的净值回撤百分比。",
            "needs_details": "请补充要观察的模拟账户和回撤百分比，例如「短线模拟账户回撤达到 5%，先观察」。",
        }[drawdown]
        if announcement_id:
            detail = "请先在确认卡上同意持仓公告观察。\n\n" + detail
        return announcement_id if announcement_new else None, None, announcement_new, detail

    def prepare_order_card(self, claim, action, config=None):
        from dataclasses import replace
        from trade_compass_agent.bots.orders import OrderProposal, PreparedOrder, build_order_card_payload
        from trade_compass_agent.config import load_app_config
        from trade_compass_agent.runtime.market_stack import MarketStack

        app_cfg = config or load_app_config()
        if Path(app_cfg.data_dir).resolve() != self.data_dir.resolve():
            app_cfg = replace(app_cfg, data_dir=self.data_dir, memory_dir=self.memory_dir)
        stack = MarketStack.from_config(app_cfg)
        draft = action.order.model_dump_json()
        proposal = OrderProposal.model_validate_json(draft)
        try:
            card = build_order_card_payload(stack, proposal, bot_id=claim["bot"]["id"],
                                            work_id=(claim.get("work") or {}).get("id"))
        except ValueError as exc:
            raise BotError("invalid_order_card", str(exc), 422) from exc
        return PreparedOrder(claim["run_id"], draft, card.model_dump_json())

    def finish(self, claim, action: Action, *, degraded=False, verification=None, config=None, prepared_order=None,
               skill_proposal=None, paired_drawdown=None, file_lab_report=False, accepted_follow_up=False, flush=True, followup_action=None):
        from trade_compass_agent.bots.close_review import settle as settle_close
        from trade_compass_agent.bots.work_events import end_work_subscriptions, finish_batch, run_batch

        if paired_drawdown is not None and (claim["purpose"] != "coordinate" or claim["work"]
                or action.kind != "create_responsibility"
                or not isinstance(action.responsibility.trigger, HoldingAnnouncementsTrigger)):
            raise BotError("scope_violation", "复合观察需要从对话直接交办", 403)
        if action.kind == "stop_work" and (
            claim["purpose"] != "coordinate" or claim["work"] or (claim.get("event") or {}).get("kind") != "user_message"
        ):
            raise BotError("scope_violation", "只能在用户对话中停止指定工作", 403)
        if claim["purpose"] == "assessment":
            raise BotError("assessment_scope", "观察研判只记录获批范围内的核对结果", 403)
        if claim.get("delegation") and (
            action.kind not in {"finish_work", "ask_user"}
            or action.study is not None or action.work_id is not None
        ):
            raise BotError("delegation_scope", "专员委派只授权完成本次研究。", 403)
        if claim.get("close_review") and (action.kind != "finish_work" or action.study is not None or action.work_id is not None):
            raise BotError("close_review_scope", "收盘复查只记录获批命题的核对结果", 403)
        if claim.get("research_tracking") and (
            action.kind not in tracking.WORK_ACTIONS or action.study is not None
            or action.work_id not in {None, claim["work"]["id"]}
        ):
            raise BotError("tracking_scope", "持续研究仅使用已授权的只读能力", 403)
        if claim.get("research_kind") in {"workflow", "task"} and claim["purpose"] == "work":
            if action.study is not None:
                raise BotError("research_contract", "任务研究需要提交研究正文，不能提交笔记观点成果。")
            WorkflowResearchAction.model_validate({key: getattr(action, key) for key in ("kind", "text", "question", "choices")})

        # Build bound order card outside SQLite write lock since it reads market quotes.
        built_order_card = None
        order_block = None
        order_lock = nullcontext()
        proposes_order = action.kind == "propose_order" and action.order is not None
        if proposes_order:
            with self.connect() as db:
                self.require_internal_authority(db, claim)
            from trade_compass_agent.bots.orders import OrderCardPayload, order_card_block_reason
            from trade_compass_agent.portfolio.trading_policy import portfolio_transaction

            order_block = order_card_block_reason(self.data_dir)
            # Serialize publication with the switch update, after the market read.
            order_lock = portfolio_transaction(self.data_dir / "paper_trades.jsonl")
        if proposes_order and order_block is None:
            prepared = prepared_order or self.prepare_order_card(claim, action, config)
            built_order_card = OrderCardPayload.model_validate_json(prepared.payload_json)
            if (prepared.run_id != claim["run_id"] or prepared.draft_json != action.order.model_dump_json()
                    or built_order_card.bot_id != claim["bot"]["id"]
                    or built_order_card.work_id != (claim.get("work") or {}).get("id")):
                raise BotError("stale_order_proposal", "拟单要求已改变，请重新核对。")

        with order_lock, self.connect(write=True) as db:
            if not self._valid(db, claim):
                raise BotError("stale_run", "工作要求或执行所有权已改变，旧结果不发布")
            if claim.get("discovery_inputs") and action.kind == "finish_work":
                from trade_compass_agent.bots.discovery_work import require_read
                require_read(db, claim)
            if claim.get("delegation"):
                from trade_compass_agent.bots.delegation import finish

                finish(self, db, claim, action, verification, degraded=degraded)
                return
            if claim.get("close_review"):
                settle_close(self, db, claim, action, verification, degraded=degraded, stamp=now())
                return
            if batch := run_batch(db, claim["run_id"]):
                finish_batch(self, db, claim, batch, action, verification=verification, degraded=degraded)
                return
            if action.kind in AUTHORITY_ACTIONS:
                self.require_internal_authority(db, claim)
            if proposes_order:
                order_block = order_card_block_reason(self.data_dir)
                if order_block is None and built_order_card is None:
                    order_block = "拟单期间自主交易设置发生变化。可以继续这项工作重新拟单。"
            bot, event, work = claim["bot"], claim["event"], claim["work"]
            followup_metadata = {}
            if followup_action is not None:
                from trade_compass_agent.bots.discovery_chat import commit
                if action.kind != "reply" or action.work_id or action.study:
                    raise BotError("scope_violation", "跟踪控制需要独立回复。", 403)
                action.text, followup_metadata = commit(self, db, claim, followup_action)
            if self.offer_is_reply_only(db, claim, action):
                action = Action(kind="reply", text=action.text)
            offer = handoff.offered_research(db, event)
            accepted_offer = None
            if action.kind == "accept_follow_up":
                if not accepted_follow_up or not offer or claim["purpose"] != "coordinate":
                    raise BotError("follow_up_scope", "需要明确接受原对话中的跟进建议", 403)
                if not offer["sessions"]:
                    raise BotError("follow_up_scope", "单次研究应在原对话完成", 409)
                accepted_offer = offer
                next_tracking = None
                if offer["sessions"]:
                    reply = event["payload"].get("current_reply", event["payload"]["content"])
                    next_tracking = {"quote": reply[:400], "review_time": offer["review_time"], "sessions": offer["sessions"],
                                     "interval_sessions": offer.get("interval_sessions", 1)}
                action = Action(kind="start_work", title=offer["title"], objective=offer["plan"],
                                related_inputs=offer["related_inputs"], tracking=next_tracking)
            elif offer and action.kind not in {"reply", "offer_follow_up"}:
                if not (claim.get("accepted_inline_offer") and not offer["sessions"] and action.kind == "ask_user"):
                    raise BotError("follow_up_scope", "先明确是否接受这项只读研究", 403)
            if action.kind == "revise_work" and event and event["payload"].get("work_id") != action.work_id:
                if event["payload"].get("work_id"):
                    raise BotError("scope_violation", "这条补充已绑定另一项工作")
                if not handoff.work_named_by_user(db, bot["id"], event, action.work_reference, action.work_id):
                    action = Action(kind="reply", text="你想调整的是哪一项工作？可以直接说它的名称。")
            # New work receives its ID from this store. Only actions on existing work may select it.
            if action.kind != "start_work" and action.work_id:
                from trade_compass_agent.bots.delegation import for_work

                selected = self._owned(db, "bot_work_items", bot["id"], action.work_id)
                if for_work(db, selected["id"]):
                    raise BotError("delegation_scope", "这项委派只能按你同意的范围继续。", 403)
                if work and selected["id"] != work["id"]:
                    raise BotError("scope_violation", "后台执行不能修改其他工作")
                work = selected
            work_id = work["id"] if work else None
            responsibility_id = (work or {}).get("responsibility_id") or ((event or {}).get("payload") or {}).get("responsibility_id") or ""
            created_attention_id = None
            new_attention = False
            suppressed_decision = None

            if action.kind == "watch_intraday":
                from trade_compass_agent.bots.intraday_watch import register

                self.require_internal_authority(db, claim)
                work_id, action.text = register(self, db, claim, action.intraday_watch)
                action.material_change = True
            elif action.kind == "offer_follow_up":
                if claim["purpose"] != "coordinate" or not event or event["kind"] != "user_message":
                    raise BotError("follow_up_scope", "只在当前用户对话中建议后续研究", 403)
                self.require_internal_authority(db, claim)
                offered = action.offered_research
                related = handoff.offer_inputs(db, event, action)
                subject = offered.subject.strip()
                can_research = bot["spec"]["capabilities"]["market_data"] or bot["spec"]["capabilities"]["web_research"]
                stamp = now()
                threshold = (datetime.fromisoformat(stamp) - timedelta(hours=24)).isoformat()
                dedupe = f"follow-up:{digest(subject.casefold())[:32]}"
                recent = db.execute(
                    "SELECT 1 FROM bot_attentions WHERE bot_id=? AND dedupe_key=? AND created_at>=? LIMIT 1",
                    (bot["id"], dedupe, threshold),
                ).fetchone()
                pending_offer = db.execute(
                    "SELECT 1 FROM bot_attentions WHERE bot_id=? AND kind='question' AND state='open' "
                    "AND expires_at>? AND json_type(payload,'$.research_offer')='object' LIMIT 1", (bot["id"], stamp),
                ).fetchone()
                active_work = db.execute(
                    "SELECT 1 FROM bot_work_items WHERE bot_id=? AND state NOT IN ('cancelled','completed','failed') "
                    "AND instr(title,?)>0 LIMIT 1", (bot["id"], subject),
                ).fetchone()
                revised = offer and any(offer.get(key) != value for key, value in {
                    "subject": subject, "plan": action.objective, "review_time": offered.review_time, "sessions": offered.sessions,
                    "interval_sessions": offered.interval_sessions,
                }.items())
                if can_research and not active_work and not pending_offer and (not recent or revised):
                    cadence = tracking.cadence_text(offered.interval_sessions, offered.review_time)
                    duration = (f"我会先查一次，随后{cadence}复查，共 {offered.sessions} 次。"
                                if offered.sessions else "我会先集中核对一次。")
                    question = f"要不要我跟进「{subject}」？{action.objective.strip().rstrip('。')}。{duration}"
                    created_attention_id, _, new_attention = self._insert_attention(
                        db, bot, work_id=None, run_id=claim["run_id"], kind="question",
                        dedupe_key=dedupe, title=f"跟进{subject}", question=question, choices=[],
                        expires_at=(datetime.fromisoformat(stamp) + timedelta(hours=24)).isoformat(),
                        payload_dict={"research_offer": {
                            **offered.model_dump(), "title": action.title, "plan": action.objective,
                            "related_inputs": [item["event_id"] for item in related],
                        }},
                    )
                    if new_attention:
                        action.text = "\n\n".join(part for part in (action.text.strip(), question) if part)
                if not new_attention and not action.text.strip():
                    action.material_change = False
            elif action.kind == "start_work":
                if claim["purpose"] != "coordinate" or bot["lifecycle"] != "active":
                    raise BotError("work_paused", "请恢复 Bot 后再开始工作")
                if event["payload"].get("work_id"):
                    raise BotError("work_already_linked", "这条补充已关联工作，请继续原工作")
                if event["kind"] == "user_message":
                    objective = event["payload"]["content"]
                else:
                    responsibility = self._owned(db, "bot_responsibilities", bot["id"], event["payload"].get("responsibility_id"))
                    objective = json.loads(responsibility["spec"])["objective"]
                related = handoff.user_inputs(db, event, action.related_inputs)
                if action.tracking:
                    self.require_internal_authority(db, claim)
                    if (event["kind"] != "user_message" or not action.tracking.quote.strip()
                            or not any(action.tracking.quote in text for text in [objective, *(item["content"] for item in related)])):
                        raise BotError("tracking_scope", "持续研究需要用户从对话直接交办", 403)
                    if not (bot["spec"]["capabilities"]["market_data"] or bot["spec"]["capabilities"]["web_research"]):
                        raise BotError("tracking_read_disabled", "持续研究需要已授权的行情或公开资料", 422)
                if accepted_offer:
                    self.require_internal_authority(db, claim)
                    capabilities = bot["spec"]["capabilities"]
                    if not (capabilities["market_data"] or capabilities["web_research"]):
                        raise BotError("tracking_read_disabled", "跟进研究需要已授权的行情或公开资料", 422)
                work_id = self._new_work(
                    db,
                    bot["id"],
                    action.title,
                    objective,
                    event_id=event["id"] if event else None,
                    responsibility_id=event["payload"].get("responsibility_id") if event else None,
                )
                self._event(db, bot["id"], "work_plan", f"plan:{claim['run_id']}", {
                    "work_id": work_id, "plan": action.objective, "hop_count": 1,
                    "root_event_id": event["id"], "parent_event_id": event["id"],
                    **({"tracking": action.tracking.model_dump()} if action.tracking else {}),
                    **({"read_only": True, "offer_id": accepted_offer["id"]} if accepted_offer else {}),
                    **({"handoff": True} if related else {}),
                }, state="consumed")
                for item in related:
                    self._event(db, bot["id"], "work_instruction", f"work-input:{work_id}:{item['event_id']}",
                                {"work_id": work_id, "event_id": item["event_id"]}, state="consumed")
                if action.tracking:
                    planned = action.tracking
                    tracking.register(db, bot["id"], work_id, planned.review_time, now(), interval=planned.interval_sessions)
                    cadence = tracking.cadence_text(planned.interval_sessions, planned.review_time)
                    total = f"，最多 {planned.sessions} 次" if planned.sessions else ""
                    action.text = (f"已安排「{action.title}」，首轮研究已排队。\n\n{action.objective}\n\n"
                                   f"之后{cadence}复查{total}，有实质变化时在这里更新。")
                    if not bot["spec"]["autonomy_enabled"]:
                        action.text += "\n\n当前主动跟进已暂停，恢复后继续定期复查。"
                elif accepted_offer:
                    action.text = f"已安排「{action.title}」，研究已排队。\n\n{action.objective}"
            elif action.kind == "propose_skill":
                from trade_compass_agent.bots.private_skills import authorized

                if not authorized(claim) or skill_proposal is None:
                    raise BotError("skill_scope", "私有 Skill 草稿需要用户直接从对话交办", 403)
                draft = skill_proposal["skill"]
                created_attention_id, suppressed_decision, new_attention = self._insert_attention(
                    db, bot, work_id=None, run_id=claim["run_id"], kind="skill",
                    dedupe_key=f"skill:{draft['name']}", title=f"确认私有 Skill · {draft['title']}",
                    question="同意后，这位 Bot 可以在后续任务中复用这个方法。", choices=[],
                    payload_dict=skill_proposal,
                )
            elif action.kind == "create_responsibility":
                if not event or event["kind"] != "user_message":
                    raise BotError("scope_violation", "职责或规则变更须由用户本人交办")
                created_attention_id, suppressed_decision, new_attention, feedback = self._responsibility_attention(
                    db, bot, claim["run_id"], action.responsibility,
                )
                action.text = feedback or action.text
                if paired_drawdown is not None:
                    created_attention_id, suppressed_decision, new_attention, action.text = self._paired_drawdown_attention(
                        db, bot, claim["run_id"], paired_drawdown,
                        created_attention_id, suppressed_decision, new_attention,
                    )
            elif action.kind == "propose_rules":
                if not event or event["kind"] != "user_message":
                    raise BotError("scope_violation", "职责或规则变更须由用户本人交办")
                from trade_compass_agent.config import load_app_config
                from trade_compass_agent.memory.rules_store import RulesStore

                kind = "rules"
                app_config = config or load_app_config()
                rules = RulesStore(self.memory_dir, char_limit=app_config.rules.char_limit)
                before = (action.previous_rule or "").strip()
                after = action.proposed_rules.strip()
                with rules.transaction():
                    from trade_compass_agent.memory.rules_store import PROMPT_RULE_SEPARATOR

                    entries = rules.list_entries()
                    matches = [entry for entry in entries if entry.text == before]
                    if before and len(matches) != 1:
                        raise BotError("rules_changed", "无法唯一定位原规则，请重新核对")
                    target = matches[0] if before else None
                    if any(entry.text == after for entry in entries):
                        raise BotError("invalid_rules", "已有相同规则", 422)
                    size = rules.chars_used() - len(before) + len(after)
                    if not target and entries:
                        size += len(PROMPT_RULE_SEPARATOR)
                    if size > rules.char_limit:
                        raise BotError("invalid_rules", "拟议规则超过当前规则容量", 422)
                    title = "确认修改一条规则" if target else "确认新增一条规则"
                    detail = "修改后仍保持停用。" if target and not target.enabled else "请核对规则内容。"
                    proposal = {"version": rules.version(), "entry_id": target.id if target else None,
                                "before": before, "after": after}
                created_attention_id, suppressed_decision, new_attention = self._insert_attention(
                    db, bot, work_id=None, run_id=claim["run_id"], kind=kind,
                    dedupe_key=f"{kind}:{digest(proposal)[:24]}", title=title, question=detail, choices=[],
                    payload_dict=proposal,
                )
            elif action.kind == "remember":
                self.validate_memory_source(db, claim, action)
                db.execute("INSERT INTO bot_memories VALUES(?,?,?,?,?,?,?,?,?)", (uuid4().hex, bot["id"], 1, action.memory_quote, 0, "active", action.memory_source_id, now(), now()))
            elif action.kind == "stop_work":
                linked_work = event["payload"].get("work_id")
                if linked_work and linked_work != work_id:
                    raise BotError("scope_violation", "这条消息已绑定另一项工作", 409)
                if work["state"] in {"cancelled", "completed"}:
                    raise BotError("work_closed", "这项工作已结束", 409)
                if action.work_reference.revision != work["revision"]:
                    raise BotError("stale_work_revision", f"工作版本已变更，当前版本为 {work['revision']}", 409)
                self._stop_work(db, work_id)
                action.text = f"已停止「{work['title']}」。"
                action.material_change = True
            elif action.kind == "revise_work":
                if not work or not event or event["kind"] != "user_message":
                    raise BotError("scope_violation", "修订需要用户输入和明确工作")
                if work["state"] in {"cancelled", "completed"}:
                    raise BotError("work_closed", "这项工作已结束")
                if action.work_reference and action.work_reference.revision != work["revision"]:
                    raise BotError("stale_work_revision", "工作版本已更新，请重新核对")
                if event["payload"].get("work_id") != work["id"]:
                    self._revise_work(db, work, event["payload"]["content"])
                self._event(db, bot["id"], "work_instruction", f"instruction:{event['id']}", {"work_id": work["id"], "event_id": event["id"]}, state="consumed")
            elif action.kind == "ask_user":
                dedupe = action.dedupe_key.strip() or f"ask:{work_id or 'chat'}:{digest(action.question)[:16]}"
                exp_iso = action.expires_at.astimezone(timezone.utc).isoformat() if action.expires_at and action.expires_at.tzinfo else None
                created_attention_id, suppressed_decision, new_attention = self._insert_attention(
                    db,
                    bot,
                    work_id=work_id,
                    run_id=claim["run_id"],
                    kind="question",
                    dedupe_key=dedupe,
                    title=action.title.strip() or "补充信息",
                    question=action.question,
                    choices=action.choices,
                    uncertainty=action.uncertainty,
                    expires_at=exp_iso,
                    responsibility_id=responsibility_id,
                )
                if work_id:
                    if suppressed_decision:
                        note = f"已按你的决定跳过此提议：{suppressed_decision['user_quote']}"
                        db.execute("UPDATE bot_work_items SET state='paused',outcome=?,updated_at=? WHERE id=?", (note, now(), work_id))
                    else:
                        db.execute("UPDATE bot_work_items SET state='waiting_input',outcome=?,updated_at=? WHERE id=?", (action.question, now(), work_id))
            elif order_block:
                action.text = "本次拟单已暂停。" + order_block
                if work_id:
                    db.execute("UPDATE bot_work_items SET state='paused',outcome=?,updated_at=? WHERE id=?", (action.text, now(), work_id))
            elif built_order_card is not None:
                from trade_compass_agent.bots.orders import order_caption

                dedupe = f"order:{built_order_card.account}:{built_order_card.symbol}:{built_order_card.side}"
                order = order_caption(built_order_card.symbol, built_order_card.side, built_order_card.quantity)
                title = f"{order} · 订单卡片"
                created_attention_id, suppressed_decision, new_attention = self._insert_attention(
                    db,
                    bot,
                    work_id=work_id,
                    run_id=claim["run_id"],
                    kind="order_card",
                    dedupe_key=dedupe,
                    title=title,
                    question=built_order_card.rationale,
                    choices=[],
                    uncertainty="；".join(built_order_card.risks),
                    evidence_refs=built_order_card.evidence_refs,
                    payload_dict=built_order_card.model_dump(mode="json"),
                    expires_at=built_order_card.expires_at,
                    symbol=built_order_card.symbol,
                    responsibility_id=responsibility_id,
                )
                if suppressed_decision:
                    action.text = f"已命中不做清单（{suppressed_decision['user_quote']}），未生成订单卡片。"
                elif new_attention:
                    action.text = f"已拟定{order}的模拟订单，请在有效期内确认是否同意。"
                else:
                    action.text = "同一账户、证券和方向已有待处理的模拟订单，请核对原卡。"
                if work_id:
                    db.execute("UPDATE bot_work_items SET state='completed',outcome=?,updated_at=? WHERE id=?", (action.text, now(), work_id))
                    end_work_subscriptions(db, work_id)
            elif action.kind == "schedule_wakeup":
                stamp = now()
                self.validate_wakeup(claim, action, stamp)
                cascades.schedule(self, db, work, claim["run_id"], action.wake_at, stamp)
                local_time = action.wake_at.astimezone(cascades.SHANGHAI).strftime("%Y-%m-%d %H:%M")
                action.text = f"已安排在 {local_time}（上海时间）继续跟进。"
                db.execute("UPDATE bot_work_items SET state='waiting_source',outcome=?,updated_at=? WHERE id=?",
                           (action.text, stamp, work_id))
            elif action.kind in {"finish_work", "continue_work", "wait", "publish_finding"}:
                if not work_id:
                    raise BotError("work_required", "操作需要关联工作")
                state = {"finish_work": "completed", "continue_work": "queued", "wait": "waiting_source", "publish_finding": "queued"}[action.kind]
                count = work["continuation_count"] + 1
                review_complete = bool(
                    verification
                    and verification.get("report") in {"complete", "partial"}
                    and verification.get("execution") == "completed"
                    and not any(f.get("category") != "data" for f in verification.get("findings", []))
                )
                if degraded and state == "completed" and not review_complete:
                    state = "failed"
                if state == "completed" and claim.get("research_tracking") and tracking.has_next_review(db, work_id):
                    state = "waiting_source"
                    if action.next_review_focus and tracking.record_focus(self, db, claim, action.next_review_focus, verification):
                        action.text += f"\n\n下轮重点：{action.next_review_focus.checks}"
                        action.material_change = True
                db.execute("UPDATE bot_work_items SET state=?,outcome=?,continuation_count=?,updated_at=? WHERE id=?", (state, action.text, count, now(), work_id))
                if state == "completed":
                    end_work_subscriptions(db, work_id)
            elif work and claim["purpose"] == "work":
                raise BotError("missing_outcome", "后台执行必须明确完成、等待或下一步")

            artifact_id = None
            if action.study:
                if not work_id:
                    raise BotError("work_required", "研究成果需要关联工作")
                self.validate_study_references(db, bot["id"], action.study)
                artifact_id = uuid4().hex
                revision = db.execute("SELECT COUNT(*)+1 FROM bot_artifacts WHERE work_id=?", (work_id,)).fetchone()[0]
                relative = f"bots/{bot['id']}/artifacts/{artifact_id}.json"
                content = encode(
                    {
                        "study": action.study.model_dump(mode="json"),
                        "report": action.text,
                        "verification": verification or {},
                        **({"presentation": "reviewed_report"} if (verification or {}).get("study_presentation") == "reviewed_report" else {}),
                    }
                )
                atomic_write(self.data_dir / relative, content)
                title = action.study.title
                if (verification or {}).get("study_presentation") == "reviewed_report" and any(
                    finding.get("category") != "data" for finding in (verification or {}).get("findings", [])
                ):
                    title = "研究记录（待核验）"
                db.execute(
                    "INSERT INTO bot_artifacts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        artifact_id,
                        bot["id"],
                        work_id,
                        claim["run_id"],
                        revision,
                        title,
                        "study",
                        relative,
                        hashlib.sha256(content.encode()).hexdigest(),
                        "partial" if degraded else "validated",
                        encode(sorted({c.source_id for c in action.study.claims})),
                        now(),
                    ),
                )
            workflow_report = claim.get("research_kind") in {"workflow", "task"}
            lab_report = (file_lab_report and not degraded and verification
                          and verification.get("status") == "complete")
            if (workflow_report or lab_report) and action.kind == "finish_work":
                artifact_id = uuid4().hex
                relative = f"bots/{bot['id']}/artifacts/{artifact_id}.json"
                content = encode(action.text)
                atomic_write(self.data_dir / relative, content)
                revision = db.execute("SELECT COUNT(*)+1 FROM bot_artifacts WHERE work_id=?", (work_id,)).fetchone()[0]
                refs = self.work_input(bot["id"], work_id)["source_ids"]
                db.execute(
                    "INSERT INTO bot_artifacts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        artifact_id,
                        bot["id"],
                        work_id,
                        claim["run_id"],
                        revision,
                        work["title"],
                        "workflow_report" if workflow_report else "lab_report",
                        relative,
                        hashlib.sha256(content.encode()).hexdigest(),
                        "partial" if degraded else "validated",
                        encode(refs),
                        now(),
                    ),
                )
                db.execute("INSERT INTO bot_workflow_reports VALUES(?,?,?,?)", (claim["run_id"], work_id, artifact_id, encode(verification or {})))
            run_status = "degraded" if degraded else "completed"
            db.execute(
                "UPDATE job_runs SET status=?,finished_at=?,message=?,artifact=? WHERE id=?",
                ("skipped" if order_block else run_status, now(), action.text, artifact_id, claim["run_id"]),
            )
            db.execute("UPDATE bot_runs SET checkpoint=?,publication_state='queued' WHERE run_id=?", (action.model_dump_json(), claim["run_id"]))
            if event:
                db.execute("UPDATE bot_events SET state='consumed' WHERE id=?", (event["id"],))
            self._event(db, bot["id"], "work_updated", f"result:{claim['run_id']}", {
                "work_id": work_id, "artifact_id": artifact_id, "attention_id": created_attention_id,
                **({"verification_status": verification["status"]} if verification and verification.get("status") else {}),
            }, state="consumed")

            if suppressed_decision is not None or (created_attention_id is not None and not new_attention):
                return

            automatic = bool(event and event["kind"] == "trigger") or bool(work and work["responsibility_id"])
            if claim.get("research_tracking") and work:
                automatic = db.execute(
                    "SELECT 1 FROM bot_events WHERE bot_id=? AND kind='research_review_due' "
                    "AND json_extract(payload,'$.work_id')=? LIMIT 1", (bot["id"], work["id"]),
                ).fetchone() is not None
            every_result = False
            if responsibility_id:
                responsibility = self._owned(db, "bot_responsibilities", bot["id"], responsibility_id)
                every_result = json.loads(responsibility["spec"]).get("notify_when") == "every_result"
            must_ask = new_attention
            if action.kind == "offer_follow_up" and not action.text.strip():
                return
            if action.material_change or every_result or not automatic or must_ask:
                message = action.text.strip() if action.kind == "ask_user" else action.text
                if action.kind == "ask_user" and action.question.strip() not in message:
                    message = "\n\n".join(part for part in (message, action.question.strip()) if part)
                notify = action.kind != "offer_follow_up" and (automatic or must_ask or action.kind == "finish_work")
                if notify and work and work.get("origin_event_id"):
                    # The owner asked for an in-chat review. Attaching material to an existing
                    # assignment, however, must preserve its original delivery policy.
                    notify = not db.execute(
                        "SELECT 1 FROM bot_events WHERE id=? AND bot_id=? AND kind='user_message' "
                        "AND json_extract(payload,'$.discovery_origin') IS NOT NULL",
                        (work["origin_event_id"], bot["id"])).fetchone()
                self._publish(
                    db,
                    bot,
                    f"result:{claim['run_id']}",
                    "assistant",
                    message,
                    work_id=work_id,
                    artifact_id=artifact_id,
                    attention_id=created_attention_id,
                    run_id=claim["run_id"],
                    **({"taint": "external"} if self._evidence_tainted(db, claim["run_id"]) else {}),
                    **followup_metadata,
                    notify=notify,
                )
        if flush:
            self.flush_outbox()
        if action.kind == "stop_work":
            return {"state": "cancelled", "work_id": work_id, "message": action.text}
