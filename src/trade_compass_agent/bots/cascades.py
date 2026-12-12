"""Runtime-owned causal records for delayed work follow-ups."""
from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from trade_compass_agent.bots.models import Trigger

MAX_HOPS = 6
STOPPED_MESSAGE = "连续自动跟进达到上限，已保留工作记录。需要继续时，可以在对话中交办新的工作。"
CHAIN_KINDS = "'work_plan','work_wakeup','cascade_stopped'"
WORK_MATCH = "json_extract(payload,'$.work_id')"
SHANGHAI = ZoneInfo("Asia/Shanghai")
LATE_AFTER = timedelta(minutes=15)


def stopped(db, work):
    return db.execute(
        "SELECT 1 FROM bot_events WHERE bot_id=? AND dedupe_key=? AND kind='cascade_stopped'",
        (work["bot_id"], f"cascade-stopped:{work['id']}"),
    ).fetchone() is not None


def work_states(db, bot_id):
    return {row["work_id"]: row["stopped"] for row in db.execute(
        f"SELECT {WORK_MATCH} AS work_id, MAX(kind='cascade_stopped') AS stopped "
        "FROM bot_events WHERE bot_id=? AND kind IN ('work_wakeup','cascade_stopped') GROUP BY work_id", (bot_id,),
    )}


def withdraw_timers(db, work_id, *, keep_recurring=False):
    db.execute(
        "UPDATE bot_events SET state='withdrawn' WHERE kind='work_wakeup' AND state='scheduled' "
        "AND id IN (SELECT id FROM bot_triggers WHERE work_id=? AND enabled=1)", (work_id,),
    )
    db.execute(
        "UPDATE bot_triggers SET enabled=0 WHERE work_id=? AND enabled=1 "
        "AND (?=0 OR json_extract(spec,'$.kind')='once')",
        (work_id, keep_recurring),
    )


def schedule(service, db, work, run_id, wake_at, stamp):
    bot_id, work_id = work["bot_id"], work["id"]
    previous = db.execute(
        f"SELECT * FROM bot_events WHERE bot_id=? AND kind IN ({CHAIN_KINDS}) AND {WORK_MATCH}=? ORDER BY seq DESC LIMIT 1",
        (bot_id, work_id),
    ).fetchone()
    previous_payload = json.loads(previous["payload"]) if previous else {}
    origin_id = work["origin_event_id"]
    hops = previous_payload.get("hop_count")
    if hops is None:
        # Older versions retained every accepted timer, including fired or cancelled ones.
        # Count them without inventing past release times or market phases.
        hops = 1 + db.execute("SELECT COUNT(*) FROM bot_triggers WHERE work_id=?", (work_id,)).fetchone()[0]
    root_id = previous_payload.get("root_event_id", origin_id)
    due = wake_at.astimezone(timezone.utc).isoformat()
    payload = {
        "work_id": work_id, "work_revision": work["revision"],
        "root_event_id": root_id, "parent_event_id": previous["id"] if previous else origin_id,
        "hop_count": hops + 1, "scheduled_for": due,
    }
    withdraw_timers(db, work_id)
    if payload["hop_count"] > MAX_HOPS:
        service._event(db, bot_id, "cascade_stopped", f"cascade-stopped:{work_id}", payload, state="consumed", created_at=stamp)
        return False
    event_id = service._event(db, bot_id, "work_wakeup", f"wakeup:{run_id}", payload, state="scheduled", created_at=stamp)
    trigger = Trigger(kind="once", at=wake_at)
    db.execute("INSERT INTO bot_triggers VALUES(?,?,?,?,?,?,?,?,?)",
               (event_id, bot_id, None, work_id, trigger.model_dump_json(), due, 1, None, stamp))
    return True


def release(service, db, trigger, stamp):
    from trade_compass_agent.bots.observations import _market_phase
    from trade_compass_agent.bots.store import encode

    work = service._owned(db, "bot_work_items", trigger["bot_id"], trigger["work_id"])
    event = db.execute("SELECT state,payload FROM bot_events WHERE id=? AND kind='work_wakeup'", (trigger["id"],)).fetchone()
    payload = json.loads(event["payload"]) if event else None
    released = (
        work["state"] == "waiting_source" and not stopped(db, work)
        and (event is None or (event["state"] == "scheduled" and payload["work_revision"] == work["revision"]))
    )
    if event is None or event["state"] != "scheduled":
        if released:
            db.execute("UPDATE bot_work_items SET state='queued',updated_at=? WHERE id=?", (stamp, work["id"]))
        return
    db.execute("UPDATE bot_events SET state=? WHERE id=?", ("consumed" if released else "withdrawn", trigger["id"]))
    if released:
        # Each released follow-up needs its own evidence and checkpoint budget.
        work.update(revision=work["revision"] + 1, continuation_count=0, state="queued", updated_at=stamp)
        db.execute("UPDATE bot_work_items SET state='queued',revision=?,continuation_count=0,updated_at=? WHERE id=?",
                   (work["revision"], stamp, work["id"]))
        db.execute("INSERT INTO bot_work_revisions VALUES(?,?,?,?)", (work["id"], work["revision"], encode(work), stamp))
        local = datetime.fromisoformat(stamp).astimezone(SHANGHAI)
        service._event(db, work["bot_id"], "work_wakeup_released", f"wake-released:{trigger['id']}", {
            "work_id": work["id"], "root_event_id": payload["root_event_id"], "parent_event_id": trigger["id"],
            "work_revision": work["revision"], "hop_count": payload["hop_count"], "scheduled_for": payload["scheduled_for"],
            "actual_wake_at": stamp, "market_phase": _market_phase(local),
        }, state="consumed", created_at=stamp)


