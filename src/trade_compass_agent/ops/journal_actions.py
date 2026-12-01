"""Recorded paper orders and risk actions for the postmarket journal."""

from __future__ import annotations

import json
import logging
import math
import re
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from trade_compass_agent.ops.run_content import read_short_stock_reviews

logger = logging.getLogger(__name__)

_SYMBOL = re.compile(r"[0-9]{6}")
_ORDER_RESULTS = {"executed": "已成交", "rejected": "下单被拒", "execution_unknown": "下单结果待核对"}
_REVIEW_RESULTS = {"triggered": "已触发", "not_triggered": "该次核对未触发", "completed": "已完成"}


def _risk_audit_events(path: Path):
    # Reading the journal must not repair a torn tail or otherwise change audit history.
    try:
        with path.open("rb") as records:
            for record in records:
                try:
                    event = json.loads(record)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(event, dict) and event.get("event_type") in ("take_profit_review", "stop_loss_adjustment"):
                    yield event
    except FileNotFoundError:
        return
    except OSError:
        logger.warning("Could not read journal risk action records", exc_info=True)


def journal_actions(data_dir: Path, day: date, timezone: str) -> dict:
    """Read scoped execution outcomes and dated audit events, never signals or plans."""
    rounds = read_short_stock_reviews(data_dir, day)["rounds"]
    orders = [
        {"run_id": run["run_id"], "symbol": row["symbol"], "outcome": row["outcome"]}
        for run in rounds for row in run.get("candidates", [])
        if isinstance(row.get("symbol"), str) and _SYMBOL.fullmatch(row["symbol"])
        and isinstance(row.get("outcome"), str) and row["outcome"] in _ORDER_RESULTS
    ]
    actions = {"orders": orders, "take_profit_reviews": [], "stop_loss_adjustments": []}
    zone = ZoneInfo(timezone)
    for event in _risk_audit_events(data_dir / "audit.jsonl"):
        try:
            stamp = datetime.fromisoformat(event["timestamp"])
        except (KeyError, TypeError, ValueError):
            continue
        when = stamp.astimezone(zone) if stamp.tzinfo else stamp
        if when.date() != day:
            continue
        data, event_id = event.get("payload"), event.get("id")
        symbol = data.get("symbol") if isinstance(data, dict) else None
        if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol) or not isinstance(event_id, str) or not event_id:
            continue
        identity = {"event_id": event_id, "symbol": symbol, "time": when.isoformat()}
        outcome = data.get("outcome")
        if event["event_type"] == "take_profit_review" and isinstance(outcome, str) and outcome in _REVIEW_RESULTS:
            actions["take_profit_reviews"].append({**identity, "outcome": outcome})
        if event["event_type"] == "stop_loss_adjustment":
            before, after = data.get("previous_stop"), data.get("new_stop")
            if before != after and all((type(price) is int or (type(price) is float and math.isfinite(price)))
                                       and price > 0 for price in (before, after)):
                actions["stop_loss_adjustments"].append({**identity, "previous_stop": before, "new_stop": after})
    return actions


def render_journal_actions(actions: dict) -> str:
    orders = [f"{row['symbol']} {_ORDER_RESULTS[row['outcome']]}" for row in actions["orders"]]
    reviews = [f"{row['symbol']} {_REVIEW_RESULTS[row['outcome']]}" for row in actions["take_profit_reviews"]]
    adjustments = [
        f"{row['symbol']} 由 {row['previous_stop']} 元调至 {row['new_stop']} 元"
        for row in actions["stop_loss_adjustments"]
    ]
    return (
        "\n\n## 操作记录\n\n"
        f"- 模拟委托：{'已记录 ' + '；'.join(orders) if orders else '未核实'}。\n"
        f"- 止盈审查：{'；'.join(reviews) if reviews else '未核实'}。\n"
        f"- 止损调整：{'；'.join(adjustments) if adjustments else '未核实'}。"
    )
