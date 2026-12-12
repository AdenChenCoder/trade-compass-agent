"""Read-only, identity-bound risk observations over the main paper ledger."""
from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math

from trade_compass_agent.bots.models import AccountDrawdownTrigger, HoldingStopTrigger, ResponsibilitySpec, RiskAlertApproval, RiskTrigger
from trade_compass_agent.bots.observations import (
    REPLAY_DAYS, SHANGHAI, _market_phase, _next_check, _review, missed_observation_intervals,
    price_observed_after_approval, record_observation,
)
from trade_compass_agent.bots.store import BotError, digest, encode
from trade_compass_agent.config import load_app_config
from trade_compass_agent.portfolio import JsonPaperPortfolio
from trade_compass_agent.portfolio.trading_policy import TradeRejected, portfolio_transaction, require_single_account
from trade_compass_agent.runtime.market_stack import MarketStack
from trade_compass_agent.runtime.tools.portfolio import _validate_quote_time, read_verified_minute_bar

KINDS = {"account_drawdown", "holding_stop"}
_ACTIVE = """
FROM bot_risk_observers o JOIN bot_responsibilities r ON r.id=o.responsibility_id
JOIN bots b ON b.id=r.bot_id
WHERE r.state='active' AND b.lifecycle='active' AND b.owner_id=?
AND json_extract(b.spec,'$.autonomy_enabled')=1
AND json_extract(b.spec,'$.capabilities.portfolio_readonly')=1
AND json_extract(b.spec,'$.capabilities.market_data')=1
"""
_LEDGER_ERRORS = (OSError, ValueError, KeyError, TypeError, ArithmeticError)


def bind_account(service, trigger):
    try:
        account = require_single_account(service.data_dir, trigger.account, initialize=False)
    except _LEDGER_ERRORS as exc:
        raise BotError("risk_account_unavailable", "请先在模拟持仓页确认要观察的账户", 422) from exc
    return {"account_id": account.id, "account_name": account.name, "account_opened_at": account.created_at}


def _same_account(left, right):
    return (left["account_id"], left["account_opened_at"]) == (right["account_id"], right["account_opened_at"])


def supersede_changed_account_drafts(db, bot_id, trigger, identity, stamp):
    db.execute(
        "UPDATE bot_attentions SET state='superseded',revision=revision+1,updated_at=? WHERE bot_id=? AND state='open' "
        "AND kind='responsibility' AND json_extract(payload,'$.trigger.account')=? AND json_type(payload,'$.risk_scope')='object' "
        "AND (json_extract(payload,'$.risk_scope.account_id')<>? OR json_extract(payload,'$.risk_scope.account_opened_at')<>?)",
        (stamp, bot_id, trigger.account.value, identity["account_id"], identity["account_opened_at"]),
    )


def register(service, db, bot, responsibility_id, trigger, scope, stamp):
    caps = bot["spec"]["capabilities"]
    if not (caps["market_data"] and caps["portfolio_readonly"]):
        raise BotError("risk_scope_unavailable", "启用行情和模拟持仓只读权限后可以观察账户风险", 422)
    identity = bind_account(service, trigger)
    if scope is None or not _same_account(identity, scope):
        raise BotError("risk_account_changed", "模拟账户已变化，请重新交办观察", 409)
    db.execute("INSERT INTO bot_risk_observers(responsibility_id,account_id,account_name,account_opened_at,next_due_at) VALUES(?,?,?,?,?)",
               (responsibility_id, identity["account_id"], identity["account_name"], identity["account_opened_at"], stamp))


