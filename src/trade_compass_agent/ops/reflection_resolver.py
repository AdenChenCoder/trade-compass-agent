"""Market-aware resolve functions for Deferred Reflection."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import math
from typing import Any

from trade_compass_agent.config import AppConfig
from trade_compass_agent.ops.reflection import DeferredReflection, JobReflection, PendingReflection

logger = logging.getLogger(__name__)

BUILTIN_JOB_IDS = (
    "premarket",
    "morning_plan",
    "close",
    "eod_review",
    "postmarket",
    "weekly",
)

_POSITION_STEP_KEYS = (
    "mark_to_market",
    "pnl_review",
    "portfolio_scan",
    "portfolio_check",
)

_ALERT_STEP_KEYS = ("exit_check", "portfolio_scan")


def _position_account(pos: Any) -> str | None:
    acct = getattr(pos, "account", None)
    if isinstance(acct, str):
        return acct
    val = getattr(acct, "value", None)
    return val if isinstance(val, str) else None


def _step_sources(predictions: dict[str, Any]) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = [predictions]
    workflow = predictions.get("workflow")
    if isinstance(workflow, dict):
        snapshots = workflow.get("step_snapshots")
        if isinstance(snapshots, dict):
            sources.append(snapshots)
        sources.append(workflow)
    return sources


def _has_recorded_empty_positions(predictions: dict[str, Any]) -> bool:
    for source in _step_sources(predictions):
        for key in _POSITION_STEP_KEYS:
            step = source.get(key)
            if isinstance(step, dict) and step.get("positions") == []:
                return True
    return False


def extract_position_snapshots(predictions: dict[str, Any]) -> list[dict[str, Any]]:
    """Pull position list from known step outputs (direct or nested under workflow)."""
    for source in _step_sources(predictions):
        for key in _POSITION_STEP_KEYS:
            step = source.get(key)
            positions = step.get("positions") if isinstance(step, dict) else None
            if positions:
                return list(positions)
    return []


def extract_alerts(predictions: dict[str, Any]) -> list[str]:
    alerts: list[str] = []
    for source in _step_sources(predictions):
        for key in _ALERT_STEP_KEYS:
            step = source.get(key)
            if not isinstance(step, dict):
                continue
            for alert in step.get("alerts", []):
                if alert not in alerts:
                    alerts.append(alert)
    return alerts


def _local_today(zone: ZoneInfo) -> date:
    return datetime.now(zone).date()


def is_historical_reflection(config: AppConfig, as_of: date | None) -> bool:
    return as_of is not None and as_of < _local_today(ZoneInfo(config.scheduler.timezone))


def resolve_pending_with_market(
    pending: PendingReflection,
    config: AppConfig,
    *,
    as_of: date | None = None,
) -> tuple[dict[str, Any], str] | DeferredReflection | None:
    """Compare stored position snapshots against current portfolio.

    Returns None to keep pending when run_date is today or later (need elapsed time).
    """
    zone = ZoneInfo(config.scheduler.timezone)
    local_today = _local_today(zone)
    today = as_of or local_today
    if today > local_today:
        return None
    historical = today < local_today
    try:
        run_date = date.fromisoformat(pending.run_date)
    except ValueError:
        run_date = today

    if run_date >= today:
        return None

    predictions = pending.predictions
    positions = extract_position_snapshots(predictions)
    if not positions:
        suffix = "（当日空仓）" if _has_recorded_empty_positions(predictions) else "（无持仓快照）"
        return {}, f"[{pending.job_id} {pending.run_date}] {pending.summary}{suffix}"

    eligible_snapshots: list[tuple[str, dict[str, Any]]] = []
    unresolved: list[dict[str, Any]] = []
    for idx, snap in enumerate(positions):
        baseline = snap.get("pnl_pct")
        if (
            not snap.get("symbol") or snap.get("price_is_fresh") is False
            or not isinstance(baseline, (int, float)) or isinstance(baseline, bool)
            or not math.isfinite(baseline)
        ):
            unresolved.append({"symbol": snap.get("symbol"), "account": snap.get("account"), "reason": "missing_baseline"})
        else:
            eligible_snapshots.append((str(idx), snap))

    if not eligible_snapshots:
        return {"unresolved_positions": unresolved}, f"[{pending.job_id} {pending.run_date}] {pending.summary}（盘前无实时估值基线）"

    from trade_compass_agent.portfolio import JsonPaperPortfolio, PaperPortfolio
    from trade_compass_agent.portfolio.simulator import execution_timestamp
    from trade_compass_agent.runtime.market_stack import MarketStack

    ledger = config.data_dir / "paper_trades.jsonl"
    try:
        portfolio = JsonPaperPortfolio(ledger, costs=config.trading_costs) if ledger.is_file() else None
    except (OSError, ValueError, TypeError, KeyError) as exc:
        logger.warning("Reflection ledger unavailable (%s)", type(exc).__name__)
        portfolio = None

    current_positions, closed_lots, baseline_positions = [], [], []
    baseline_day_fills = set()
    fill_days = {}
    if portfolio is not None:
        portfolio.restrict_executions(today, zone)
        fill_days = {trade.trade_id: execution_timestamp(trade.timestamp, trade.price_source, zone).date()
                     for trade in portfolio.trades}
        closed_lots = portfolio.realized_trades()
        if any(not snap.get("entry_trade_ids") for _, snap in eligible_snapshots):
            baseline = PaperPortfolio(costs=config.trading_costs)
            baseline.trades = portfolio.trades
            baseline.restrict_executions(run_date - timedelta(days=1), zone)
            baseline_positions = baseline.positions()
            baseline_day_fills = {(trade.symbol, _position_account(trade)) for trade in portfolio.trades
                                  if fill_days[trade.trade_id] == run_date}
        if historical:
            from trade_compass_agent.portfolio.planning import dated_close_references

            current_positions = portfolio.positions()
            symbols = {snap["symbol"] for _, snap in eligible_snapshots}
            held_symbols = {position.symbol for position in current_positions} & symbols
            if held_symbols:
                quotes = dated_close_references(
                    MarketStack.from_config(config).provider, held_symbols, today, timezone=zone,
                    limit=(local_today - today).days + 1, unadjusted_only=True,
                )
                current_positions = [
                    replace(position, last_price=quotes[position.symbol]["close"], price_is_fresh=True)
                    if position.symbol in quotes else position
                    for position in current_positions
                ]
        else:
            current_positions = portfolio.positions_with_market_prices(MarketStack.from_config(config).provider)

    comparisons: list[str] = []
    actuals: dict[str, Any] = {"positions": [], "alerts": extract_alerts(predictions),
                               "observation_cutoff": today.isoformat()}
    # A replay reconstructs its own position observations. A checkpoint from
    # a later day cannot establish a past fact or past lot identity.
    observations = dict(pending.deferred.get("observations", {}))
    if historical:
        observations = {key: row for key, row in observations.items()
                        if row.get("position", {}).get("observed_on") == today.isoformat()}

    for key, snap in eligible_snapshots:
        if key in observations:
            verified = observations[key]
            actuals["positions"].append(verified["position"])
            if verified["comparison"]:
                comparisons.append(verified["comparison"])
            continue
        symbol = snap["symbol"]
        predicted_pnl = float(snap["pnl_pct"])
        acct_filter = snap.get("account")
        if portfolio is None:
            unresolved.append({"symbol": symbol, "account": acct_filter, "reason": "ledger_unavailable"})
            continue
        original_ids = set(snap.get("entry_trade_ids") or [])
        if not original_ids:
            baseline_matches = [position for position in baseline_positions if position.symbol == symbol
                                and (not acct_filter or _position_account(position) == acct_filter)]
            same_day_fill = any(code == symbol and (not acct_filter or account == acct_filter)
                                for code, account in baseline_day_fills)
            if (len(baseline_matches) != 1 or same_day_fill or not baseline_matches[0].entry_trade_ids):
                unresolved.append({"symbol": symbol, "account": acct_filter, "reason": "historical_lot_unverified"})
                continue
            (baseline_position,) = baseline_matches
            acct_filter = _position_account(baseline_position)
            original_ids = set(baseline_position.entry_trade_ids)
        matches = [
            p for p in current_positions
            if p.symbol == symbol
            and (not acct_filter or _position_account(p) == acct_filter)
        ]
        if len(matches) > 1:
            unresolved.append({"symbol": symbol, "account": acct_filter, "reason": "ambiguous_account"})
            continue
        held = matches[0] if matches else None
        current_ids = set(getattr(held, "entry_trade_ids", ()))
        if held is not None and not current_ids:
            unresolved.append({"symbol": symbol, "account": acct_filter, "reason": "historical_lot_unverified"})
            continue
        if held is not None and original_ids and current_ids:
            if original_ids.isdisjoint(current_ids):
                held = None  # The old lot IDs are gone even though the symbol is held again.
            elif original_ids != current_ids:
                unresolved.append({"symbol": symbol, "account": _position_account(held), "reason": "position_changed"})
                continue
        if held is None:
            closed = [lot for lot in closed_lots if lot.symbol == symbol
                      and (not acct_filter or _position_account(lot) == acct_filter)
                      and lot.entry_trade_id in fill_days and lot.exit_trade_id in fill_days
                      and fill_days[lot.entry_trade_id] <= run_date <= fill_days[lot.exit_trade_id]]
            if not original_ids <= {lot.entry_trade_id for lot in closed}:
                unresolved.append({"symbol": symbol, "account": acct_filter, "reason": "historical_lot_unverified"})
                continue
        if held is None:
            entry = {
                "symbol": symbol,
                **({"account": acct_filter} if acct_filter else {}),
                "predicted_pnl_pct": round(predicted_pnl, 2),
                "status": "closed",
            }
            comparison = f"{symbol} 预测{predicted_pnl:+.1f}%→已平仓"
        elif getattr(held, "price_is_fresh", True) is False:
            reason = "historical_quote_unavailable" if historical else "stale_quote"
            unresolved.append({"symbol": symbol, "account": _position_account(held), "reason": reason})
            continue
        else:
            actual_pnl = (held.last_price / held.avg_cost - 1) * 100 if held.avg_cost > 0 else 0.0
            delta = actual_pnl - predicted_pnl
            entry = {
                "symbol": symbol,
                "predicted_pnl_pct": round(predicted_pnl, 2),
                "actual_pnl_pct": round(actual_pnl, 2),
                "delta_pnl_pct": round(delta, 2),
            }
            if acct_name := _position_account(held):
                entry["account"] = acct_name
            comparison = f"{symbol} {predicted_pnl:+.1f}%→{actual_pnl:+.1f}% ({delta:+.1f}%)" if abs(delta) >= 2 else ""
        entry["observed_on"] = today.isoformat()
        observations[key] = {"position": entry, "comparison": comparison}
        actuals["positions"].append(entry)
        if comparison:
            comparisons.append(comparison)

    waiting_reason = "historical_quote_unavailable" if historical else "stale_quote"
    if (today - run_date).days <= 5:
        reasons = {row["reason"] for row in unresolved}
        for reason in ("ledger_unavailable", waiting_reason):
            if reason in reasons:
                return DeferredReflection(reason, observations)

    if unresolved:
        actuals["unresolved_positions"] = unresolved

    if comparisons:
        shown = comparisons[:6]
        lesson = f"[{pending.job_id} {pending.run_date}] " + "; ".join(shown)
        if len(comparisons) > 6:
            lesson += f" 等{len(comparisons)}只"
    else:
        lesson = f"[{pending.job_id} {pending.run_date}] {pending.summary}"
        if actuals["positions"]:
            lesson += "（已核实持仓变动<2%）" if unresolved else "（持仓变动<2%）"
    if unresolved:
        lesson += f"（已核实 {len(actuals['positions'])}/{len(positions)} 只持仓，{len(unresolved)} 只未核实）"

    return actuals, lesson


def make_market_resolve_fn(config: AppConfig, *, as_of: date | None = None):
    """Return a resolve_fn bound to config for JobReflection.resolve_pending."""

    def _resolve(pending: PendingReflection) -> tuple[dict[str, Any], str] | DeferredReflection | None:
        return resolve_pending_with_market(pending, config, as_of=as_of)

    return _resolve


def resolve_all_job_reflections(
    memory_dir,
    config: AppConfig,
    *,
    job_ids: tuple[str, ...] = BUILTIN_JOB_IDS,
    as_of: date | None = None,
) -> dict[str, list]:
    """Resolve pending reflections for all built-in jobs."""
    from trade_compass_agent.memory.memory_store import MemoryStore

    reflection = JobReflection(memory_dir)
    mem_store = MemoryStore(memory_dir)
    resolve_fn = make_market_resolve_fn(config, as_of=as_of)
    results: dict[str, list] = {}
    for job_id in job_ids:
        resolved = reflection.resolve_pending(
            job_id,
            resolve_fn=resolve_fn,
            mem_store=mem_store,
            config=config,
            as_of=as_of, historical=is_historical_reflection(config, as_of),
        )
        if resolved:
            results[job_id] = resolved
            logger.info("Resolved %d reflections for %s", len(resolved), job_id)
    return results
