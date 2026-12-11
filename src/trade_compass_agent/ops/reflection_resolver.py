"""Market-aware resolve functions for Deferred Reflection."""

from __future__ import annotations

import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo
import math
from typing import Any

from trade_compass_agent.config import AppConfig
from trade_compass_agent.ops.reflection import JobReflection, PendingReflection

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


def extract_position_snapshots(predictions: dict[str, Any]) -> list[dict[str, Any]]:
    """Pull position list from known step outputs."""
    for key in _POSITION_STEP_KEYS:
        positions = predictions.get(key, {}).get("positions")
        if positions:
            return list(positions)
    return []


def extract_alerts(predictions: dict[str, Any]) -> list[str]:
    alerts: list[str] = []
    for key in _ALERT_STEP_KEYS:
        for alert in predictions.get(key, {}).get("alerts", []):
            if alert not in alerts:
                alerts.append(alert)
    return alerts


def extract_alert_records(predictions):
    return [row for key in _ALERT_STEP_KEYS for row in predictions.get(key, {}).get("alert_records", [])
            if isinstance(row, dict) and isinstance(row.get("symbol"), str) and row["symbol"]]


def resolve_pending_with_market(
    pending: PendingReflection,
    config: AppConfig,
    *,
    as_of: date | None = None,
) -> tuple[dict[str, Any], str] | None:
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
        return None

    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.runtime.market_stack import MarketStack

    portfolio = JsonPaperPortfolio(
        config.data_dir / "paper_trades.jsonl",
        costs=config.trading_costs,
    )
    stack = MarketStack.from_config(config)
    current = portfolio.positions_with_market_prices(stack.provider)

    comparisons: list[str] = []
    actuals: dict[str, Any] = {"positions": [], "alerts": extract_alerts(predictions)}

    for snap in positions:
        symbol = snap.get("symbol")
        if not symbol:
            continue
        baseline = snap.get("pnl_pct")
        if (snap.get("price_is_fresh") is False or not isinstance(baseline, (int, float))
                or isinstance(baseline, bool) or not math.isfinite(baseline)):
            continue
        predicted_pnl = float(baseline)
        matches = [p for p in current if p.symbol == symbol and (not snap.get("account") or p.account == snap["account"])]
        if len(matches) > 1:
            continue  # A legacy symbol-only snapshot cannot identify an account.
        held = matches[0] if matches else None
        if held is None:
            actuals["positions"].append({
                "symbol": symbol,
                "predicted_pnl_pct": round(predicted_pnl, 2),
                "status": "closed", "basis": "position_snapshot_change",
            })
            comparisons.append(f"{symbol} 记录时{predicted_pnl:+.1f}%→已平仓")
            continue

        if (held.price_is_fresh is not True or type(held.last_price) not in {int, float}
                or type(held.avg_cost) not in {int, float} or not math.isfinite(held.last_price)
                or not math.isfinite(held.avg_cost) or held.last_price <= 0 or held.avg_cost <= 0):
            continue
        actual_pnl = (held.last_price / held.avg_cost - 1) * 100
        delta = actual_pnl - predicted_pnl
        entry = {
            "symbol": symbol,
            "predicted_pnl_pct": round(predicted_pnl, 2),
            "actual_pnl_pct": round(actual_pnl, 2),
            "delta_pnl_pct": round(delta, 2),
            "basis": "position_snapshot_change",
            "account": held.account,
            "observation": {"avg_cost": held.avg_cost, "last_price": held.last_price,
                            "price_is_fresh": held.price_is_fresh},
        }
        actuals["positions"].append(entry)
        if abs(delta) >= 2.0:
            comparisons.append(f"{symbol} {predicted_pnl:+.1f}%→{actual_pnl:+.1f}% ({delta:+.1f}%)")

    if comparisons:
        shown = comparisons[:6]
        lesson = f"[{pending.job_id} {pending.run_date}] " + "; ".join(shown)
        if len(comparisons) > 6:
            lesson += f" 等{len(comparisons)}只"
    else:
        lesson = f"[{pending.job_id} {pending.run_date}] 已核对持仓的盈亏比例变动小于2个百分点。"

    return (actuals, lesson) if actuals["positions"] else None


def make_market_resolve_fn(config: AppConfig):
    """Return a resolve_fn bound to config for JobReflection.resolve_pending."""

    def _resolve(pending: PendingReflection) -> tuple[dict[str, Any], str] | None:
        return resolve_pending_with_market(pending, config)

    return _resolve


def resolve_all_job_reflections(
    memory_dir,
    config: AppConfig,
    *,
    job_ids: tuple[str, ...] = BUILTIN_JOB_IDS,
) -> dict[str, list]:
    """Resolve pending reflections for all built-in jobs."""
    from trade_compass_agent.memory.memory_store import MemoryStore

    reflection = JobReflection(memory_dir)
    mem_store = MemoryStore(memory_dir)
    resolve_fn = make_market_resolve_fn(config)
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
