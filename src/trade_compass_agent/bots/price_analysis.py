"""Versioned authority and read-only analysis for verified price observations."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from trade_compass_agent.bots.announcement_review import PENDING, RUNNING
from trade_compass_agent.bots.models import PriceAnalysisApproval, PriceTrigger
from trade_compass_agent.bots.observations import (
    CLOSE, REPLAY_DAYS, SHANGHAI, _alertable, _observing, _review, price_observed_after_approval,
)
from trade_compass_agent.bots.store import BotError, encode, now
from trade_compass_agent.bots.work_events import MAX_BATCH_EVENTS, MERGE_WINDOW
from trade_compass_agent.llm.providers import check_execution_active
from trade_compass_agent.ops.watch_plans import WatchCondition, evaluate_condition
from trade_compass_agent.runtime.market_stack import MarketStack
from trade_compass_agent.runtime.tools.portfolio import read_verified_minute_bar

KIND = "price_analysis"
_FOCUS = {
    "repeat_quote": "观察下一笔有效分钟报价，核对价格能否保持在阈值同侧。",
    "check_crossing": "继续观察同一阈值是否再次被跨越。单次分钟报价不足以确认趋势。",
}


def _grant(db, responsibility_id, spec):
    return db.execute("SELECT attention_id,granted_at FROM bot_price_analysis_grants "
                      "WHERE responsibility_id=? AND spec=? AND revoked_at IS NULL", (responsibility_id, spec)).fetchone()


def _generation(db, responsibility_id):
    return db.execute("SELECT COUNT(*) + COUNT(revoked_at) FROM bot_price_analysis_grants WHERE responsibility_id=?",
                      (responsibility_id,)).fetchone()[0]


def change(service, bot_id, responsibility_id, request):
    stamp = now()
    at = datetime.fromisoformat(stamp)
    command = {"op": "price_analysis", "bot": bot_id, "responsibility_id": responsibility_id,
               **request.model_dump(mode="json")}
    with service.connect(write=True) as db:
        bot = service._bot(db, bot_id)
        previous = service._command(db, request.request_id, command)
        if previous is not None:
            return previous
        row, spec = _alertable(service, db, bot, responsibility_id, request.expected_revision)
        generation = _generation(db, responsibility_id)
        if generation != request.expected_generation:
            raise BotError("analysis_scope_changed", "研判授权已有变化，请刷新观察回放")
        current = _grant(db, responsibility_id, row["spec"])
        if request.action == "revoke":
            if current is None:
                raise BotError("analysis_not_enabled", "这项观察尚未开启价格研判")
            db.execute("UPDATE bot_price_analysis_grants SET revoked_at=? WHERE attention_id=?",
                       (stamp, current["attention_id"]))
            service._event(db, bot_id, "price_analysis_revoked", request.request_id,
                           {"responsibility_id": responsibility_id, "approval_id": current["attention_id"]}, state="consumed")
            return service._remember(db, request.request_id, command, {"state": "observing", "revision": row["revision"], "generation": generation + 1})
        review, eligible = _review(db, row, at)
        if current or not _observing(bot):
            raise BotError("analysis_unavailable", "请检查主动跟进、行情权限和当前研判状态")
        if at < eligible or not review["valid_records"]:
            raise BotError("observation_review_required", "需要观察满七天，并有可回放的有效行情记录")
        proposal = PriceAnalysisApproval(
            responsibility_id=responsibility_id, responsibility_revision=row["revision"], bot_revision=bot["revision"],
            condition=spec.trigger, objective=spec.objective, generation=generation, **review,
        )
        title = "确认开启价格研判"
        attention_id, suppressed, created = service._insert_attention(
            db, bot, work_id=None, run_id=None, kind="responsibility",
            request_id=request.request_id,
            dedupe_key=f"price-analysis:{responsibility_id}:{row['revision']}:{bot['revision']}:{generation}", title=title,
            question="同意后，将在交易时段核对新命中后的行情，结果记入观察回放。已有工作的订阅优先。研判使用当前 Bot 的每日处理额度。", choices=[],
            payload_dict=proposal.model_dump(mode="json"), symbol=spec.trigger.symbol, responsibility_id=responsibility_id,
            expires_at=(at + timedelta(days=REPLAY_DAYS)).isoformat(),
        )
        if created:
            service._publish(db, bot, f"price-analysis-permission:{attention_id}", "assistant", title, attention_id=attention_id)
        result = service._remember(db, request.request_id, command,
                                   {"state": "suppressed" if suppressed else "awaiting_approval", "attention_id": attention_id})
    service.flush_outbox()
    return result


def approve(service, db, bot, attention_id, payload):
    proposal = PriceAnalysisApproval.model_validate(payload)
    row, spec = _alertable(service, db, bot, proposal.responsibility_id, proposal.responsibility_revision)
    service._revision(bot, proposal.bot_revision)
    stamp = now()
    at = datetime.fromisoformat(stamp)
    review, eligible = _review(db, row, at)
    if (not _observing(bot) or spec.trigger != proposal.condition or spec.objective != proposal.objective
            or _generation(db, row["id"]) != proposal.generation or _grant(db, row["id"], row["spec"])):
        raise BotError("analysis_scope_changed", "观察条件、权限或研判状态已有变化，请重新查看回放")
    if at < eligible or not review["valid_records"]:
        raise BotError("observation_review_required", "请查看近期的有效观察后再开启研判")
    db.execute("UPDATE bot_price_analysis_grants SET revoked_at=? WHERE responsibility_id=? AND spec<>? AND revoked_at IS NULL",
               (stamp, row["id"], row["spec"]))
    db.execute("INSERT INTO bot_price_analysis_grants VALUES(?,?,?,?,NULL)", (attention_id, row["id"], row["spec"], stamp))
    service._event(db, bot["id"], "price_analysis_granted", f"grant:{attention_id}", {
        "responsibility_id": row["id"], "responsibility_revision": row["revision"], "approval_id": attention_id,
    }, state="consumed")
    return {"responsibility_id": row["id"], "price_analysis": "enabled", "revision": row["revision"]}


def rule_status(db, row, bot, summary, eligible):
    enabled = _grant(db, row["id"], row["spec"]) is not None
    return {"enabled": enabled, "generation": _generation(db, row["id"]),
            "can_request": not enabled and eligible and summary["valid_records"] > 0 and _observing(bot)}


def enqueue(service, db, row, event_id, evidence, observed_at):
    grant = _grant(db, row["responsibility_id"], row["spec"])
    if not grant or not price_observed_after_approval(evidence, observed_at, grant["granted_at"]):
        return
    stamp = evidence["actual_wake_at"]
    local = datetime.fromisoformat(stamp).astimezone(SHANGHAI)
    expires = datetime.combine(local.date(), CLOSE, SHANGHAI).astimezone(timezone.utc).isoformat()
    ready = (datetime.fromisoformat(stamp) + MERGE_WINDOW).isoformat()
    symbol = evidence["condition"]["symbol"]
    batch = db.execute(
        "SELECT e.id FROM bot_events e WHERE e.bot_id=? AND e.kind=? AND e.state=? "
        "AND json_extract(e.payload,'$.symbol')=? AND json_extract(e.payload,'$.ready_at')>? "
        "AND json_extract(e.payload,'$.assessment_id') IS NULL "
        "AND json_extract(e.payload,'$.ready_at')<=? AND (SELECT COUNT(*) FROM bot_price_analysis_items i WHERE i.analysis_id=e.id)<? "
        "ORDER BY e.seq LIMIT 1", (row["bot_id"], KIND, PENDING, symbol, stamp, ready, MAX_BATCH_EVENTS),
    ).fetchone()
    analysis_id = batch["id"] if batch else service._event(db, row["bot_id"], KIND, f"price-analysis:{uuid4().hex}", {
        "symbol": symbol, "ready_at": ready, "expires_at": expires, "hop_count": 1,
    }, state=PENDING, created_at=stamp)
    db.execute("INSERT OR IGNORE INTO bot_price_analysis_items VALUES(?,?,?,'pending')", (event_id, analysis_id, grant["attention_id"]))


def decisions(db, analysis_id, expiry, stamp):
    rows = db.execute(
        """SELECT i.*, e.payload, r.state AS responsibility_state, r.spec=g.spec AS same_scope,
           g.revoked_at, g.granted_at, d.observed_at,
           EXISTS(SELECT 1 FROM bot_work_event_links l JOIN bot_work_event_batches x ON x.id=l.batch_id
             JOIN bot_responsibilities sub ON sub.id=x.responsibility_id WHERE l.event_id=e.id
             AND (x.state='analyzed' OR (x.state IN ('pending','attached') AND sub.state='active'))) AS routed,
           EXISTS(SELECT 1 FROM bot_work_subscriptions s JOIN bot_responsibilities sub ON sub.id=s.responsibility_id
             JOIN bot_work_items w ON w.id=s.work_id WHERE w.bot_id=e.bot_id AND sub.state='active'
             AND w.state NOT IN ('completed','cancelled') AND s.after_seq<e.seq
             AND (json_extract(sub.spec,'$.trigger.lab_id') IS NOT NULL OR EXISTS(
               SELECT 1 FROM json_each(sub.spec,'$.trigger.symbols') q WHERE q.value=json_extract(e.payload,'$.condition.symbol')))) AS pending_route
           FROM bot_price_analysis_items i JOIN bot_events e ON e.id=i.event_id
           LEFT JOIN bot_event_dispositions d ON d.event_id=e.id
           JOIN bot_price_analysis_grants g ON g.attention_id=i.approval_id
           JOIN bot_responsibilities r ON r.id=g.responsibility_id WHERE i.analysis_id=? ORDER BY e.seq""", (analysis_id,),
    )
    output = {}
    for row in rows:
        evidence = json.loads(row["payload"])
        if row["routed"]:
            state = "routed"
        elif (row["revoked_at"] or row["responsibility_state"] != "active" or not row["same_scope"]
              or not price_observed_after_approval(evidence, row["observed_at"], row["granted_at"])):
            state = "withdrawn"
        elif stamp >= expiry:
            state = "expired"
        else:
            state = "waiting_route" if row["pending_route"] else "eligible"
        output[row["event_id"]] = {"state": state, "evidence": evidence}
    return output


def settle_pending(db, owner_id, stamp):
    pending = db.execute(
        "SELECT e.id,json_extract(e.payload,'$.expires_at') AS expiry FROM bot_events e JOIN bots b ON b.id=e.bot_id "
        "WHERE e.kind=? AND e.state=? AND b.owner_id=? AND (json_extract(e.payload,'$.ready_at')<=? "
        "OR json_extract(e.payload,'$.expires_at')<=?) ORDER BY e.seq", (KIND, PENDING, owner_id, stamp, stamp),
    ).fetchall()
    for row in pending:
        settle_without_run(db, row["id"], row["expiry"], stamp)


def settle_without_run(db, analysis_id, expiry, stamp):
    states = decisions(db, analysis_id, expiry, stamp)
    if states and not any(item["state"] in {"eligible", "waiting_route"} for item in states.values()):
        _save_states(db, states)
        db.execute("UPDATE bot_events SET state='consumed' WHERE id=? AND state=?", (analysis_id, PENDING))


def _save_states(db, states):
    db.executemany("UPDATE bot_price_analysis_items SET state=? WHERE event_id=?",
                   [(item["state"], event_id) for event_id, item in states.items()])


def _later_quote(config, symbol, inputs):
    try:
        stack = MarketStack.from_config(config)
        current = read_verified_minute_bar(stack, symbol, market_now=lambda: datetime.fromisoformat(now()).astimezone(SHANGHAI).replace(tzinfo=None))
    except (OSError, ValueError, RuntimeError):
        return None
    quoted_at = current.timestamp.replace(tzinfo=current.timestamp.tzinfo or SHANGHAI).astimezone(SHANGHAI)
    if not current.source or any(
        quoted_at <= datetime.fromisoformat(item["price_as_of"])
        or bool(current.adjusted) != item.get("adjusted", False) for item in inputs
    ):
        return None
    results = {}
    for item in inputs:
        trigger = PriceTrigger.model_validate(item["condition"])
        results[item["event_id"]] = bool(evaluate_condition(WatchCondition(trigger.comparison, trigger.threshold), [current]).matched)
    return {"price": float(current.close), "at": quoted_at.isoformat(), "source": current.source, "qualifies": results}


def assess(service, claim, config, cancelled, model):
    event = claim["event"]
    symbol = event["payload"]["symbol"]
    inputs = [{"event_id": event_id, **item["evidence"]} for event_id, item in claim["assessment_events"].items()]
    check_execution_active()
    quote = _later_quote(config, symbol, inputs)
    check_execution_active()
    focus = None
    if quote:
        review = model(config, encode({"symbol": symbol, "conditions": [item["condition"] for item in inputs], "followup": quote}),
                       '以下是已取得的分钟报价和条件核对结果。选择一个后续观察重点，只输出 JSON 对象，'
                       '唯一字段 focus 的值为 repeat_quote（关注报价连续性）或 check_crossing（关注重新跨过阈值）。'
                       '不能推断市场原因、给出交易建议或提交订单。', cancelled)
        if not isinstance(review, dict) or set(review) != {"focus"} or not isinstance(review["focus"], str) or review["focus"] not in _FOCUS:
            raise BotError("invalid_price_analysis", "价格研判没有形成有效的复核建议")
        focus = review["focus"]
    return finish(service, claim, quote, focus)


def finish(service, claim, quote, focus):
    stamp = now()
    event = claim["event"]
    with service.connect(write=True) as db:
        if not service._valid(db, claim):
            raise BotError("stale_price_analysis", "价格研判授权或执行时段已改变")
        states = decisions(db, event["id"], event["payload"]["expires_at"], stamp)
        outcome = "analyzed" if quote else "quote_gap"
        run = db.execute("SELECT * FROM bot_runs WHERE run_id=?", (claim["run_id"],)).fetchone()
        retry = not quote and service._retry_state(db, run)
        for event_id, item in states.items():
            if event_id in claim["assessment_events"]:
                item["state"] = "pending" if retry else outcome
                if quote:
                    db.execute("UPDATE bot_event_dispositions SET analyzed_at=? WHERE event_id=?", (stamp, event_id))
        _save_states(db, states)
        payload = {**event["payload"], "result": {"run_id": claim["run_id"], "quote": quote, "focus": _FOCUS.get(focus),
                                                  "outcome": outcome, "retry_pending": bool(retry)}}
        db.execute("UPDATE bot_events SET state=?,payload=? WHERE id=? AND state=?",
                   (PENDING if retry else "consumed", encode(payload), event["id"], RUNNING))
        if claim.get("assessment_parent"):
            return quote is None
        text = "价格研判已记录" if quote else "暂未取得命中后的有效分钟报价"
        db.execute("UPDATE job_runs SET status=?,finished_at=?,message=? WHERE id=?",
                   ("completed" if quote else "degraded", stamp, text, claim["run_id"]))
        db.execute("UPDATE bot_runs SET publication_state='published',checkpoint=? WHERE run_id=?",
                   (encode({"analysis_id": event["id"], "retry": bool(retry)}), claim["run_id"]))


def attach_replay(db, bot_id, records):
    rows = db.execute(
        "SELECT i.*,a.state AS batch_state,a.payload,g.granted_at FROM bot_price_analysis_items i "
        "JOIN bot_events a ON a.id=i.analysis_id JOIN bot_price_analysis_grants g ON g.attention_id=i.approval_id "
        "WHERE a.bot_id=? AND i.event_id IN (SELECT value FROM json_each(?))", (bot_id, encode([r["event_id"] for r in records])),
    ).fetchall()
    by_id = {row["event_id"]: row for row in rows}
    for record in records:
        row = by_id.get(record["event_id"])
        if row is None:
            continue
        result = json.loads(row["payload"]).get("result", {})
        state = ({RUNNING: "running", "failed": "failed"}.get(row["batch_state"], "pending")
                 if row["state"] == "pending" else row["state"])
        if state == "pending" and result.get("retry_pending"):
            state = "quote_gap"
        scoped = {"id": row["analysis_id"], "approval_id": row["approval_id"], "state": state}
        if state == "withdrawn" and not price_observed_after_approval(
            record["evidence"], record["observed_at"], row["granted_at"],
        ):
            scoped["reason"] = "quote_outside_approval"
        if state in {"analyzed", "quote_gap", "pending", "running"} and result:
            scoped.update(run_id=result["run_id"], retry_pending=result["retry_pending"], focus=result["focus"])
            if quote := result["quote"]:
                scoped["quote"] = {"price": quote["price"], "at": quote["at"], "source": quote["source"],
                                   "qualifies": quote["qualifies"][row["event_id"]]}
        record["price_analysis"] = scoped