def _inputs(service, path, config, trigger, identity):
    try:
        account = require_single_account(service.data_dir, trigger.account, initialize=False)
    except _LEDGER_ERRORS:
        return {"error": "risk_account_unavailable"}
    if (account.id, account.created_at) != (identity["account_id"], identity["account_opened_at"]):
        return {"error": "risk_account_changed"}
    try:
        portfolio = JsonPaperPortfolio(path, costs=config.trading_costs)
        trades = [trade for trade in portfolio.trades if trade.account == trigger.account]
        quantities = {}
        for trade in sorted(trades, key=lambda trade: trade.timestamp):
            if trade.side not in {"buy", "sell"} or trade.quantity <= 0 or not math.isfinite(trade.price) or trade.price <= 0:
                return {"error": "risk_ledger_unavailable"}
            quantities[trade.symbol] = quantities.get(trade.symbol, 0) + (trade.quantity if trade.side == "buy" else -trade.quantity)
            if quantities[trade.symbol] < 0:
                return {"error": "risk_ledger_unavailable"}
        positions = [(p.symbol, p.quantity) for p in portfolio.positions() if p.account == trigger.account
                     and (not isinstance(trigger, HoldingStopTrigger) or p.symbol == trigger.symbol)]
        if isinstance(trigger, AccountDrawdownTrigger):
            if not math.isfinite(account.capital) or account.capital < 0:
                return {"error": "risk_capital_unavailable"}
            cash = portfolio.cash_balance(trigger.account, account.capital)
            basis = digest({"capital": account.capital, "fees": asdict(config.trading_costs)})
        else:
            cash, basis = None, None
        return {"positions": sorted(positions), "trade_count": len(trades), "capital": account.capital if basis else None,
                "cash": cash, "basis": basis}
    except _LEDGER_ERRORS:
        return {"error": "risk_ledger_unavailable"}


def _valuation(trigger, inputs, marks, state, stamp):
    if isinstance(trigger, HoldingStopTrigger):
        mark = marks[0]
        matched = mark["price"] <= trigger.stop_price
        return matched, {"price": mark["price"], "price_as_of": mark["price_as_of"], "source": mark["source"]}
    equity = float(round(Decimal(str(inputs["cash"])) + sum(Decimal(str(item["price"])) * item["quantity"] for item in marks), 2))
    peak = state.get("peak", 0) if state.get("basis") == inputs["basis"] else 0
    if not math.isfinite(equity) or (equity <= 0 and peak <= 0):
        return None, {"reason": "risk_equity_unavailable"}
    if equity > peak:
        peak = equity
        state["peak_as_of"] = stamp
    state["peak"], state["basis"] = peak, inputs["basis"]
    peak_value = Decimal(str(peak))
    drawdown = (peak_value - Decimal(str(equity))) / peak_value * 100
    return drawdown >= Decimal(str(trigger.threshold_pct)), {
        "equity": equity, "available_cash": inputs["cash"], "peak_equity": peak, "peak_as_of": state["peak_as_of"],
        "drawdown_pct": float(round(drawdown, 8)), "capital": inputs["capital"],
    }


