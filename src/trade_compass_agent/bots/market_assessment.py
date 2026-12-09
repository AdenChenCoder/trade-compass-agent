"""Joint execution for independently authorized observations of one security."""

from __future__ import annotations

import json
from datetime import datetime

from trade_compass_agent.bots import announcement_review, price_analysis
from trade_compass_agent.bots.announcement_review import PENDING, RUNNING
from trade_compass_agent.bots.observations import SHANGHAI, _market_phase
from trade_compass_agent.bots.store import BotError, encode, now
from trade_compass_agent.llm.providers import LLMExecutionCancelled

KIND = "market_assessment"
_SOURCES = {price_analysis.KIND: price_analysis, announcement_review.KIND: announcement_review}


def candidates(db, owner_id, stamp):
    limit = (datetime.fromisoformat(stamp) + announcement_review.MERGE_WINDOW).isoformat()
    return db.execute(
        "SELECT e.*,e.id AS event_id,NULL AS work_id,COALESCE(a.ready_at,json_extract(e.payload,'$.ready_at')) AS ready_at,"
        "json_extract(e.payload,'$.symbol') AS symbol,json_extract(e.payload,'$.expires_at') AS expiry,"
        "EXISTS(SELECT 1 FROM bot_runs r WHERE r.event_id=e.id) AS attempted "
        "FROM bot_events e JOIN bots b ON b.id=e.bot_id LEFT JOIN bot_announcement_reviews a ON a.id=e.id "
        "WHERE e.kind IN (?,?,?) AND e.state=? AND b.lifecycle='active' AND b.owner_id=? "
        "AND COALESCE(a.ready_at,json_extract(e.payload,'$.ready_at'))<=? "
        "AND json_extract(e.payload,'$.assessment_id') IS NULL ORDER BY ready_at,e.seq",
        (announcement_review.KIND, price_analysis.KIND, KIND, PENDING, owner_id, limit),
    ).fetchall()


def inputs(db, event, caps, stamp):
    if event["kind"] == price_analysis.KIND:
        if not caps["market_data"] or _market_phase(datetime.fromisoformat(stamp).astimezone(SHANGHAI)) != "trading":
            return {}
        states = price_analysis.decisions(db, event["id"], event["payload"]["expires_at"], stamp)
    else:
        if not all(caps[name] for name in ("portfolio_readonly", "web_research", "pdf_filing_evidence")):
            return {}
        states = announcement_review.decisions(db, event["id"])
    if any(item["state"] in {"waiting_ledger", "waiting_route"} for item in states.values()):
        return {}
    return {event_id: item for event_id, item in states.items() if item["state"] == "eligible"}


def _event(row):
    return {**dict(row), "payload": json.loads(row["payload"])}


def children(db, event):
    return [_event(row) for row in db.execute(
        "SELECT * FROM bot_events WHERE bot_id=? AND id IN (SELECT value FROM json_each(?)) "
        "AND json_extract(payload,'$.assessment_id')=? ORDER BY kind DESC",
        (event["bot_id"], encode(event["payload"]["event_ids"]), event["id"]),
    )]


def _settle(db, child, stamp):
    if child["kind"] == price_analysis.KIND:
        price_analysis.settle_without_run(db, child["id"], child["payload"]["expires_at"], stamp)
    else:
        announcement_review.settle_without_run(db, child["id"])


