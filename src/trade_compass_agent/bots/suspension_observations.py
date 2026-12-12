"""Read-only observation of suspension notices for current simulated holdings."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from trade_compass_agent.bots.models import ResponsibilitySpec
from trade_compass_agent.bots.observations import (
    SHANGHAI, _market_phase, _next_check, _review, missed_observation_intervals, record_observation,
)
from trade_compass_agent.bots.risk_observations import bind_account
from trade_compass_agent.bots.store import BotError, encode
from trade_compass_agent.config import load_app_config
from trade_compass_agent.data.suspensions import SuspensionGap, read_market_suspensions, stock_exchange, suspension_notice_at
from trade_compass_agent.ops.trading_calendar import prev_trading_day
from trade_compass_agent.portfolio import JsonPaperPortfolio
from trade_compass_agent.portfolio.trading_policy import portfolio_transaction

_ACTIVE = """
FROM bot_suspension_observers o JOIN bot_responsibilities r ON r.id=o.responsibility_id
JOIN bots b ON b.id=r.bot_id
WHERE r.state='active' AND b.lifecycle='active' AND b.owner_id=?
AND json_extract(b.spec,'$.autonomy_enabled')=1
AND json_extract(b.spec,'$.capabilities.portfolio_readonly')=1
AND json_extract(b.spec,'$.capabilities.market_data')=1
"""
_SOURCE_NAMES = {"sh": "上海证券交易所", "sz": "深圳证券交易所", "bj": "北交所公告（新浪财经转载）"}


def register(service, db, bot, duty_id, trigger, scope, stamp):
    caps = bot["spec"]["capabilities"]
    if not (caps["market_data"] and caps["portfolio_readonly"]):
        raise BotError("suspension_scope_unavailable", "启用行情和模拟持仓只读权限后可以观察停牌", 422)
    if trigger.account is not None:
        actual = bind_account(service, trigger)
        if scope is None or (actual["account_id"], actual["account_opened_at"]) != (scope["account_id"], scope["account_opened_at"]):
            raise BotError("risk_account_changed", "模拟账户已变化，请重新交办观察", 409)
    db.execute("INSERT INTO bot_suspension_observers(responsibility_id,scope,next_due_at) VALUES(?,?,?)",
               (duty_id, encode(scope), stamp))


def _held(service, ledger, trigger, scope):
    if trigger.account is not None:
        try:
            actual = bind_account(service, trigger)
        except BotError:
            return None, "risk_account_unavailable"
        if (actual["account_id"], actual["account_opened_at"]) != (scope["account_id"], scope["account_opened_at"]):
            return None, "risk_account_changed"
    try:
        portfolio = JsonPaperPortfolio(ledger)
        holdings = {item.symbol: venue for item in portfolio.positions()
                    if (trigger.account is None or item.account == trigger.account) and (venue := stock_exchange(item.symbol))}
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
        return None, "holding_ledger_unavailable"
    return holdings, None


def _listing(venue, day, sample, targets=None):
    if sample:
        return "suspension_sample"
    try:
        if venue == "bj":
            return read_market_suspensions(venue, day, targets=targets)
        return read_market_suspensions(venue, day, since=prev_trading_day(day) if venue == "sz" else None)
    except SuspensionGap as exc:
        return f"suspension_{exc}"


def _result(listing, symbol, at, previous_episode):
    if isinstance(listing, str):
        return "observation_gap", {"reason": listing}, previous_episode
    status, chosen = suspension_notice_at(listing, symbol, at)
    if status == "not_listed":
        return "observation_gap", {"reason": f"suspension_{listing.coverage_gap or 'coverage_unconfirmed'}"}, previous_episode
    if chosen is None:
        return "observation_gap", {"reason": "suspension_window_unconfirmed"}, previous_episode
    detail = {"starts_at": chosen.starts_at.isoformat(), "ends_at": chosen.ends_at.isoformat() if chosen.ends_at else None,
              "source_url": chosen.source_url, "queried_day": chosen.queried_day.isoformat()}
    facts = {"suspension": detail}
    if chosen.source_name:
        facts["source"] = chosen.source_name
    if status == "unconfirmed":
        return "observation_gap", {**facts, "reason": "suspension_window_unconfirmed"}, previous_episode
    episode = detail["starts_at"]
    if status == "in_effect":
        return ("suspension_still_observed" if episode == previous_episode else "would_notify"), facts, episode
    return f"suspension_{status}", facts, previous_episode


def _commit(service, db, row, spec, holdings, reason, listings, at):
    from trade_compass_agent.bots import suspension_alerts

    stamp, local = at.isoformat(), at.astimezone(SHANGHAI)
    phase = _market_phase(local)
    state = json.loads(row["checkpoint"])
    evidence = {"condition": spec.trigger.model_dump(mode="json"), "objective": spec.objective, "mode": "observe",
                "market_phase": phase, "scheduled_for": row["next_due_at"], "actual_wake_at": stamp}

    def record(outcome, facts, *, symbol="", observed=False):
        key = f"suspension:{row['responsibility_id']}:{row['next_due_at']}:{symbol}:{facts.get('reason', outcome)}"
        return record_observation(service, db, row, "suspension_observation", key, outcome, {**evidence, **facts},
                                  observed_at=stamp if observed else None)

    intervals = missed_observation_intervals(db, row, at, portfolio_required=True)
    if intervals:
        record("observation_gap", {"reason": "missed_check", "gap_intervals": intervals})
    if phase != "trading":
        if state.get("phase") != phase:
            record("market_closed", {})
        state["phase"] = phase
    elif reason:
        if state.get("reason") != reason:
            record("observation_gap", {"reason": reason})
        state.update(phase=phase, reason=reason, scope="unavailable")
    elif holdings is not None:
        previous = state.get("symbols", {})
        current = {}
        if not holdings and state.get("scope") != "empty":
            record("suspension_no_holdings", {})
        for symbol in sorted(previous.keys() - holdings.keys()):
            record("suspension_holding_removed", {"symbol": symbol}, symbol=symbol)
        for symbol, venue in sorted(holdings.items()):
            old = previous.get(symbol, {})
            outcome, facts, episode = _result(listings[venue], symbol, at, old.get("episode"))
            # A repeated in-effect result shares the original hit bucket until the status changes.
            bucket = "in_effect" if outcome in {"would_notify", "suspension_still_observed"} else outcome
            signature = [bucket, facts.get("reason"), (facts.get("suspension") or {}).get("starts_at"),
                         (facts.get("suspension") or {}).get("ends_at"), local.date().isoformat() if outcome != "observation_gap" else None]
            if signature != old.get("signature") or state.get("scope") == "unavailable":
                authority, message = {}, None
                if outcome == "would_notify":
                    outcome, authority, message = suspension_alerts.plan(service, db, row, symbol, facts["suspension"], at)
                event = record(outcome, {"symbol": symbol, "source": _SOURCE_NAMES[venue], **facts, **authority},
                               symbol=symbol, observed=outcome != "observation_gap")
                if message:
                    suspension_alerts.enqueue(db, event, row["bot_id"], authority, message)
            current[symbol] = {"signature": signature, "episode": episode}
        state.update(phase=phase, reason=None, scope="holding" if holdings else "empty", symbols=current)
    db.execute("UPDATE bot_suspension_observers SET checkpoint=?,next_due_at=? WHERE responsibility_id=?",
               (encode(state), _next_check(local, phase), row["responsibility_id"]))


def maintain_suspension_observers(service, *, config=None):
    at = datetime.now(timezone.utc)
    local = at.astimezone(SHANGHAI)
    with service.connect() as db:
        rows = db.execute("SELECT o.*,r.spec,r.revision,r.bot_id,b.revision AS bot_revision " + _ACTIVE
                          + "AND o.next_due_at<=? ORDER BY o.next_due_at,r.id LIMIT 10", (service.owner_id, at.isoformat())).fetchall()
    if not rows:
        return
    sample = (config or load_app_config()).data_provider == "sample"
    ledger = service.data_dir / "paper_trades.jsonl"
    fetched = {}
    for row in rows:
        spec = ResponsibilitySpec.model_validate_json(row["spec"])
        scope = json.loads(row["scope"])
        holdings, reason = None, None
        listings = {}
        if _market_phase(local) == "trading":
            with portfolio_transaction(ledger):
                holdings, reason = _held(service, ledger, spec.trigger, scope)
            if holdings is not None:
                for venue in sorted(set(holdings.values())):
                    targets = frozenset(symbol for symbol, exchange in holdings.items() if exchange == venue) if venue == "bj" else None
                    key = (venue, targets)
                    if key not in fetched:
                        fetched[key] = _listing(venue, local.date(), sample, targets)
                    listings[venue] = fetched[key]
        with portfolio_transaction(ledger), service.connect(write=True) as db:
            valid = db.execute("SELECT 1 " + _ACTIVE + "AND r.id=? AND r.revision=? AND b.revision=? AND o.next_due_at=?",
                               (service.owner_id, row["responsibility_id"], row["revision"], row["bot_revision"], row["next_due_at"])).fetchone()
            if not valid:
                continue
            checked = datetime.now(timezone.utc)
            if holdings is not None and (holdings, None) != _held(service, ledger, spec.trigger, scope):
                holdings, reason = None, "suspension_holdings_changed"
            if checked.astimezone(SHANGHAI).date() != local.date() and _market_phase(checked.astimezone(SHANGHAI)) == "trading":
                holdings, reason = None, "missed_check"
            _commit(service, db, row, spec, holdings, reason, listings, checked)


def rules(db, bot, at):
    from trade_compass_agent.bots.suspension_alerts import grant

    spec = bot["spec"]
    caps = spec["capabilities"]
    watching = bot["lifecycle"] == "active" and spec["autonomy_enabled"] and caps["market_data"] and caps["portfolio_readonly"]
    for row in db.execute("SELECT r.*,o.checkpoint FROM bot_responsibilities r JOIN bot_suspension_observers o ON o.responsibility_id=r.id "
                          "WHERE r.bot_id=? AND r.state='active' ORDER BY r.created_at DESC,r.id", (bot["id"],)):
        duty = json.loads(row["spec"])
        state = json.loads(row["checkpoint"])
        symbols = state.get("symbols", {})
        stats, eligible = _review(db, row, at)
        yield {"id": row["id"], "revision": row["revision"], "objective": duty["objective"], "condition": duty["trigger"],
               "monitoring": watching, "hits": stats["hits"], "valid_records": stats["valid_records"],
               "alerts_enabled": bool(grant(db, row["id"], row["revision"])), "eligible_at": eligible.isoformat(),
               "period_elapsed": at >= eligible,
               "suspension_scope": {"state": state.get("scope", "pending"), "symbols": len(symbols),
                                    "unconfirmed": sum(value["signature"][0] == "observation_gap" for value in symbols.values())}}