def maintain_risk_observers(service, *, config=None):
    at = datetime.now(timezone.utc)
    stamp = at.isoformat()
    with service.connect() as db:
        rows = db.execute("SELECT o.*,r.spec,r.revision,r.bot_id,b.revision AS bot_revision " + _ACTIVE
                          + "AND o.next_due_at<=? ORDER BY o.next_due_at,r.id LIMIT 10", (service.owner_id, stamp)).fetchall()
    if not rows:
        return
    cfg = config or load_app_config()
    if cfg.data_dir.resolve() != service.data_dir.resolve():
        cfg = replace(cfg, data_dir=service.data_dir, memory_dir=service.memory_dir)
    path = service.data_dir / "paper_trades.jsonl"
    local = at.astimezone(SHANGHAI)
    phase = _market_phase(local)
    stack, quotes = None, {}
    for row in rows:
        spec = ResponsibilitySpec.model_validate_json(row["spec"])
        inputs, marks, reason = None, [], None
        if phase == "trading":
            with portfolio_transaction(path):
                inputs = _inputs(service, path, cfg, spec.trigger, row)
            reason = inputs.get("error")
            for symbol, qty in inputs.get("positions", []):
                if symbol not in quotes:
                    try:
                        stack = stack or MarketStack.from_config(cfg)
                        bar = read_verified_minute_bar(stack, symbol, market_now=lambda: datetime.now(SHANGHAI).replace(tzinfo=None))
                        when = bar.timestamp.astimezone(SHANGHAI) if bar.timestamp.tzinfo else bar.timestamp.replace(tzinfo=SHANGHAI)
                        source = bar.source or getattr(stack.provider, "last_resolved_provider", None) or getattr(stack.provider, "name", None)
                        quotes[symbol] = {"symbol": symbol, "price": float(bar.close), "source": source, "price_as_of": when.isoformat()} if source else {"reason": "quote_unavailable"}
                    except TradeRejected as exc:
                        quotes[symbol] = {"reason": exc.payload["code"]}
                    except Exception:
                        quotes[symbol] = {"reason": "quote_unavailable"}
                mark = quotes[symbol]
                if mark.get("reason"):
                    reason = mark["reason"]
                    break
                marks.append({**mark, "quantity": qty})
        with portfolio_transaction(path), service.connect(write=True) as db:
            current = db.execute("SELECT 1 " + _ACTIVE + "AND r.id=? AND o.next_due_at=? AND r.revision=? AND b.revision=?",
                                 (service.owner_id, row["responsibility_id"], row["next_due_at"], row["revision"], row["bot_revision"])).fetchone()
            if not current:
                continue
            checked = datetime.now(timezone.utc)
            if inputs is not None and not reason and inputs != _inputs(service, path, cfg, spec.trigger, row):
                reason = "risk_ledger_changed"
            if marks and not reason:
                try:
                    for mark in marks:
                        _validate_quote_time(datetime.fromisoformat(mark["price_as_of"]), checked.astimezone(SHANGHAI).replace(tzinfo=None))
                except TradeRejected as exc:
                    reason = exc.payload["code"]
            _commit(service, db, row, spec, inputs, marks, reason, checked)


def _commit(service, db, row, spec, inputs, marks, reason, at):
    trigger = spec.trigger
    stamp = at.isoformat()
    local = at.astimezone(SHANGHAI)
    phase = _market_phase(local)
    state = json.loads(row["checkpoint"] or "{}")
    evidence = {"condition": trigger.model_dump(mode="json"), "objective": spec.objective,
                "market_phase": phase, "scheduled_for": row["next_due_at"], "actual_wake_at": stamp,
                "account_name": row["account_name"], "account_id": row["account_id"], "account_opened_at": row["account_opened_at"], "mode": "observe"}
    intervals = missed_observation_intervals(db, row, at, portfolio_required=True)
    if intervals:
        _record(service, db, row, "observation_gap", {**evidence, "reason": "missed_check", "gap_intervals": intervals}, observed_at=None)

    outcome, observed_at, grant = "market_closed", None, None
    previous_peak = state.get("peak")
    if phase == "trading" and inputs is not None:
        if inputs.get("trade_count", 0) < state.get("trade_count", 0) and not reason:
            reason = "risk_ledger_changed"
        if reason:
            outcome = "observation_gap"
            evidence["reason"] = reason
        elif isinstance(trigger, HoldingStopTrigger) and not inputs["positions"]:
            outcome = "risk_no_position"
            state["matched"] = False
            state["trade_count"] = inputs["trade_count"]
        else:
            old_basis = state.get("basis")
            try:
                matched, valuation = _valuation(trigger, inputs, marks, state, stamp)
            except ArithmeticError:
                matched, valuation = None, {"reason": "risk_equity_unavailable"}
            if matched is None:
                outcome = "observation_gap"
                evidence.update(valuation)
            else:
                evidence.update(valuation, marks=marks, trade_count=inputs["trade_count"])
                observed_at = stamp
                outcome = "not_matched"
                if isinstance(trigger, AccountDrawdownTrigger) and old_basis != state["basis"]:
                    outcome = "risk_rebased" if old_basis else "risk_baseline"
                elif matched:
                    outcome = "still_matched" if state.get("matched") else "would_notify"
                state.update(matched=matched, trade_count=inputs["trade_count"])
                if outcome == "would_notify":
                    approval = _grant(db, row["responsibility_id"], row["revision"])
                    if approval and _quote_authorized(approval, evidence, observed_at):
                        grant = approval["attention_id"]
    elif reason == "market_closed":
        evidence["reason"] = "market_closed"

    mode = outcome
    if outcome in {"risk_baseline", "risk_rebased"}:
        mode = "not_matched"
    elif outcome in {"would_notify", "still_matched"}:
        mode = "matched"
    bucket = f"{local.date()}:{mode}:{evidence.get('reason', phase)}"
    if state.get("last_bucket") != bucket or intervals or previous_peak != state.get("peak") or outcome in {"risk_baseline", "risk_rebased"}:
        if grant:
            outcome = "alert_queued"
            evidence.update(mode="alert", approval_id=grant)
        event = _record(service, db, row, outcome, evidence, observed_at=observed_at)
        if grant:
            _stage(service, db, row, event, evidence)
    state["last_bucket"] = bucket
    db.execute("UPDATE bot_risk_observers SET checkpoint=?,next_due_at=? WHERE responsibility_id=?",
               (encode(state), _next_check(local, phase), row["responsibility_id"]))


