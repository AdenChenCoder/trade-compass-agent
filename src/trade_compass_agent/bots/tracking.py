"""Recurring read-only work backed by the existing Bot trigger ledger."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import uuid4

from trade_compass_agent.bots.cascades import SHANGHAI
from trade_compass_agent.bots.models import Trigger
from trade_compass_agent.ops.trading_calendar import is_trading_day, next_trading_day

WORK_ACTIONS = frozenset({"ask_user", "continue_work", "finish_work", "wait"})


def next_review(trigger, stamp):
    local = datetime.fromisoformat(stamp).astimezone(SHANGHAI)
    hour, minute = map(int, trigger.time.split(":"))
    candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= local or not is_trading_day(local.date()):
        candidate = datetime.combine(next_trading_day(local.date()), candidate.timetz())
    return candidate.astimezone(timezone.utc).isoformat()


def register(db, bot_id, work_id, review_time, stamp):
    trigger = Trigger(kind="daily", time=review_time)
    due = next_review(trigger, stamp)
    db.execute(
        "INSERT INTO bot_triggers VALUES(?,?,?,?,?,?,1,NULL,?)",
        (uuid4().hex, bot_id, None, work_id, trigger.model_dump_json(), due, stamp),
    )
    return due


def work_plan(db, work):
    if not work:
        return None
    row = db.execute(
        "SELECT payload FROM bot_events WHERE bot_id=? AND kind='work_plan' "
        "AND json_extract(payload,'$.work_id')=? ORDER BY seq LIMIT 1",
        (work["bot_id"], work["id"]),
    ).fetchone()
    return json.loads(row["payload"]) if row is not None else None


def context(plan):
    if plan and (plan.get("tracking") or plan.get("read_only")):
        return {"recurring": bool(plan.get("tracking")), **(plan.get("tracking") or {})}


def has_next_review(db, work_id):
    return db.execute(
        "SELECT 1 FROM bot_triggers WHERE work_id=? AND enabled=1 AND json_extract(spec,'$.kind')='daily'",
        (work_id,),
    ).fetchone() is not None


def release(service, db, row, trigger, stamp):
    from trade_compass_agent.bots.store import encode

    due = row["next_due_at"]
    db.execute("UPDATE bot_triggers SET next_due_at=? WHERE id=?", (next_review(trigger, stamp), row["id"]))
    local = datetime.fromisoformat(stamp).astimezone(SHANGHAI)
    if not is_trading_day(local.date()) or local.strftime("%H:%M") < trigger.time:
        return
    work = service._owned(db, "bot_work_items", row["bot_id"], row["work_id"])
    if work["state"] not in {"waiting_source", "failed"}:
        return
    work.update(state="queued", revision=work["revision"] + 1, continuation_count=0, updated_at=stamp)
    db.execute("UPDATE bot_work_items SET state='queued',revision=?,continuation_count=0,updated_at=? WHERE id=?",
               (work["revision"], stamp, work["id"]))
    db.execute("INSERT INTO bot_work_revisions VALUES(?,?,?,?)", (work["id"], work["revision"], encode(work), stamp))
    service._event(db, row["bot_id"], "research_review_due", f"research-review:{row['id']}:{due}", {
        "work_id": work["id"], "work_revision": work["revision"], "scheduled_for": due, "actual_wake_at": stamp,
        "root_event_id": work["origin_event_id"],
    }, state="consumed", created_at=stamp)
    if limit := (context(work_plan(db, work)) or {}).get("sessions"):
        count = db.execute(
            "SELECT count(*) FROM bot_events WHERE bot_id=? AND kind='research_review_due' "
            "AND json_extract(payload,'$.work_id')=?", (row["bot_id"], work["id"]),
        ).fetchone()[0]
        if count >= limit:
            db.execute("UPDATE bot_triggers SET enabled=0 WHERE id=?", (row["id"],))
