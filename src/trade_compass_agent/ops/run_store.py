"""SqliteRunStore — Job and step run persistence.

Replaces JsonJobRunStore with SQLite for indexed queries and atomic operations.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
import json
import logging
import sqlite3
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from trade_compass_agent.concurrency import file_transaction

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class RunRecord:
    id: str
    job_id: str
    trigger: str  # scheduler | api | cli | agent
    status: str  # queued | running | completed | degraded | failed | skipped | timed_out
    started_at: datetime | None = None
    finished_at: datetime | None = None
    message: str = ""
    artifact: str | None = None
    error: str | None = None
    created_at: datetime | None = None

    @property
    def ok(self) -> bool:
        return self.status == "completed"


@dataclass
class StepRunRecord:
    id: str
    run_id: str
    step_id: str
    status: str  # pending | running | completed | failed | timed_out
    started_at: datetime | None = None
    finished_at: datetime | None = None
    output: str | None = None
    error: str | None = None
    data_json: str | None = None


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_runs (
    id          TEXT PRIMARY KEY,
    job_id      TEXT NOT NULL,
    trigger     TEXT NOT NULL DEFAULT 'scheduler',
    status      TEXT NOT NULL DEFAULT 'queued',
    started_at  TEXT,
    finished_at TEXT,
    message     TEXT DEFAULT '',
    artifact    TEXT,
    error       TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS step_runs (
    id          TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL REFERENCES job_runs(id),
    step_id     TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    started_at  TEXT,
    finished_at TEXT,
    output      TEXT,
    error       TEXT,
    data_json   TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_job_status ON job_runs(job_id, status);
CREATE INDEX IF NOT EXISTS idx_runs_created ON job_runs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_step_runs_run ON step_runs(run_id);
"""


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

class SqliteRunStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(_SCHEMA)
            # Migration: add data_json column if missing
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(step_runs)").fetchall()}
            if "data_json" not in cols:
                conn.execute("ALTER TABLE step_runs ADD COLUMN data_json TEXT")

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # -- Job Runs --

    def create_run(self, job_id: str, trigger: str = "scheduler") -> RunRecord:
        with self._conn() as conn:
            return self._create_run_in(conn, job_id, trigger)

    @staticmethod
    def _create_run_in(conn: sqlite3.Connection, job_id: str, trigger: str) -> RunRecord:
        run = RunRecord(
            id=str(uuid4()),
            job_id=job_id,
            trigger=trigger,
            status="queued",
            created_at=datetime.now(),
        )
        conn.execute(
            "INSERT INTO job_runs (id, job_id, trigger, status, created_at) VALUES (?, ?, ?, ?, ?)",
            (run.id, run.job_id, run.trigger, run.status, _dt(run.created_at)),
        )
        return run

    def start_run(self, run: RunRecord) -> None:
        run.status = "running"
        run.started_at = datetime.now()
        with self._conn() as conn:
            conn.execute(
                "UPDATE job_runs SET status = 'running', started_at = ? WHERE id = ?",
                (_dt(run.started_at), run.id),
            )

    def start_run_if_idle(self, run: RunRecord) -> bool:
        """Claim one job atomically across scheduler, API and CLI workers."""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._start_run_if_idle_in(conn, run)

    @staticmethod
    def _start_run_if_idle_in(conn: sqlite3.Connection, run: RunRecord) -> bool:
        started_at = datetime.now()
        changed = conn.execute(
            "UPDATE job_runs SET status = 'running', started_at = ? "
            "WHERE id = ? AND status = 'queued' AND NOT EXISTS "
            "(SELECT 1 FROM job_runs WHERE job_id = ? AND status = 'running')",
            (_dt(started_at), run.id, run.job_id),
        ).rowcount
        if changed:
            run.status, run.started_at = "running", started_at
        return bool(changed)

    @contextmanager
    def own_scheduled_slot(self, job_id: str, claim, *, skip_reason=None):
        """Keep main's process lock over both admission and work, even on cancellation."""
        with ExitStack() as stack:
            try:
                stack.enter_context(self._job_owner(job_id))
            except BlockingIOError:
                # A competing worker may still be admitting the same slot.
                # Leave ownership and the slot claim to that worker.
                yield None
                return
            else:
                self._reap_job_runs(job_id, datetime.now())
            yield self.admit_scheduled_run(job_id, claim, skip_reason=skip_reason)

    def admit_scheduled_run(self, job_id: str, claim: Callable[[sqlite3.Connection], bool], *,
                            skip_reason: str | None) -> RunRecord | None:
        """Commit the slot claim and its running or skipped result together."""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not claim(conn):
                return None
            run = self._create_run_in(conn, job_id, "scheduler")
            if skip_reason is not None or not self._start_run_if_idle_in(conn, run):
                self._skip_run_in(conn, run, reason=skip_reason or "同一 Job 正在运行（overlap guard）")
            return run

    def claim_background_review(self, run: RunRecord) -> bool:
        """Atomically claim a queued or retryable review, globally single-flight."""
        started_at = datetime.now()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute(
                "UPDATE job_runs SET status = 'running', started_at = ?, finished_at = NULL "
                "WHERE id = ? AND job_id = 'background-review' "
                "AND status IN ('queued', 'degraded', 'failed', 'timed_out') "
                "AND NOT EXISTS (SELECT 1 FROM job_runs WHERE job_id = 'background-review' "
                "AND status = 'running')",
                (_dt(started_at), run.id),
            ).rowcount
        if changed:
            run.status, run.started_at = "running", started_at
        return bool(changed)

    def complete_run(self, run: RunRecord, *, message: str = "", artifact: str | None = None,
                     on_finished: Callable[[sqlite3.Connection], None] | None = None) -> None:
        run.status = "completed"
        run.finished_at = datetime.now()
        run.message = message
        run.artifact = artifact
        with self._conn() as conn:
            conn.execute(
                "UPDATE job_runs SET status = 'completed', finished_at = ?, message = ?, artifact = ?, error = NULL WHERE id = ?",
                (_dt(run.finished_at), message, artifact, run.id),
            )
            if on_finished is not None:
                on_finished(conn)

    def fail_run(self, run: RunRecord, *, error: str, message: str = "",
                 on_finished: Callable[[sqlite3.Connection], None] | None = None) -> None:
        run.status = "failed"
        run.finished_at = datetime.now()
        run.error = error
        run.message = message
        with self._conn() as conn:
            conn.execute(
                "UPDATE job_runs SET status = 'failed', finished_at = ?, error = ?, message = ? WHERE id = ?",
                (_dt(run.finished_at), error, message, run.id),
            )
            if on_finished is not None:
                on_finished(conn)

    def degrade_run(
        self,
        run: RunRecord,
        *,
        error: str,
        message: str = "",
        artifact: str | None = None,
        on_finished: Callable[[sqlite3.Connection], None] | None = None,
    ) -> None:
        run.status = "degraded"
        run.finished_at = datetime.now()
        run.error = error
        run.message = message
        run.artifact = artifact
        with self._conn() as conn:
            conn.execute(
                "UPDATE job_runs SET status = 'degraded', finished_at = ?, error = ?, "
                "message = ?, artifact = ? WHERE id = ?",
                (_dt(run.finished_at), error, message, artifact, run.id),
            )
            if on_finished is not None:
                on_finished(conn)

    def skip_run(self, run: RunRecord, *, reason: str) -> None:
        with self._conn() as conn:
            self._skip_run_in(conn, run, reason=reason)

    @staticmethod
    def _skip_run_in(conn: sqlite3.Connection, run: RunRecord, *, reason: str) -> None:
        run.status = "skipped"
        run.finished_at = datetime.now()
        run.message = reason
        conn.execute(
            "UPDATE job_runs SET status = 'skipped', finished_at = ?, message = ? WHERE id = ?",
            (_dt(run.finished_at), reason, run.id),
        )

    @staticmethod
    def record_unstarted_skip(conn: sqlite3.Connection, job_id: str, reason: str, at: datetime) -> str:
        """Record a terminal result inside the transaction that settles the scheduled slot."""
        run_id = str(uuid4())
        conn.execute(
            "INSERT INTO job_runs (id, job_id, trigger, status, created_at, finished_at, message) "
            "VALUES (?, ?, 'scheduler', 'skipped', ?, ?, ?)",
            (run_id, job_id, _dt(at.astimezone().replace(tzinfo=None)), _dt(at), reason),
        )
        return run_id

    def timeout_run(self, run: RunRecord, *, on_finished: Callable[[sqlite3.Connection], None] | None = None) -> None:
        run.status = "timed_out"
        run.finished_at = datetime.now()
        run.error = "Job execution timed out"
        with self._conn() as conn:
            conn.execute(
                "UPDATE job_runs SET status = 'timed_out', finished_at = ?, error = ? WHERE id = ?",
                (_dt(run.finished_at), run.error, run.id),
            )
            if on_finished is not None:
                on_finished(conn)

    def recent_runs(self, limit: int = 20, job_id: str | None = None) -> list[RunRecord]:
        with self._conn() as conn:
            if job_id:
                rows = conn.execute(
                    "SELECT * FROM job_runs WHERE job_id = ? ORDER BY created_at DESC LIMIT ?",
                    (job_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM job_runs ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [_row_to_run(r) for r in rows]

    def recent_runs_for_jobs(
        self,
        job_ids: Collection[str],
        *,
        limit: int = 20,
        include_custom_history: bool = False,
        include_research_history: bool = False,
    ) -> list[RunRecord]:
        """Return recent runs for the supplied scheduled-job IDs."""
        ids = sorted(set(job_ids))
        if not ids and not include_custom_history and not include_research_history:
            return []
        placeholders = ", ".join("?" for _ in ids)
        condition = f"job_id IN ({placeholders})" if ids else "0"
        if include_custom_history:
            condition += " OR job_id LIKE 'custom:%'"
        if include_research_history:
            condition += " OR job_id LIKE 'research:%'"
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM job_runs WHERE ({condition}) "
                "ORDER BY created_at DESC LIMIT ?",
                (*ids, limit),
            ).fetchall()
        return [_row_to_run(r) for r in rows]

    def get_run(self, run_id: str) -> RunRecord | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM job_runs WHERE id = ?", (run_id,)).fetchone()
        return _row_to_run(row) if row else None

    def is_job_running(self, job_id: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM job_runs WHERE job_id = ? AND status = 'running'",
                (job_id,),
            ).fetchone()
        return row[0] > 0

    def _job_owner(self, job_id: str):
        key = sha256(job_id.encode()).hexdigest()
        path = self.db_path.with_name(self.db_path.name + ".owners") / key
        return file_transaction(path, blocking=False, reentrant=False)

    @contextmanager
    def own_run(self, run: RunRecord):
        """Keep ownership while this invocation can still commit results."""
        with ExitStack() as stack:
            try:
                stack.enter_context(self._job_owner(run.job_id))
            except BlockingIOError:
                yield False
                return
            self._reap_job_runs(run.job_id, datetime.now())
            yield self.start_run_if_idle(run)

    def _reap_job_runs(self, job_id: str, ts: datetime) -> list[str]:
        with self._conn() as conn:
            rows = conn.execute("SELECT id FROM job_runs WHERE job_id = ? AND status = 'running'",
                                (job_id,)).fetchall()
            return [run_id for row in rows for run_id in self._mark_run_interrupted(
                conn, row["id"], ts, reason="execution owner exited while job was running")]

    def reap_interrupted_runs(self, *, now: datetime | None = None) -> list[str]:
        """Close orphaned jobs once their process-level owner has released the lock."""
        ts = now or datetime.now()
        with self._conn() as conn:
            rows = conn.execute(
                # These owners renew database leases, never the scheduler file lock.
                "SELECT DISTINCT job_id FROM job_runs WHERE status = 'running' AND job_id != 'background-review' "
                "AND job_id NOT LIKE 'bot:%' AND job_id NOT LIKE 'research:%'"
            ).fetchall()
        reaped = []
        for row in rows:
            try:
                with self._job_owner(row["job_id"]):
                    reaped.extend(self._reap_job_runs(row["job_id"], ts))
            except BlockingIOError:
                continue
        if reaped:
            logger.warning("Reaped %d interrupted job run(s): %s", len(reaped), reaped)
        return reaped

    def reap_orphan_step_runs(self, *, now: datetime | None = None) -> int:
        """Close ``running`` step rows whose parent run is no longer running."""
        ts = now or datetime.now()
        with self._conn() as conn:
            cur = conn.execute(
                """UPDATE step_runs
                   SET status = 'failed', finished_at = ?, error = ?
                   WHERE status = 'running'
                     AND run_id IN (
                         SELECT sr.run_id
                         FROM step_runs sr
                         LEFT JOIN job_runs jr ON jr.id = sr.run_id
                         WHERE sr.status = 'running'
                           AND (jr.id IS NULL OR jr.status != 'running')
                     )""",
                (_dt(ts), "orphaned step reaped: parent run is not running"),
            )
            count = cur.rowcount
        if count:
            logger.warning("Reaped %d orphaned step run(s)", count)
        return count

    def _mark_run_interrupted(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        ts: datetime,
        *,
        reason: str,
    ) -> list[str]:
        error = f"stale run reaped: {reason}"
        cur = conn.execute(
            "UPDATE job_runs SET status = 'failed', finished_at = ?, error = ?, message = ? "
            "WHERE id = ? AND status = 'running'",
            (_dt(ts), error, "orphaned run cleaned up", run_id),
        )
        if cur.rowcount == 0:
            return []
        conn.execute(
            "UPDATE step_runs SET status = 'failed', finished_at = ?, error = ? "
            "WHERE run_id = ? AND status = 'running'",
            (_dt(ts), "orphaned step reaped", run_id),
        )
        return [run_id]

    # -- Step Runs --

    def create_step_run(self, run_id: str, step_id: str) -> StepRunRecord:
        rec = StepRunRecord(id=str(uuid4()), run_id=run_id, step_id=step_id, status="pending")
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO step_runs (id, run_id, step_id, status) VALUES (?, ?, ?, ?)",
                (rec.id, rec.run_id, rec.step_id, rec.status),
            )
        return rec

    def start_step(self, rec: StepRunRecord) -> None:
        rec.status = "running"
        rec.started_at = datetime.now()
        with self._conn() as conn:
            conn.execute(
                "UPDATE step_runs SET status = 'running', started_at = ? WHERE id = ?",
                (_dt(rec.started_at), rec.id),
            )

    def complete_step(self, rec: StepRunRecord, output: str = "", data_json: str | None = None) -> None:
        rec.status = "completed"
        rec.finished_at = datetime.now()
        rec.output = output
        rec.data_json = data_json
        with self._conn() as conn:
            conn.execute(
                "UPDATE step_runs SET status = 'completed', finished_at = ?, output = ?, data_json = ? WHERE id = ?",
                (_dt(rec.finished_at), output, data_json, rec.id),
            )

    def skip_step(self, rec: StepRunRecord, reason: str) -> None:
        rec.status = "skipped"
        rec.finished_at = datetime.now()
        rec.output = reason
        with self._conn() as conn:
            conn.execute(
                "UPDATE step_runs SET status = 'skipped', finished_at = ?, output = ? WHERE id = ?",
                (_dt(rec.finished_at), reason, rec.id),
            )

    def fail_step(self, rec: StepRunRecord, error: str) -> None:
        rec.status = "failed"
        rec.finished_at = datetime.now()
        rec.error = error
        with self._conn() as conn:
            conn.execute(
                "UPDATE step_runs SET status = 'failed', finished_at = ?, error = ? WHERE id = ?",
                (_dt(rec.finished_at), error, rec.id),
            )

    def step_runs_for(self, run_id: str) -> list[StepRunRecord]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM step_runs WHERE run_id = ? ORDER BY started_at",
                (run_id,),
            ).fetchall()
        return [_row_to_step(r) for r in rows]

    # -- Migration helper --

    def import_from_jsonl(self, jsonl_path: Path) -> int:
        """One-time import from legacy JsonJobRunStore JSONL file."""
        if not jsonl_path.exists():
            return 0
        count = 0
        with self._conn() as conn:
            for line in jsonl_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                raw = json.loads(line)
                conn.execute(
                    """INSERT OR IGNORE INTO job_runs
                       (id, job_id, trigger, status, started_at, finished_at, message, artifact, error, created_at)
                       VALUES (?, ?, 'scheduler', ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        raw["id"],
                        raw["job_id"],
                        "completed" if raw.get("ok") else "failed",
                        raw.get("started_at"),
                        raw.get("finished_at"),
                        raw.get("message", ""),
                        raw.get("artifact"),
                        raw.get("error"),
                        raw.get("started_at"),
                    ),
                )
                count += 1
        logger.info("Imported %d legacy runs from %s", count, jsonl_path)
        return count


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _dt(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s)


def _row_to_run(row: sqlite3.Row) -> RunRecord:
    return RunRecord(
        id=row["id"],
        job_id=row["job_id"],
        trigger=row["trigger"],
        status=row["status"],
        started_at=_parse_dt(row["started_at"]),
        finished_at=_parse_dt(row["finished_at"]),
        message=row["message"] or "",
        artifact=row["artifact"],
        error=row["error"],
        created_at=_parse_dt(row["created_at"]),
    )


def _row_to_step(row: sqlite3.Row) -> StepRunRecord:
    return StepRunRecord(
        id=row["id"],
        run_id=row["run_id"],
        step_id=row["step_id"],
        status=row["status"],
        started_at=_parse_dt(row["started_at"]),
        finished_at=_parse_dt(row["finished_at"]),
        output=row["output"],
        error=row["error"],
        data_json=row["data_json"] if "data_json" in row.keys() else None,
    )
