"""Market-aware resolve functions for Deferred Reflection."""

from __future__ import annotations

import logging
from datetime import date, datetime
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


def extract_alert_records(predictions: dict[str, Any]) -> list[dict[str, Any]]:
    records = []
    for source in _step_sources(predictions):
        for key in _ALERT_STEP_KEYS:
            step = source.get(key)
            rows = step.get("alert_records") if isinstance(step, dict) else None
            if isinstance(rows, list):
                records.extend(row for row in rows if isinstance(row, dict)
                               and isinstance(row.get("symbol"), str) and row["symbol"].strip())
    return records


def resolve_pending_with_market(
    pending: PendingReflection,
    config: AppConfig,
    *,
    as_of: date | None = None,
) -> tuple[dict[str, Any], str] | DeferredReflection | None:
    """Compare stored position snapshots against current portfolio.

    Returns None to keep pending when run_date is today or later (need elapsed time).
    """
    today = as_of or datetime.now(ZoneInfo(config.scheduler.timezone)).date()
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

    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.runtime.market_stack import MarketStack

    portfolio = JsonPaperPortfolio(
        config.data_dir / "paper_trades.jsonl",
        costs=config.trading_costs,
    )
    stack = MarketStack.from_config(config)
    current_positions = portfolio.positions_with_market_prices(stack.provider)

    comparisons: list[str] = []
    actuals: dict[str, Any] = {"positions": [], "alerts": extract_alerts(predictions)}
    observations = dict(pending.deferred.get("observations", {}))
    entry_trade_ids = dict(pending.deferred.get("entry_trade_ids", {}))

    for key, snap in eligible_snapshots:
        if key in observations:
            verified = observations[key]
            actuals["positions"].append({**verified["position"], "basis": "position_snapshot_change"})
            if verified["comparison"]:
                comparisons.append(verified["comparison"])
            continue
        symbol = snap["symbol"]
        predicted_pnl = float(snap["pnl_pct"])
        acct_filter = snap.get("account")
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
        original_ids = set(snap.get("entry_trade_ids") or entry_trade_ids.get(key, []))
        if held is not None and original_ids and current_ids:
            if original_ids.isdisjoint(current_ids):
                held = None  # The old lot IDs are gone even though the symbol is held again.
            elif original_ids != current_ids:
                unresolved.append({"symbol": symbol, "account": _position_account(held), "reason": "position_changed"})
                continue
        if current_ids and not original_ids:
            entry_trade_ids[key] = sorted(current_ids)
        if held is None:
            entry = {
                "symbol": symbol,
                **({"account": acct_filter} if acct_filter else {}),
                "predicted_pnl_pct": round(predicted_pnl, 2),
                "status": "closed",
            }
            comparison = f"{symbol} 记录时{predicted_pnl:+.1f}%→已平仓"
        elif getattr(held, "price_is_fresh", None) is not True or not all(
            type(value) in (int, float) and math.isfinite(value) and value > 0
            for value in (held.last_price, held.avg_cost)
        ):
            unresolved.append({"symbol": symbol, "account": _position_account(held), "reason": "stale_quote"})
            continue
        else:
            actual_pnl = (held.last_price / held.avg_cost - 1) * 100
            delta = actual_pnl - predicted_pnl
            entry = {
                "symbol": symbol,
                "predicted_pnl_pct": round(predicted_pnl, 2),
                "actual_pnl_pct": round(actual_pnl, 2),
                "delta_pnl_pct": round(delta, 2),
            }
            entry["observation"] = {"last_price": held.last_price, "avg_cost": held.avg_cost, "price_is_fresh": True}
            if acct_name := _position_account(held):
                entry["account"] = acct_name
            comparison = f"{symbol} {predicted_pnl:+.1f}%→{actual_pnl:+.1f}% ({delta:+.1f}%)" if abs(delta) >= 2 else ""
        entry["basis"] = "position_snapshot_change"
        entry["observed_on"] = today.isoformat()
        observations[key] = {"position": entry, "comparison": comparison}
        actuals["positions"].append(entry)
        if comparison:
            comparisons.append(comparison)

    if (today - run_date).days <= 5 and any(row["reason"] == "stale_quote" for row in unresolved):
        return DeferredReflection("stale_quote", observations, entry_trade_ids)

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
        )
        if resolved:
            results[job_id] = resolved
            logger.info("Resolved %d reflections for %s", len(resolved), job_id)
    return results
