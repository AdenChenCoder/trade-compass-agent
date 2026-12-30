"""Recurring read-only work backed by the existing Bot trigger ledger."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import uuid4

from trade_compass_agent.bots.cascades import SHANGHAI
from trade_compass_agent.bots.models import Trigger
from trade_compass_agent.ops.trading_calendar import is_trading_day, next_trading_day

WORK_ACTIONS = frozenset({"ask_user", "continue_work", "finish_work", "wait"})


def next_review(trigger, stamp, interval=1):
    local = datetime.fromisoformat(stamp).astimezone(SHANGHAI)
    hour, minute = map(int, trigger.time.split(":"))
    candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= local or not is_trading_day(local.date()):
        candidate = datetime.combine(next_trading_day(local.date()), candidate.timetz())
    for _ in range(interval - 1):
        candidate = datetime.combine(next_trading_day(candidate.date()), candidate.timetz())
    return candidate.astimezone(timezone.utc).isoformat()


def cadence_text(interval, review_time):
    days = "每个沪深交易日" if interval == 1 else f"每隔 {interval} 个沪深交易日"
    return f"{days} {review_time}（上海时间）"


def register(db, bot_id, work_id, review_time, stamp, *, interval=1):
    trigger = Trigger(kind="daily", time=review_time)
    due = next_review(trigger, stamp, interval)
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


def latest_focus(db, work):
    if not work:
        return None
    row = db.execute(
        "SELECT payload FROM bot_events WHERE bot_id=? AND kind='research_review_focus' "
        "AND json_extract(payload,'$.work_id')=? ORDER BY seq DESC LIMIT 1",
        (work["bot_id"], work["id"]),
    ).fetchone()
    return json.loads(row["payload"]) if row else None


def record_focus(service, db, claim, focus, verification):
    from trade_compass_agent.runtime.bot_report_contract import incomplete
    from trade_compass_agent.runtime.bot_report_publication import read_owned_publication

    work = claim["work"]
    if not has_next_review(db, work["id"]) or not verification or incomplete(verification):
        return False
    try:
        artifact = read_owned_publication(service.data_dir, verification, claim["run_id"])
    except (OSError, ValueError, TypeError, KeyError):
        return False
    for receipt in artifact.get("receipts", []):
        try:
            result = json.loads(receipt["result"])
        except (KeyError, TypeError, ValueError):
            continue
        if (isinstance(result, dict) and result and not result.get("error")
                and result.get("data_status") not in {"unavailable", "failed", "empty"}):
            break
    else:
        return False
    previous = latest_focus(db, work)
    if previous and previous["checks"] == focus.checks:
        return False
    service._event(db, work["bot_id"], "research_review_focus", f"research-focus:{claim['run_id']}", {
        **focus.model_dump(), "work_id": work["id"], "run_id": claim["run_id"],
        "artifact_id": verification["artifact_id"],
    }, state="consumed")
    return True


def release_due(service, db, stamp):
    rows = db.execute(
        "SELECT t.* FROM bot_triggers t JOIN bots b ON b.id=t.bot_id "
        "WHERE b.owner_id=? AND b.lifecycle='active' AND t.enabled=1 AND t.work_id IS NOT NULL "
        "AND t.next_due_at<=? AND json_extract(t.spec,'$.kind')='daily'",
        (service.owner_id, stamp),
    ).fetchall()
    for row in rows:
        if service._bot(db, row["bot_id"])["spec"]["autonomy_enabled"]:
            release(service, db, row, Trigger.model_validate_json(row["spec"]), stamp)


def has_next_review(db, work_id):
    return db.execute(
        "SELECT 1 FROM bot_triggers WHERE work_id=? AND enabled=1 AND json_extract(spec,'$.kind')='daily'",
        (work_id,),
    ).fetchone() is not None


def release(service, db, row, trigger, stamp):
    from trade_compass_agent.bots.store import encode

    due = row["next_due_at"]
    work = service._owned(db, "bot_work_items", row["bot_id"], row["work_id"])
    if work["state"] not in {"waiting_source", "failed"}:
        return
    local = datetime.fromisoformat(stamp).astimezone(SHANGHAI)
    plan = context(work_plan(db, work)) or {}
    interval = plan.get("interval_sessions", 1)
    # A new notice can also invalidate an intervening day of a multi-session review.
    # Count from the last actual review (or registration), retaining the local review time.
    if interval > 1 or not is_trading_day(datetime.fromisoformat(due).astimezone(SHANGHAI).date()):
        previous = db.execute(
            "SELECT created_at FROM bot_events WHERE bot_id=? AND kind='research_review_due' "
            "AND json_extract(payload,'$.work_id')=? ORDER BY seq DESC LIMIT 1",
            (row["bot_id"], work["id"]),
        ).fetchone()
        anchor = (datetime.fromisoformat(previous[0]).astimezone(SHANGHAI).replace(hour=23, minute=59).isoformat()
                  if previous else row["created_at"])
        due = next_review(trigger, anchor, interval)
        if datetime.fromisoformat(due) > datetime.fromisoformat(stamp):
            db.execute("UPDATE bot_triggers SET next_due_at=? WHERE id=?", (due, row["id"]))
            return
    if not is_trading_day(local.date()):
        return
    # Start the next interval from the actual review day, also after downtime.
    anchor = local.replace(hour=23, minute=59).isoformat()
    next_due = next_review(trigger, anchor, interval)
    db.execute("UPDATE bot_triggers SET next_due_at=? WHERE id=?", (next_due, row["id"]))
    work.update(state="queued", revision=work["revision"] + 1, continuation_count=0, updated_at=stamp)
    db.execute("UPDATE bot_work_items SET state='queued',revision=?,continuation_count=0,updated_at=? WHERE id=?",
               (work["revision"], stamp, work["id"]))
    db.execute("INSERT INTO bot_work_revisions VALUES(?,?,?,?)", (work["id"], work["revision"], encode(work), stamp))
    service._event(db, row["bot_id"], "research_review_due", f"research-review:{row['id']}:{due}", {
        "work_id": work["id"], "work_revision": work["revision"], "scheduled_for": due, "actual_wake_at": stamp,
        "root_event_id": work["origin_event_id"],
    }, state="consumed", created_at=stamp)
    if limit := plan.get("sessions"):
        count = db.execute(
            "SELECT count(*) FROM bot_events WHERE bot_id=? AND kind='research_review_due' "
            "AND json_extract(payload,'$.work_id')=?", (row["bot_id"], work["id"]),
        ).fetchone()[0]
        if count >= limit:
            db.execute("UPDATE bot_triggers SET enabled=0 WHERE id=?", (row["id"],))