def _record(service, db, row, outcome, evidence, *, observed_at):
    key = f"risk:{row['responsibility_id']}:{row['next_due_at']}:{evidence.get('reason', outcome)}"
    return record_observation(service, db, row, "risk_observation", key, outcome, evidence, observed_at=observed_at)


def _grant(db, rid, revision):
    return db.execute(
        "SELECT g.attention_id,json_extract(a.resolution,'$.resolved_at') AS granted_at FROM bot_risk_alert_grants g "
        "JOIN bot_attentions a ON a.id=g.attention_id WHERE g.responsibility_id=? AND g.responsibility_revision=?",
        (rid, revision),
    ).fetchone()


def _quote_authorized(approval, evidence, observed_at):
    if evidence["condition"]["kind"] != "holding_stop":
        return True
    granted_at = approval["granted_at"]
    return bool(granted_at and price_observed_after_approval(evidence, observed_at, granted_at))


def _alert_scope(service, db, bot, rid, revision):
    row = service._owned(db, "bot_responsibilities", bot["id"], rid)
    service._revision(row, revision)
    spec = ResponsibilitySpec.model_validate_json(row["spec"])
    linked = db.execute("SELECT account_id,account_name,account_opened_at FROM bot_risk_observers WHERE responsibility_id=?", (rid,)).fetchone()
    caps = bot["spec"]["capabilities"]
    if not linked or row["state"] != "active" or not isinstance(spec.trigger, RiskTrigger):
        raise BotError("inactive_risk_observation", "只有有效的账户风控观察可以管理提醒")
    return row, spec, linked, (bot["lifecycle"] == "active" and bot["spec"]["autonomy_enabled"]
                               and caps["portfolio_readonly"] and caps["market_data"])