def select(service, db, candidate, available, bot, stamp):
    """Return the run anchor and its scoped inputs after the budget check."""
    if candidate["ready_at"] > stamp or not bot["spec"]["autonomy_enabled"]:
        return None
    event = _event(candidate)
    caps = bot["spec"]["capabilities"]
    if event["kind"] == KIND:
        parts = []
        for child in children(db, event):
            if child["state"] != PENDING:
                continue
            if scoped := inputs(db, child, caps, stamp):
                parts.append((child, scoped))
            else:
                _settle(db, child, stamp)
        if not parts:
            pending = any(child["state"] == PENDING for child in children(db, event))
            if not pending:
                db.execute("UPDATE bot_events SET state='consumed' WHERE id=?", (event["id"],))
            return None
        return event, None, parts

    scoped = inputs(db, event, caps, stamp)
    if not scoped:
        _settle(db, event, stamp)
        return None
    if not candidate["attempted"]:
        ready = datetime.fromisoformat(candidate["ready_at"])
        for match in available:
            if (match["kind"] not in _SOURCES or match["kind"] == event["kind"] or match["attempted"]
                    or match["bot_id"] != event["bot_id"] or match["symbol"] != candidate["symbol"]
                    or abs(datetime.fromisoformat(match["ready_at"]) - ready) > announcement_review.MERGE_WINDOW):
                continue
            other = _event(match)
            # A previous candidate in this transaction can already have settled it.
            if not db.execute("SELECT 1 FROM bot_events WHERE id=? AND state=?", (other["id"], PENDING)).fetchone():
                continue
            other_scope = inputs(db, other, caps, stamp)
            if not other_scope:
                continue
            if match["ready_at"] > stamp:
                return None
            parts = sorted(((event, scoped), (other, other_scope)), key=lambda part: part[0]["kind"], reverse=True)
            ids = [child["id"] for child, _ in parts]
            parent_id = service._event(db, bot["id"], KIND, f"market-assessment:{':'.join(ids)}", {
                "event_ids": ids, "symbol": candidate["symbol"], "ready_at": max(candidate["ready_at"], match["ready_at"]),
                "taint": "external", "hop_count": 1,
            }, state=PENDING, created_at=stamp)
            for child, _ in parts:
                child["payload"]["assessment_id"] = parent_id
                db.execute("UPDATE bot_events SET payload=? WHERE id=?", (encode(child["payload"]), child["id"]))
            return _event(db.execute("SELECT * FROM bot_events WHERE id=?", (parent_id,)).fetchone()), None, parts
    return event, scoped, []


def reset_running(db, event_id, next_state):
    """Keep committed parts and recover only children interrupted with the parent."""
    db.execute(
        "UPDATE bot_events SET state=? WHERE state=? AND json_extract(payload,'$.assessment_id')=?",
        (next_state, RUNNING, event_id),
    )
    if next_state == "failed":
        db.execute(
            "UPDATE bot_events SET state='failed' WHERE state=? AND json_extract(payload,'$.assessment_id')=?",
            (PENDING, event_id),
        )


def valid_part(db, claim, parent_id, caps, stamp):
    event = claim["event"]
    row = db.execute(
        "SELECT state FROM bot_events WHERE id=? AND bot_id=? AND json_extract(payload,'$.assessment_id')=?",
        (event["id"], claim["bot"]["id"], parent_id),
    ).fetchone()
    return bool(row and row["state"] == RUNNING and inputs(db, event, caps, stamp) == claim["assessment_events"])


def assess(service, claim, config, cancelled, model):
    incomplete = False
    for event, scoped in claim["assessment_parts"]:
        part = {**claim, "event": event, "assessment_events": scoped, "assessment_parent": claim["event"]["id"]}

        def part_cancelled():
            return cancelled() or not service.valid(part)

        try:
            if not part_cancelled():
                gap = _SOURCES[event["kind"]].assess(service, part, config, part_cancelled, model)
                incomplete = incomplete or gap
        except (BotError, LLMExecutionCancelled) as exc:
            holding_changed = isinstance(exc, BotError) and exc.code == "stale_holding"
            if cancelled() or (not holding_changed and service.valid(part)):
                raise
        if cancelled():
            raise LLMExecutionCancelled()

    stamp = now()
    with service.connect(write=True) as db:
        if not service._valid(db, claim):
            raise BotError("stale_run", "研判执行状态已改变")
        event_id = claim["event"]["id"]
        run = db.execute("SELECT * FROM bot_runs WHERE run_id=?", (claim["run_id"],)).fetchone()
        interrupted = [child for child in children(db, claim["event"]) if child["state"] == RUNNING]
        if interrupted:
            reset_running(db, event_id, PENDING)
            for child in interrupted:
                _settle(db, child, stamp)
            remaining = [child for child in children(db, claim["event"]) if child["state"] == PENDING]
            if remaining and not service._retry_state(db, run):
                reset_running(db, event_id, "failed")
        parts = children(db, claim["event"])
        incomplete = incomplete or bool(interrupted) or any(child["state"] in {PENDING, "failed"} for child in parts)
        retry = any(child["state"] == PENDING for child in parts)
        db.execute("UPDATE bot_events SET state=? WHERE id=?", (PENDING if retry else "consumed", event_id))
        db.execute("UPDATE job_runs SET status=?,finished_at=?,message=? WHERE id=?", (
            "degraded" if incomplete else "completed", stamp,
            "同标的部分事件未完成研判" if incomplete else "同标的事件研判已记录", claim["run_id"],
        ))
        db.execute("UPDATE bot_runs SET publication_state='published',checkpoint=? WHERE run_id=?",
                   (encode({"assessment_id": event_id, "retry": retry}), claim["run_id"]))
