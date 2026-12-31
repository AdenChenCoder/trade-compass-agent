"""Persistent research requests and controls, shared by HTTP and CLI.

User intent and immutable revision history remain separate from execution.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator,
)

from trade_compass_agent.concurrency import get_path_lock
from trade_compass_agent.ops.trading_calendar import calendar_root

TaskStatus = Literal["active", "paused", "ended", "cancelled"]
TaskAction = Literal["pause", "resume", "end", "cancel", "activate", "check_now"]
Actor = Literal["api", "cli", "service", "chat"]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
RequestKey = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
Revision = Annotated[int, Field(strict=True, ge=1)]
Symbol = Annotated[str, StringConstraints(pattern=r"^(SH|SZ|BJ)[0-9]{6}$")]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ResearchHypothesis(_Model):
    id: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
    statement: Text
    evidence_requirements: list[Text] = Field(min_length=1, max_length=20)


class ResearchSchedule(_Model):
    frequency: Literal["trading_day"] = "trading_day"
    time: Annotated[str, StringConstraints(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")]
    timezone: Annotated[str, StringConstraints(min_length=1, max_length=100)]

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("Use a valid IANA timezone, such as Asia/Shanghai") from exc
        return value


class ResearchBudget(_Model):
    max_checks: Annotated[int, Field(strict=True, ge=1, le=1000)]
    max_check_seconds: Annotated[int, Field(strict=True, ge=1, le=3600)]
    max_retries: Annotated[int, Field(strict=True, ge=0, le=1)] = 1


class ResearchNotifications(_Model):
    material_changes: bool = True
    data_gaps: bool = True
    weekly_summary: bool = True


class ResearchTaskSpec(_Model):
    symbols: list[Symbol] = Field(min_length=1, max_length=20)
    hypotheses: list[ResearchHypothesis] = Field(min_length=1, max_length=20)
    schedule: ResearchSchedule
    ends_at: AwareDatetime
    budget: ResearchBudget
    notifications: ResearchNotifications = Field(default_factory=ResearchNotifications)
    capability_profile: Literal["research_readonly"] = "research_readonly"

    @field_validator("ends_at", mode="before")
    @classmethod
    def explicit_datetime(cls, value):
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
        if not isinstance(parsed, datetime) or parsed.utcoffset() is None:
            raise ValueError("Use an ISO datetime with an explicit UTC offset")
        return value

    @field_validator("ends_at")
    @classmethod
    def utc_deadline(cls, value: datetime) -> datetime:
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def unique_scope(self):
        if len(set(self.symbols)) != len(self.symbols):
            raise ValueError("Each symbol must appear only once")
        ids = [item.id for item in self.hypotheses]
        if len(set(ids)) != len(ids):
            raise ValueError("Hypothesis IDs must be unique within a task")
        return self


class CreateResearchTask(_Model):
    request_key: RequestKey
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    original_request: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12000)]
    spec: ResearchTaskSpec


class UpdateResearchTask(_Model):
    request_key: RequestKey
    expected_revision: Revision
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)] | None = None
    spec: ResearchTaskSpec | None = None

    @model_validator(mode="after")
    def explicit_patch(self):
        fields = self.model_fields_set - {"request_key", "expected_revision"}
        if not fields or any(getattr(self, name) is None for name in fields):
            raise ValueError("Supply a non-null title or a complete spec")
        return self


class ControlResearchTask(_Model):
    request_key: RequestKey
    expected_revision: Revision
    action: TaskAction


class ResearchTaskError(ValueError):
    def __init__(self, code: str, message: str, *, current_revision: int | None = None):
        super().__init__(message)
        self.detail = {"code": code, "message": message}
        if current_revision is not None:
            self.detail["current_revision"] = current_revision


_SCHEMA = """
CREATE TABLE IF NOT EXISTS research_tasks (
    id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    status TEXT NOT NULL CHECK (status IN ('active', 'paused', 'ended', 'cancelled')),
    record_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS research_task_events (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES research_tasks(id),
    revision INTEGER NOT NULL,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    request_key TEXT NOT NULL UNIQUE,
    request_hash TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    UNIQUE(task_id, revision)
);
CREATE INDEX IF NOT EXISTS idx_research_tasks_status ON research_tasks(status);
"""


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


class ResearchTaskService:
    """Own all task writes, revision checks and request receipts in one transaction."""

    def __init__(self, db_path: Path, *, clock: Callable[[], datetime] | None = None, config=None):
        self.db_path = db_path
        self.config = config
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # Serialize cold initialization in-process; SQLite serializes cross-process DDL.
        with get_path_lock(db_path), self._conn() as conn:
            from trade_compass_agent.ops.run_store import SqliteRunStore
            from trade_compass_agent.ops.research_checks import SCHEMA, ResearchChecks
            SqliteRunStore(db_path)
            conn.executescript(_SCHEMA)
            conn.executescript(SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            if "baseline_run_id" not in {row[1] for row in conn.execute("PRAGMA table_info(research_checks)")}:
                conn.execute("ALTER TABLE research_checks ADD COLUMN baseline_run_id TEXT")
        self.checks = ResearchChecks(self)

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            with conn, calendar_root(self.config.data_dir if self.config else self.db_path.parent):
                yield conn
        finally:
            conn.close()

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Research task clock must include a timezone")
        return now.astimezone(timezone.utc)

    @staticmethod
    def _record(conn, task_id: str) -> dict:
        row = conn.execute("SELECT record_json FROM research_tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise ResearchTaskError("not_found", "Research task not found")
        return json.loads(row["record_json"])

    def _view(self, record: dict, conn=None) -> dict:
        if conn is None:
            with self._conn() as connection:
                return self._view(record, connection)
        return {
            **record,
            "deadline_passed": datetime.fromisoformat(record["spec"]["ends_at"]) <= self._now(),
            "execution": self.checks.view(conn, record),
        }

    def get(self, task_id: str) -> dict:
        with self._conn() as conn:
            return self._view(self._record(conn, task_id), conn)

    @staticmethod
    def _page_args(limit: int, after: int) -> None:
        if (type(limit) is not int or not 1 <= limit <= 100
                or type(after) is not int or not 0 <= after < 2**63):
            raise ResearchTaskError("invalid_page", "Use limit 1..100 and a valid non-negative cursor")

    def list(self, *, status: TaskStatus | None = None, limit: int = 50, after: int = 0) -> dict:
        self._page_args(limit, after)
        if status is not None and status not in {"active", "paused", "ended", "cancelled"}:
            raise ResearchTaskError("invalid_status", "Unknown research task status")
        scope, params = ("status=?", (status,)) if status else ("1=1", ())
        with self._conn() as conn:
            conn.execute("BEGIN")
            total = conn.execute(f"SELECT COUNT(*) FROM research_tasks WHERE {scope}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT rowid AS cursor, record_json FROM research_tasks WHERE {scope} "
                "AND rowid>? ORDER BY rowid LIMIT ?", (*params, after, limit + 1),
            ).fetchall()
        items = [self._view(json.loads(row["record_json"])) for row in rows[:limit]]
        return {"tasks": items, "total": total,
                "next_cursor": rows[limit - 1]["cursor"] if len(rows) > limit else None}

    def history(self, task_id: str, *, limit: int = 50, after: int = 0) -> dict:
        self._page_args(limit, after)
        with self._conn() as conn:
            conn.execute("BEGIN")
            record = self._record(conn, task_id)
            rows = conn.execute(
                "SELECT * FROM research_task_events WHERE task_id=? AND revision>? "
                "ORDER BY revision LIMIT ?", (task_id, after, limit + 1),
            ).fetchall()
        events = [{key: row[key] for key in ("id", "task_id", "revision", "kind", "actor", "created_at")}
                  | {"snapshot": json.loads(row["snapshot_json"])} for row in rows[:limit]]
        return {"events": events, "total": record["revision"],
                "next_cursor": rows[limit - 1]["revision"] if len(rows) > limit else None}

    def create(self, request: CreateResearchTask, *, actor: Actor = "service") -> dict:
        return self._mutate("create", None, CreateResearchTask.model_validate(request), actor)

    def update(self, task_id: str, request: UpdateResearchTask, *, actor: Actor = "service") -> dict:
        return self._mutate("update", task_id, UpdateResearchTask.model_validate(request), actor)

    def control(self, task_id: str, request: ControlResearchTask, *, actor: Actor = "service") -> dict:
        return self._mutate("control", task_id, ControlResearchTask.model_validate(request), actor)

    def list_checks(self, task_id: str, *, limit=20, after=0):
        return self.checks.list(task_id, limit=limit, after=after)

    def get_check(self, task_id: str, run_id: str):
        return self.checks.get(task_id, run_id)

    def _mutate(self, operation: str, task_id: str | None, request, actor: Actor) -> dict:
        if actor not in {"api", "cli", "service", "chat"}:
            raise ValueError("Unknown research task actor")
        payload = request.model_dump(mode="json", exclude_none=True)
        fingerprint = hashlib.sha256(_json([operation, task_id, payload]).encode()).hexdigest()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            receipt = conn.execute(
                "SELECT task_id, revision, request_hash FROM research_task_events WHERE request_key=?",
                (request.request_key,),
            ).fetchone()
            if receipt is not None:
                if receipt["request_hash"] != fingerprint:
                    raise ResearchTaskError("request_conflict", "Request key already used for a different request")
                record = self._record(conn, receipt["task_id"])
                response = {"task": self._view(record, conn), "applied_revision": receipt["revision"], "replayed": True}
                if operation == "control" and request.action == "check_now":
                    row = conn.execute("SELECT run_id FROM research_checks WHERE task_id=? AND trigger_key=?", (task_id, f"manual:{request.request_key}")).fetchone()
                    response["check_run_id"] = row[0] if row else None
                return response

            now = self._now()
            stamp = now.isoformat()
            if operation == "create":
                self._future_deadline(request.spec, now)
                record = {
                    "id": str(uuid4()), "revision": 1, "status": "active",
                    "title": request.title, "original_request": request.original_request,
                    "spec": request.spec.model_dump(mode="json"), "created_via": actor,
                    "created_at": stamp, "updated_at": stamp, "ended_at": None,
                    "execution_authorized": True,
                }
                kind = "created"
                conn.execute(
                    "INSERT INTO research_tasks (id, revision, status, record_json) VALUES (?, 1, 'active', ?)",
                    (record["id"], _json(record)),
                )
            else:
                record = self._record(conn, task_id)
                if request.expected_revision != record["revision"]:
                    raise ResearchTaskError("revision_conflict", "Task changed; reload before applying this request",
                                            current_revision=record["revision"])
                if record["status"] == "cancelled":
                    raise ResearchTaskError("invalid_transition", "Cancelled tasks cannot be changed")
                if operation == "update":
                    if request.spec is not None:
                        self._future_deadline(request.spec, now)
                        record["spec"] = request.spec.model_dump(mode="json")
                    if request.title is not None:
                        record["title"] = request.title
                    kind = "updated"
                else:
                    if request.action == "check_now":
                        if not self.checks.configured or not self.checks.worker_running(conn):
                            raise ResearchTaskError("execution_unavailable", "请先配置模型并启动定时任务服务。")
                        kind = "check_requested"
                    else:
                        kind = self._control_record(record, request.action, now)
                if kind != "check_requested":
                    from trade_compass_agent.ops.research_checks import invalidate
                    invalidate(conn, task_id, stamp, "user_stopped" if record["status"] != "active" else "requirements_changed")
                record["revision"] += 1
                record["updated_at"] = stamp
                conn.execute(
                    "UPDATE research_tasks SET revision=?, status=?, record_json=? WHERE id=?",
                    (record["revision"], record["status"], _json(record), task_id),
                )
                if kind == "check_requested":
                    check_run_id = self.checks.enqueue(conn, record, trigger="manual", key=f"manual:{request.request_key}", scheduled_for=now)
            conn.execute(
                "INSERT INTO research_task_events "
                "(id, task_id, revision, kind, actor, created_at, request_key, request_hash, snapshot_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (str(uuid4()), record["id"], record["revision"], kind, actor, stamp,
                 request.request_key, fingerprint, _json(record)),
            )
            response = {"task": self._view(record, conn), "applied_revision": record["revision"], "replayed": False}
            if kind == "check_requested":
                response["check_run_id"] = check_run_id
            return response

    @staticmethod
    def _future_deadline(spec: ResearchTaskSpec, now: datetime) -> None:
        if spec.ends_at <= now:
            raise ResearchTaskError("invalid_deadline", "The research end time must be in the future")

    @staticmethod
    def _control_record(record: dict, action: TaskAction, now: datetime) -> str:
        if action == "activate":
            if record["status"] != "active" or record.get("execution_authorized", False):
                raise ResearchTaskError("invalid_transition", "Only a saved, inactive research request needs activation")
            if datetime.fromisoformat(record["spec"]["ends_at"]) <= now:
                raise ResearchTaskError("invalid_deadline", "Update the end time before activating this task")
            record["execution_authorized"] = True
            return "activated"
        allowed = {
            "pause": ({"active"}, "paused", "paused"),
            "resume": ({"paused", "ended"}, "active", "resumed"),
            "end": ({"active", "paused"}, "ended", "ended"),
            "cancel": ({"active", "paused", "ended"}, "cancelled", "cancelled"),
        }
        states, target, kind = allowed[action]
        if record["status"] not in states:
            raise ResearchTaskError("invalid_transition", f"Cannot {action} a {record['status']} task")
        if action == "resume" and datetime.fromisoformat(record["spec"]["ends_at"]) <= now:
            raise ResearchTaskError("invalid_deadline", "Update the end time before resuming this task")
        record["status"] = target
        if action in {"end", "cancel"}:
            record["ended_at"] = now.isoformat()
        elif action == "resume":
            record["ended_at"] = None
            record["execution_authorized"] = True
        return kind