def change_alerts(service, bot_id, responsibility_id, request):
    at = datetime.now(timezone.utc)
    command = {"op": "risk_alerts", "bot": bot_id, "responsibility_id": responsibility_id, **request.model_dump(mode="json")}
    with service.connect(write=True) as db:
        bot = service._bot(db, bot_id)
        previous = service._command(db, request.request_id, command)
        if previous is not None:
            return previous
        row, spec, linked, observing = _alert_scope(service, db, bot, responsibility_id, request.expected_revision)
        grant = _grant(db, responsibility_id, row["revision"])
        if request.action == "revoke":
            if not grant:
                raise BotError("alerts_not_enabled", "这项观察尚未开启提醒")
            revision = row["revision"] + 1
            db.execute("UPDATE bot_responsibilities SET revision=? WHERE id=?", (revision, responsibility_id))
            service._event(db, bot_id, "risk_alert_revoked", request.request_id, {"responsibility_id": responsibility_id, "revision": revision}, state="consumed")
            return service._remember(db, request.request_id, command, {"state": "observing", "revision": revision})
        review, eligible = _review(db, row, at)
        if grant or not observing:
            raise BotError("alerts_unavailable", "请检查当前观察权限和提醒状态")
        if at < eligible or not review["valid_records"] or not _same_account(bind_account(service, spec.trigger), linked):
            raise BotError("observation_review_required", "需要观察满七天，并有该模拟账户的有效观察记录")
        proposal = RiskAlertApproval(responsibility_id=responsibility_id, responsibility_revision=row["revision"], bot_revision=bot["revision"],
                                     condition=spec.trigger, objective=spec.objective, account_name=linked["account_name"], **review)
        title = "确认开启账户风控提醒"
        attention_id, suppressed, created = service._insert_attention(
            db, bot, work_id=None, run_id=None, kind="responsibility", dedupe_key=f"risk-alert:{row['id']}:{row['revision']}:{bot['revision']}",
            request_id=request.request_id,
            title=title, question="确认后，今后新命中的风控条件将在这个对话里提醒。", choices=[],
            payload_dict=proposal.model_dump(mode="json"), responsibility_id=responsibility_id, expires_at=(at + timedelta(days=REPLAY_DAYS)).isoformat(),
        )
        if created:
            service._publish(db, bot, f"risk-permission:{attention_id}", "assistant", title, attention_id=attention_id)
        result = service._remember(db, request.request_id, command, {"state": "suppressed" if suppressed else "awaiting_approval", "attention_id": attention_id})
    service.flush_outbox()
    return result


def approve_alerts(service, db, bot, attention_id, payload):
    proposal = RiskAlertApproval.model_validate(payload)
    row, spec, linked, observing = _alert_scope(service, db, bot, proposal.responsibility_id, proposal.responsibility_revision)
    service._revision(bot, proposal.bot_revision)
    at = datetime.now(timezone.utc)
    review, eligible = _review(db, row, at)
    if not observing or spec.trigger != proposal.condition or not _same_account(bind_account(service, spec.trigger), linked):
        raise BotError("alerts_scope_changed", "观察账户或权限已有变化，请重新查看回放")
    if at < eligible or not review["valid_records"]:
        raise BotError("observation_review_required", "需要观察满七天，并有有效观察记录")
    revision = row["revision"] + 1
    db.execute("UPDATE bot_responsibilities SET revision=? WHERE id=?", (revision, row["id"]))
    db.execute("INSERT INTO bot_risk_alert_grants VALUES(?,?,?)", (row["id"], revision, attention_id))
    service._event(db, bot["id"], "risk_alert_granted", f"grant:{attention_id}", {"responsibility_id": row["id"], "revision": revision}, state="consumed")
    return {"responsibility_id": row["id"], "risk_alerts": "enabled", "revision": revision}


def rules(db, bot, at):
    caps = bot["spec"]["capabilities"]
    observing = bot["lifecycle"] == "active" and bot["spec"]["autonomy_enabled"] and caps["portfolio_readonly"] and caps["market_data"]
    for row in db.execute("SELECT r.*,o.account_name,o.checkpoint FROM bot_responsibilities r JOIN bot_risk_observers o ON o.responsibility_id=r.id "
                          "WHERE r.bot_id=? AND r.state='active' ORDER BY r.created_at DESC,r.id", (bot["id"],)):
        spec = json.loads(row["spec"])
        stats, eligible = _review(db, row, at)
        yield {"id": row["id"], "revision": row["revision"], "objective": spec["objective"], "condition": spec["trigger"],
               "account_name": row["account_name"], "monitoring": observing, "alerts_enabled": bool(_grant(db, row["id"], row["revision"])),
               "eligible_at": eligible.isoformat(), "period_elapsed": at >= eligible, "valid_records": stats["valid_records"], "hits": stats["hits"]}


