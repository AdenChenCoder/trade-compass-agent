"""Durable research checks. The existing job ledger owns execution status."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from trade_compass_agent.ops import trading_calendar

SCHEMA = """
CREATE TABLE IF NOT EXISTS research_checks (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL UNIQUE REFERENCES job_runs(id),
    task_id TEXT NOT NULL REFERENCES research_tasks(id),
    task_revision INTEGER NOT NULL,
    scope_key TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    trigger_key TEXT NOT NULL,
    trigger_kind TEXT NOT NULL,
    scheduled_for TEXT NOT NULL,
    session_id TEXT NOT NULL UNIQUE,
    retry_of TEXT UNIQUE,
    baseline_run_id TEXT,
    lease_token TEXT,
    lease_until REAL NOT NULL DEFAULT 0,
    deadline REAL NOT NULL DEFAULT 0,
    publication_state TEXT NOT NULL DEFAULT 'pending',
    terminal_reason TEXT NOT NULL DEFAULT '',
    result_json TEXT,
    receipts_json TEXT NOT NULL DEFAULT '[]',
    UNIQUE(task_id, trigger_key)
);
CREATE INDEX IF NOT EXISTS idx_research_checks_task ON research_checks(task_id, seq);
CREATE TABLE IF NOT EXISTS research_worker_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS research_notices (
    run_id TEXT PRIMARY KEY REFERENCES research_checks(run_id),
    task_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending'
);
"""

_SELECT = "SELECT c.*, j.status, j.created_at, j.started_at, j.finished_at, j.message, j.error FROM research_checks c JOIN job_runs j ON j.id=c.run_id "


def scope_key(spec):
    scope = {key: spec[key] for key in ("symbols", "hypotheses")}
    return hashlib.sha256(json.dumps(scope, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def next_slot(spec, after):
    zone = ZoneInfo(spec["schedule"]["timezone"])
    local = after.astimezone(zone)
    hour, minute = map(int, spec["schedule"]["time"].split(":"))
    for offset in range(370):
        candidate = (local + timedelta(days=offset)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate > local and trading_calendar.is_trading_day(candidate.date()):
            return candidate.astimezone(timezone.utc)
    return None


def invalidate(conn, task_id, stamp, reason):
    rows = conn.execute(_SELECT + "WHERE c.task_id=? AND j.status IN ('queued','running')", (task_id,)).fetchall()
    for row in rows:
        conn.execute("UPDATE job_runs SET status=?, finished_at=?, error=? WHERE id=?",
                     ("skipped" if row["status"] == "queued" else "failed", stamp, reason, row["run_id"]))
        conn.execute("UPDATE research_checks SET lease_token=NULL, lease_until=0, publication_state='superseded', terminal_reason=? WHERE run_id=?",
                     (reason, row["run_id"]))


class ResearchChecks:
    def __init__(self, service):
        self.service = service
        self._heartbeat_value = None

    def _error(self, code, message):
        from trade_compass_agent.ops.research_tasks import ResearchTaskError
        raise ResearchTaskError(code, message)

    @property
    def configured(self):
        config = self.service.config
        return config is not None and config.llm.provider not in {"", "disabled"}

    def heartbeat(self):
        self._heartbeat_value = str(self.service._now().timestamp())
        with self.service._conn() as conn:
            conn.execute("INSERT INTO research_worker_state VALUES ('heartbeat', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (self._heartbeat_value,))

    def stop_heartbeat(self):
        with self.service._conn() as conn:
            conn.execute("DELETE FROM research_worker_state WHERE key='heartbeat' AND value=?", (self._heartbeat_value,))

    def worker_running(self, conn):
        row = conn.execute("SELECT value FROM research_worker_state WHERE key='heartbeat'").fetchone()
        return bool(row and 0 <= self.service._now().timestamp() - float(row[0]) < 90)

    def _latest(self, conn, task_id):
        return conn.execute(_SELECT + "WHERE c.task_id=? ORDER BY c.seq DESC LIMIT 1", (task_id,)).fetchone()

    def baseline(self, conn, task):
        return conn.execute(_SELECT + "WHERE c.task_id=? AND c.scope_key=? AND c.publication_state='accepted' "
                            "AND j.status='completed' ORDER BY c.seq DESC LIMIT 1",
                            (task["id"], scope_key(task["spec"]))).fetchone()

    def due(self, conn, task, *, now=None):
        now = now or self.service._now()
        if task["status"] != "active" or not task.get("execution_authorized", False):
            return None
        latest = self._latest(conn, task["id"])
        count = conn.execute("SELECT COUNT(*) FROM research_checks WHERE task_id=?", (task["id"],)).fetchone()[0]
        if count >= task["spec"]["budget"]["max_checks"]:
            return None
        if latest and latest["status"] in {"queued", "running"}:
            return None
        if latest is None or latest["scope_key"] != scope_key(task["spec"]):
            return (now, "baseline", f"baseline:{task['revision']}", None)
        # Retry only an unfinished read, once, within the same user revision.
        if (latest["status"] in {"failed", "timed_out"} and latest["task_revision"] == task["revision"]
                and latest["terminal_reason"] in {"execution_error", "interrupted", "timed_out"}
                and latest["retry_of"] is None and task["spec"]["budget"]["max_retries"]):
            at = datetime.fromisoformat(latest["finished_at"]) + timedelta(seconds=60)
            return (at, "retry", f"retry:{latest['run_id']}", latest["run_id"])
        at = next_slot(task["spec"], datetime.fromisoformat(latest["started_at"] or latest["created_at"]))
        if at is None:
            return None
        # Merge missed slots into one current read; never replay missed historical checks.
        if at < now:
            local = now.astimezone(ZoneInfo(task["spec"]["schedule"]["timezone"]))
            at = now if trading_calendar.is_trading_day(local.date()) else next_slot(task["spec"], now)
            if at is None:
                return None
        return (at, "scheduled", f"scheduled:{task['revision']}:{at.isoformat()}", None)

    def enqueue(self, conn, task, *, trigger, key, scheduled_for, retry_of=None):
        if task["status"] != "active":
            self._error("invalid_transition", "Resume the task before requesting a check")
        now = self.service._now()
        if datetime.fromisoformat(task["spec"]["ends_at"]) <= now:
            self._error("invalid_deadline", "Update the end time before requesting a check")
        prior = conn.execute("SELECT run_id FROM research_checks WHERE task_id=? AND trigger_key=?", (task["id"], key)).fetchone()
        if prior:
            return prior[0]
        count = conn.execute("SELECT COUNT(*) FROM research_checks WHERE task_id=?", (task["id"],)).fetchone()[0]
        if count >= task["spec"]["budget"]["max_checks"]:
            self._error("budget_exhausted", "The task check budget has been used")
        if conn.execute(_SELECT + "WHERE c.task_id=? AND j.status IN ('queued','running')", (task["id"],)).fetchone():
            self._error("check_busy", "This task already has a queued or running check")
        run_id = str(uuid4())
        day = now.astimezone(ZoneInfo(task["spec"]["schedule"]["timezone"])).date().isoformat()
        session_id = f"scheduler-research-{task['id']}-{run_id}-{day}"
        conn.execute("INSERT INTO job_runs (id,job_id,trigger,status,created_at) VALUES (?,?,?,'queued',?)",
                     (run_id, f"research:{task['id']}", trigger, now.isoformat()))
        conn.execute("INSERT INTO research_checks (run_id,task_id,task_revision,scope_key,spec_json,trigger_key,trigger_kind,scheduled_for,session_id,retry_of) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?)", (run_id, task["id"], task["revision"], scope_key(task["spec"]),
                         json.dumps(task["spec"], ensure_ascii=False), key, trigger, scheduled_for.isoformat(), session_id, retry_of))
        return run_id

    def maintain(self):
        """Reap lost owners, expire tasks, and queue due work without executing models."""
        self.heartbeat()
        now = self.service._now()
        with self.service._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            lost = conn.execute(_SELECT + "WHERE j.status='running' AND (c.lease_until<=? OR c.deadline<=?)",
                                (now.timestamp(), now.timestamp())).fetchall()
            for row in lost:
                reason = "timed_out" if row["deadline"] <= now.timestamp() else "interrupted"
                conn.execute("UPDATE job_runs SET status=?,finished_at=?,error=? WHERE id=?",
                             ("timed_out" if reason == "timed_out" else "failed", now.isoformat(), reason, row["run_id"]))
                conn.execute("UPDATE research_checks SET publication_state='rejected',terminal_reason=?,lease_token=NULL WHERE run_id=?", (reason, row["run_id"]))
                task = self.service._record(conn, row["task_id"])
                previous = conn.execute(_SELECT + "WHERE c.task_id=? AND c.seq<? ORDER BY c.seq DESC LIMIT 1",
                                        (row["task_id"], row["seq"])).fetchone()
                self._notice(conn, task, row, None, previous, now)
            tasks = [json.loads(r[0]) for r in conn.execute("SELECT record_json FROM research_tasks WHERE status IN ('active','paused')")]
            for task in tasks:
                if datetime.fromisoformat(task["spec"]["ends_at"]) <= now:
                    continue
                if not self.configured:
                    continue
                due = self.due(conn, task, now=now)
                if due and due[0] <= now:
                    self.enqueue(conn, task, trigger=due[1], key=due[2], scheduled_for=due[0], retry_of=due[3])
        from trade_compass_agent.ops.research_tasks import ControlResearchTask, ResearchTaskError
        for task in tasks:
            if task.get("execution_authorized", False) and datetime.fromisoformat(task["spec"]["ends_at"]) <= now:
                try:
                    self.service.control(task["id"], ControlResearchTask(request_key=f"expiry:{task['id']}:{task['revision']}",
                                         expected_revision=task["revision"], action="end"))
                except ResearchTaskError as exc:
                    if exc.detail["code"] not in {"revision_conflict", "invalid_transition"}:
                        raise

    def claim(self):
        if not self.configured:
            return None
        now = self.service._now()
        with self.service._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(_SELECT + "WHERE j.status='running' LIMIT 1").fetchone():
                return None
            rows = conn.execute(_SELECT + "WHERE j.status='queued' ORDER BY c.seq").fetchall()
            for row in rows:
                task = self.service._record(conn, row["task_id"])
                authorized = task.get("execution_authorized", False) or row["trigger_kind"] == "manual"
                if (not authorized or task["status"] != "active" or task["revision"] != row["task_revision"]
                        or datetime.fromisoformat(task["spec"]["ends_at"]) <= now):
                    invalidate(conn, task["id"], now.isoformat(), "requirements_changed")
                    continue
                if row["trigger_kind"] == "scheduled":
                    local = now.astimezone(ZoneInfo(task["spec"]["schedule"]["timezone"]))
                    if not trading_calendar.is_trading_day(local.date()):
                        continue
                token = uuid4().hex
                seconds = task["spec"]["budget"]["max_check_seconds"]
                deadline = min(now.timestamp() + seconds, datetime.fromisoformat(task["spec"]["ends_at"]).timestamp())
                conn.execute("UPDATE job_runs SET status='running',started_at=? WHERE id=?", (now.isoformat(), row["run_id"]))
                baseline = self.baseline(conn, task)
                baseline_id = baseline["run_id"] if baseline else None
                conn.execute("UPDATE research_checks SET lease_token=?,lease_until=?,deadline=?,baseline_run_id=? WHERE run_id=?",
                             (token, min(deadline, now.timestamp() + 90), deadline, baseline_id, row["run_id"]))
                return {**dict(row), "task": task, "lease_token": token, "deadline": deadline, "started_at": now.isoformat(),
                        "baseline_run_id": baseline_id, "baseline": json.loads(baseline["result_json"]) if baseline else None}
        return None

    def valid(self, check, *, renew=False):
        now = self.service._now().timestamp()
        with self.service._conn() as conn:
            row = conn.execute("SELECT c.run_id FROM research_checks c JOIN job_runs j ON j.id=c.run_id "
                "JOIN research_tasks t ON t.id=c.task_id WHERE c.run_id=? AND c.lease_token=? AND c.lease_until>? AND c.deadline>? "
                "AND j.status='running' AND t.status='active' AND t.revision=c.task_revision",
                (check["run_id"], check["lease_token"], now, now)).fetchone()
            if row and renew:
                conn.execute("UPDATE research_checks SET lease_until=MIN(deadline,?) WHERE run_id=? AND lease_token=?",
                             (now + 90, check["run_id"], check["lease_token"]))
            return row is not None

    def execution_input(self, reference):
        """Workflow arguments identify an owner; the database supplies its context."""
        if not self.valid(reference):
            raise ValueError("Research check no longer owns an active execution")
        with self.service._conn() as conn:
            row = conn.execute(_SELECT + "WHERE c.run_id=? AND c.lease_token=?",
                               (reference["run_id"], reference["lease_token"])).fetchone()
            if row is None:
                raise ValueError("Research check ownership changed")
            baseline = conn.execute("SELECT result_json FROM research_checks WHERE run_id=? AND task_id=?",
                                    (row["baseline_run_id"], row["task_id"])).fetchone()
            return {**dict(row), "baseline": json.loads(baseline[0]) if baseline else None}

    def finish(self, check, *, result=None, receipts=(), error="", reason=""):
        now = self.service._now()
        with self.service._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(_SELECT + "WHERE c.run_id=?", (check["run_id"],)).fetchone()
            task = self.service._record(conn, check["task_id"])
            if row["status"] != "running" or row["lease_token"] != check["lease_token"]:
                # Keep partial receipts without altering an already committed result.
                if row["publication_state"] != "accepted" and receipts:
                    conn.execute("UPDATE research_checks SET receipts_json=? WHERE run_id=?", (json.dumps(list(receipts), ensure_ascii=False), row["run_id"]))
                return False
            # Use the same terminal state, notice and retry policy whether
            # the executor or the next maintenance scan observes expiry first.
            if task["status"] != "active" or task["revision"] != check["task_revision"]:
                invalidate(conn, task["id"], now.isoformat(), "requirements_changed")
                return False
            if row["lease_until"] <= now.timestamp() or row["deadline"] <= now.timestamp():
                reason = "timed_out" if row["deadline"] <= now.timestamp() else "interrupted"
                result, error = None, reason
            accepted = result is not None and not error
            previous = conn.execute(_SELECT + "WHERE c.task_id=? AND c.seq<? AND c.publication_state IN ('accepted','rejected') ORDER BY c.seq DESC LIMIT 1",
                                    (check["task_id"], row["seq"])).fetchone()
            status = ("degraded" if result["outcome"] == "inconclusive" else "completed") if accepted else ("timed_out" if reason == "timed_out" else "failed")
            message = result["summary"] if accepted else "本次研究检查未完成。"
            conn.execute("UPDATE job_runs SET status=?,finished_at=?,message=?,error=? WHERE id=?",
                         (status, now.isoformat(), message, error or None, row["run_id"]))
            conn.execute("UPDATE research_checks SET result_json=?,receipts_json=?,publication_state=?,terminal_reason=?,lease_token=NULL,lease_until=0 WHERE run_id=?",
                         (json.dumps(result, ensure_ascii=False) if result else None, json.dumps(list(receipts), ensure_ascii=False),
                          "accepted" if accepted else "rejected", reason, row["run_id"]))
            self._notice(conn, task, row, result if accepted else None, previous, now)
            return accepted

    def _notice(self, conn, task, row, result, previous, now):
        policy = task["spec"]["notifications"]
        old = json.loads(previous["result_json"]) if previous and previous["result_json"] else None
        kinds = []
        if result:
            if result["changes"] and policy["material_changes"]:
                kinds.append("研究判断变化")
            if policy["data_gaps"]:
                if result["gaps"] and result["gaps"] != (old or {}).get("gaps"):
                    kinds.append("资料待核实")
                elif not result["gaps"] and old and old["gaps"]:
                    kinds.append("资料恢复")
            local = now.astimezone(ZoneInfo(task["spec"]["schedule"]["timezone"]))
            week = local.isocalendar()[:2]
            prior_week = datetime.fromisoformat(previous["created_at"]).astimezone(local.tzinfo).isocalendar()[:2] if previous else None
            if policy["weekly_summary"] and local.weekday() >= 4 and (not previous or prior_week != week
                    or datetime.fromisoformat(previous["created_at"]).astimezone(local.tzinfo).weekday() < 4):
                kinds.append("本周研究回顾")
        elif previous is None or previous["status"] not in {"failed", "timed_out"}:
            kinds.append("研究检查未完成")
        if not kinds:
            return
        summary = result["summary"] if result else "本次研究检查未完成，结果可在任务的检查历史中查看。"
        details = "\n".join(f"{a['symbol']} · {a['hypothesis_id']}：{a['explanation']}" for a in result["assessments"]) if result else ""
        if "本周研究回顾" in kinds:
            start = (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
            history = conn.execute(_SELECT + "WHERE c.task_id=? AND j.created_at>=? AND c.seq<=? ORDER BY c.seq",
                                   (task["id"], start.isoformat(), row["seq"])).fetchall()
            completed = sum(r["status"] == "completed" for r in history)
            incomplete = sum(r["status"] in {"failed", "timed_out", "degraded"} for r in history)
            changes = sum(len(json.loads(r["result_json"]).get("changes", [])) for r in history if r["result_json"])
            summary = f"本周已记录 {len(history)} 次检查，其中 {completed} 次完整完成、{incomplete} 次未完成或有资料缺口，记录 {changes} 项判断变化。\n最新检查：{summary}"
        if len(details) > 10000:
            details = details[:10000] + "\n完整依据与缺口见任务检查历史。"
        payload = {"channel": f"research:{task['id']}", "title": f"{task['title']}：{'、'.join(kinds)}",
                   "message": f"检查时间：{now.isoformat()}\n{summary}\n{details}",
                   "severity": "warning" if not result or result["gaps"] else "info",
                   "task_status": "degraded" if result and result["gaps"] else "completed" if result else "failed"}
        conn.execute("INSERT INTO research_notices (run_id,task_id,created_at,payload_json) VALUES (?,?,?,?)",
                     (row["run_id"], task["id"], now.isoformat(), json.dumps(payload, ensure_ascii=False)))

    def deliver_pending(self):
        """Project committed notices once into the existing station/mobile event feed.

        The outbox is authoritative. A crash after writing the feed is replayed by
        stable event ID, without invoking the model or duplicating the visible event.
        """
        from trade_compass_agent.domain import Notification
        from trade_compass_agent.ops.notifications import JsonNotificationStore
        config = self.service.config
        if config is None:
            return
        store = JsonNotificationStore(config.data_dir / "notifications.jsonl", config.notifications.max_records)
        with self.service._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT n.*,t.status,t.revision,c.task_revision FROM research_notices n JOIN research_tasks t ON t.id=n.task_id JOIN research_checks c ON c.run_id=n.run_id WHERE n.state='pending' ORDER BY n.created_at LIMIT 20").fetchall()
            for row in rows:
                state = "suppressed"
                # Manual checks advance optimistic concurrency without changing
                # requirements. A pause, edit or cancellation still fences delivery.
                changed = conn.execute(
                    "SELECT 1 FROM research_task_events WHERE task_id=? AND revision>? "
                    "AND kind!='check_requested' LIMIT 1", (row["task_id"], row["task_revision"]),
                ).fetchone()
                if config.notifications.enabled and row["status"] == "active" and not changed:
                    store.append(Notification(**json.loads(row["payload_json"])), event_id=f"research-check:{row['run_id']}", once=True,
                                 created_at=datetime.fromisoformat(row["created_at"]))
                    state = "published"
                conn.execute("UPDATE research_notices SET state=? WHERE run_id=?", (state, row["run_id"]))

    def view(self, conn, task):
        latest = self._latest(conn, task["id"])
        count = conn.execute("SELECT COUNT(*) FROM research_checks WHERE task_id=?", (task["id"],)).fetchone()[0]
        due = self.due(conn, task)
        running = self.worker_running(conn)
        ready = self.configured and running
        baseline = self.baseline(conn, task)
        state = (task["status"] if task["status"] != "active" else
                 latest["status"] if latest and latest["status"] in {"queued", "running"} else
                 "activation_required" if not task.get("execution_authorized", False) else
                 "configuration_required" if not self.configured else "scheduler_stopped" if not running else
                 "budget_exhausted" if count >= task["spec"]["budget"]["max_checks"] and not (latest and latest["status"] in {"queued", "running"}) else
                 latest["status"] if latest and latest["status"] in {"queued", "running"} else "waiting")
        return {"available": ready, "state": state, "scheduler_running": running,
                "checks_used": count, "checks_remaining": max(0, task["spec"]["budget"]["max_checks"] - count),
                "last_check_at": conn.execute("SELECT MAX(j.finished_at) FROM research_checks c JOIN job_runs j ON j.id=c.run_id WHERE c.task_id=?", (task["id"],)).fetchone()[0],
                "next_check_at": due[0].isoformat() if due and ready and due[0] < datetime.fromisoformat(task["spec"]["ends_at"]) else None,
                "identity_verified": bool(baseline and json.loads(baseline["result_json"]).get("identity_verified")),
                "latest_check": self.serialize(latest) if latest else None,
                "baseline_run_id": baseline["run_id"] if baseline else None}

    @staticmethod
    def serialize(row, *, detail=False):
        result = {key: row[key] for key in ("run_id", "task_id", "task_revision", "trigger_kind", "scheduled_for", "session_id",
                  "retry_of", "baseline_run_id", "publication_state", "terminal_reason", "status", "created_at", "started_at", "finished_at", "message", "error")}
        if detail:
            result.update(spec=json.loads(row["spec_json"]), result=json.loads(row["result_json"]) if row["result_json"] else None,
                          receipts=json.loads(row["receipts_json"]))
        return result

    def list(self, task_id, *, limit=20, after=0):
        self.service._page_args(limit, after)
        with self.service._conn() as conn:
            self.service._record(conn, task_id)
            rows = conn.execute(_SELECT + "WHERE c.task_id=? AND c.seq>? ORDER BY c.seq LIMIT ?", (task_id, after, limit + 1)).fetchall()
            total = conn.execute("SELECT COUNT(*) FROM research_checks WHERE task_id=?", (task_id,)).fetchone()[0]
        return {"checks": [self.serialize(row) for row in rows[:limit]], "total": total,
                "next_cursor": rows[limit - 1]["seq"] if len(rows) > limit else None}

    def get(self, task_id, run_id):
        with self.service._conn() as conn:
            row = conn.execute(_SELECT + "WHERE c.task_id=? AND c.run_id=?", (task_id, run_id)).fetchone()
            if row is None:
                self._error("not_found", "Research check not found")
            notice = conn.execute("SELECT state,payload_json FROM research_notices WHERE run_id=?", (run_id,)).fetchone()
            return {**self.serialize(row, detail=True), "notification": {"state": notice["state"], "payload": json.loads(notice["payload_json"])} if notice else None}
