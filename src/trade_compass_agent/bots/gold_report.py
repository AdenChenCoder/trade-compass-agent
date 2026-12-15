"""Determine availability from gold tool receipts without inspecting the answer."""

from __future__ import annotations

from datetime import date
import json
import math

from trade_compass_agent.runtime.tools.gold_review import TOOL


def gold_data_status(evidence) -> str | None:
    """Use the latest result per window and detect conflicting raw closes."""
    windows = {}
    closes = {}
    for name, raw in evidence:
        if name != TOOL:
            continue
        try:
            receipt = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(receipt, dict) or receipt.get("symbol") != "SH:518880":
            continue
        try:
            start = date.fromisoformat(receipt["start_date"])
            end = date.fromisoformat(receipt["end_date"])
        except (KeyError, TypeError, ValueError):
            continue
        if not isinstance(receipt.get("calculations"), list):
            continue
        windows[start, end] = receipt.get("data_status")
        series = receipt.get("series")
        close = series.get("etf_close_cny_per_share") if isinstance(series, dict) else None
        if not isinstance(close, dict) or close.get("data_status") != "available":
            continue
        last = close.get("last")
        if not isinstance(last, dict):
            continue
        try:
            day = date.fromisoformat(last["date"])
        except (KeyError, TypeError, ValueError):
            continue
        value = last.get("value")
        if start <= day <= end and type(value) in (float, int) and math.isfinite(value) and value > 0:
            closes.setdefault(end, {}).setdefault(day, set()).add(value)

    if not windows:
        return None
    latest = closes.get(max(end for _, end in windows), {})
    if not latest or len(latest[max(latest)]) != 1 or any(s != "available" for s in windows.values()):
        return "insufficient"
    return "available"
