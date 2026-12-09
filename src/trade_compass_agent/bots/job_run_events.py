"""Archive routine task receipts from the shared scheduler ledger."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import logging
import sqlite3

from trade_compass_agent.bots.store import encode, record_event
from trade_compass_agent.config import AppConfig
from trade_compass_agent.ops.job_definition import builtin_job_definitions

KIND = "job_run_recorded"
_BATCH_SIZE = 100
logger = logging.getLogger(__name__)


def _pending(db, names):
    return db.execute(
        "SELECT j.id,j.job_id,j.status,j.trigger,COALESCE(j.finished_at,j.started_at) AS recorded_at, "
        "j.finished_at IS NULL AS finish_missing FROM job_runs j "
        "WHERE j.status IN ('completed','degraded','failed','timed_out','skipped') "
        "AND substr(COALESCE(j.finished_at,j.started_at),11,1) IN ('T',' ') "
        "AND julianday(COALESCE(j.finished_at,j.started_at)) IS NOT NULL "
        "AND (j.job_id IN (SELECT value FROM json_each(?)) "
        "OR (j.job_id LIKE 'custom:%' AND length(j.job_id)>length('custom:'))) "
        "AND NOT EXISTS (SELECT 1 FROM bots b JOIN bot_events e ON e.bot_id=b.id "
        "WHERE b.owner_id='local' AND e.dedupe_key='job-run:' || j.id) "
        "ORDER BY j.created_at,j.id LIMIT ?",
        (encode(list(names)), _BATCH_SIZE),
    ).fetchall()


def _publication_bots(db, job_id, run_id):
    # These records are committed with the run or replace an existing outbox entry.
    # Keep their recipient even if the primary seat subsequently changes.
    if job_id == "weekly":
        return {row[0] for row in db.execute(
            "SELECT bot_id FROM bot_events WHERE kind='weekly_publication' AND json_extract(payload,'$.run_id')=?", (run_id,),
        )}
    if job_id == "premarket":
        return {row[0] for row in db.execute(
            "SELECT bot_id FROM bot_outbox WHERE json_extract(payload,'$.premarket_run_id')=? "
            "UNION SELECT bot_id FROM bot_events WHERE (kind IN ('message_published','premarket_delivery') "
            "AND json_extract(payload,'$.run_id')=?) OR (kind='observation_gap' AND "
            "json_extract(payload,'$.job_run_id')=?)",
            (run_id, run_id, run_id),
        )}
    return set()


def _archive(db, pending, names):
    primary_row = db.execute("SELECT primary_bot_id FROM bot_owner_settings WHERE owner_id='local'").fetchone()
    owned = {row["id"]: row["lifecycle"] for row in db.execute("SELECT id,lifecycle FROM bots WHERE owner_id='local'")}
    primary = primary_row[0] if primary_row and owned.get(primary_row[0]) not in {None, "archived"} else None
    custom_names = dict(db.execute("SELECT id,name FROM prompt_jobs")) if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='prompt_jobs'",
    ).fetchone() else {}
    for row in pending:
        job_id, run_id = row["job_id"], row["id"]
        recipients = _publication_bots(db, job_id, run_id)
        if recipients:
            if len(recipients) != 1 or not recipients <= owned.keys():
                continue
            bot_id = next(iter(recipients))
        else:
            bot_id = primary
        if not bot_id:
            continue
        try:
            observed = datetime.fromisoformat(row["recorded_at"])
            aware = observed.utcoffset() is not None
            created_at = observed.astimezone(timezone.utc).isoformat() if aware else None
        except (ValueError, OverflowError):
            continue
        builtin = job_id in names
        record_event(db, bot_id, KIND, f"job-run:{run_id}", {
            "source": "job_runs", "taint": "internal", "hop_count": 0,
            "job_run": {
                "id": run_id, "job_id": job_id, "name": names[job_id] if builtin else (
                    custom_names.get(job_id.removeprefix("custom:")) or "自定义定时任务"
                ), "builtin": builtin, "status": row["status"], "trigger": row["trigger"],
                "recorded_at": row["recorded_at"], "local_date": None if aware else observed.date().isoformat(),
                "finish_missing": bool(row["finish_missing"]),
            },
        }, state="consumed", created_at=created_at)


def synchronize(config: AppConfig) -> None:
    # The scheduler ledger belongs to the local workbench. Do not initialize a
    # Bot or its schema as a side effect of observing a scheduled task.
    names = {job.id: job.name for job in builtin_job_definitions(config.scheduler)}
    database = config.data_dir / "scheduler.db"
    try:
        with closing(sqlite3.connect(f"{database.absolute().as_uri()}?mode=rw", uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bot_owner_settings'").fetchone():
                return
            if not db.execute("SELECT 1 FROM bots WHERE owner_id='local' LIMIT 1").fetchone():
                return
            if not _pending(db, names):
                return
            with db:
                db.execute("BEGIN IMMEDIATE")
                _archive(db, _pending(db, names), names)
    except (OSError, sqlite3.Error) as exc:
        logger.warning("Routine task receipt archive will retry on the next tick (%s)", type(exc).__name__)