def _stage(service, db, row, event_id, evidence):
    if "drawdown_pct" in evidence:
        result = f"净值较观察峰值回撤 {evidence['drawdown_pct']:.2f}%"
    else:
        result = f"持仓 {evidence['condition']['symbol']} 报价 ¥{evidence['price']:g}，达到止损观察线"
    when = datetime.fromisoformat(evidence["actual_wake_at"]).astimezone(SHANGHAI).strftime("%m-%d %H:%M")
    service._publish(db, service._bot(db, row["bot_id"]), f"risk-alert:{event_id}", "assistant",
                     f"{evidence['account_name']} · {result}。观察时间 {when}（上海）。",
                     observation_event_id=event_id, risk_alert_event=event_id)


def deliver(service, row, payload, stamp):
    """Commit an in-session receipt once; a recovered transcript entry stays delivered."""
    event_id = payload["risk_alert_event"]
    at = datetime.fromisoformat(stamp)
    with portfolio_transaction(service.data_dir / "paper_trades.jsonl"), service.connect(write=True) as db:
        event = db.execute("SELECT e.payload,d.responsibility_id,d.responsibility_revision,d.observed_at FROM bot_events e "
                           "JOIN bot_event_dispositions d ON d.event_id=e.id WHERE e.id=? AND e.bot_id=?",
                           (event_id, row["bot_id"])).fetchone()
        if not event:
            db.execute("UPDATE bot_outbox SET state='delivered' WHERE id=?", (row["id"],))
            return
        evidence = json.loads(event["payload"])
        session = service.sessions.get(row["session_id"])
        published = bool(session and any(item.message_id == row["id"] for item in session.messages))
        active = db.execute("SELECT 1 " + _ACTIVE + "AND r.id=? AND r.revision=?", (service.owner_id, event["responsibility_id"], event["responsibility_revision"])).fetchone()
        local = at.astimezone(SHANGHAI)
        observed = datetime.fromisoformat(evidence["actual_wake_at"]).astimezone(SHANGHAI)
        outcome = "alert_queued"
        if not published:
            approval = _grant(db, event["responsibility_id"], event["responsibility_revision"]) if active else None
            if not approval or approval["attention_id"] != evidence["approval_id"]:
                outcome = "risk_alert_withdrawn"
            elif not _quote_authorized(approval, evidence, event["observed_at"]):
                outcome = "would_notify"
            elif _market_phase(local) != "trading" or not timedelta(0) <= local - observed <= timedelta(minutes=2):
                outcome = "risk_alert_expired"
            else:
                trigger = ResponsibilitySpec.model_validate({"objective": evidence["objective"], "trigger": evidence["condition"]}).trigger
                cfg = load_app_config()
                inputs = _inputs(service, service.data_dir / "paper_trades.jsonl", cfg, trigger, evidence)
                if inputs.get("trade_count") != evidence["trade_count"] or inputs.get("capital") != evidence.get("capital") or inputs.get("cash") != evidence.get("available_cash"):
                    outcome = "risk_alert_withdrawn"
                else:
                    try:
                        for mark in evidence["marks"]:
                            _validate_quote_time(datetime.fromisoformat(mark["price_as_of"]), local.replace(tzinfo=None))
                    except TradeRejected:
                        outcome = "risk_alert_expired"
                    else:
                        service._materialize_publication(row, payload)
                        published = True
        db.execute("UPDATE bot_event_dispositions SET outcome=?,notified_at=? WHERE event_id=?", (outcome, stamp if published else None, event_id))
        db.execute("UPDATE bot_outbox SET state='delivered',attempt=attempt+1 WHERE id=?", (row["id"],))
        if published:
            service._event(db, row["bot_id"], "message_published", "published:" + row["id"], {"message_id": row["id"]}, state="consumed")