def delayed_followup(db, work, stamp):
    from trade_compass_agent.bots.observations import _market_phase

    event = db.execute(
        f"SELECT payload FROM bot_events WHERE bot_id=? AND kind='work_wakeup_released' AND {WORK_MATCH}=? "
        "AND json_extract(payload,'$.work_revision')=? ORDER BY seq DESC LIMIT 1",
        (work["bot_id"], work["id"], work["revision"]),
    ).fetchone()
    if not event:
        return None
    due = json.loads(event["payload"])["scheduled_for"]
    actual = datetime.fromisoformat(stamp)
    if actual - datetime.fromisoformat(due) <= LATE_AFTER:
        return None
    return {"scheduled_for": due, "actual_wake_at": stamp, "market_phase": _market_phase(actual.astimezone(SHANGHAI))}


def publication_destination(service, claim):
    """Keep the initial execution time when tool batches or review start later."""
    if not (followup := claim.get("delayed_followup")):
        return None
    with service.connect() as db:
        row = db.execute(
            "SELECT MIN(j.started_at) FROM bot_runs r JOIN job_runs j ON j.id=r.run_id "
            "WHERE r.bot_id=? AND r.work_id=? AND r.work_revision=? AND r.purpose='work'",
            (claim["bot"]["id"], claim["work"]["id"], claim["work"]["revision"]),
        ).fetchone()
    if not row[0]:
        return None
    scheduled = datetime.fromisoformat(followup["scheduled_for"])
    started = datetime.fromisoformat(row[0])
    if started - scheduled <= LATE_AFTER:
        return None
    from trade_compass_agent.bots.observations import _market_phase
    from trade_compass_agent.runtime.report_coverage import FollowupDestination

    return FollowupDestination(bot_id=claim["bot"]["id"], work_id=claim["work"]["id"],
                               scheduled_for=scheduled, started_at=started,
                               market_phase=_market_phase(started.astimezone(SHANGHAI)))


def replay(service, bot_id, work_id, *, db=None, runs=()):
    with (service.connect() if db is None else nullcontext(db)) as db:
        service._bot(db, bot_id)
        work = service._owned(db, "bot_work_items", bot_id, work_id)
        rows = db.execute(
            f"SELECT id,kind,state,payload,created_at FROM bot_events WHERE bot_id=? AND {WORK_MATCH}=? "
            f"AND kind IN ({CHAIN_KINDS},'work_wakeup_released') ORDER BY seq", (bot_id, work_id),
        ).fetchall()
        chain = [dict(row) for row in rows]
        for event in chain:
            payload = json.loads(event.pop("payload"))
            payload.pop("plan", None)
            event.update(payload)
        if work["origin_event_id"]:
            origin = db.execute("SELECT id,kind,state,created_at FROM bot_events WHERE id=? AND bot_id=?",
                                (work["origin_event_id"], bot_id)).fetchone()
            if origin:
                chain.insert(0, {**dict(origin), "hop_count": 0})
                for event in chain:
                    if event["kind"] == "work_plan" and "hop_count" not in event:
                        event.update(hop_count=1, parent_event_id=origin["id"], root_event_id=origin["id"])
    releases = {event["work_revision"]: event for event in chain
                if event["kind"] == "work_wakeup_released" and event.get("work_revision") is not None}
    if releases:
        from trade_compass_agent.bots.observations import _market_phase

        for run in runs:
            release = releases.get(run["work_revision"])
            if release is None or run["work_id"] != work_id or run["purpose"] != "work" or not run["started_at"]:
                continue
            try:
                started = datetime.fromisoformat(run["started_at"])
                queued = datetime.fromisoformat(release["actual_wake_at"])
            except (KeyError, TypeError, ValueError):
                continue
            if started.tzinfo is None or queued.tzinfo is None or started < queued:
                continue
            release.setdefault("executions", []).append({
                "run_id": run["run_id"], "started_at": run["started_at"],
                "market_phase": _market_phase(started.astimezone(SHANGHAI)),
            })
    return {"work_id": work_id, "title": work["title"], "causal_chain": chain, "hop_limit": MAX_HOPS}
