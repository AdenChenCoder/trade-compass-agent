"""Verify industry exposure using positions and a dated BaoStock snapshot."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, time
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from trade_compass_agent.data.providers import (
    BaostockProvider,
    ProviderError,
    infer_instrument_kind,
    is_index_symbol,
    is_lof_symbol,
    to_baostock_code,
)
from trade_compass_agent.domain import InstrumentKind
from trade_compass_agent.llm.providers import check_execution_active
from trade_compass_agent.ops.trading_calendar import is_trading_day, prev_trading_day

_SHANGHAI = ZoneInfo("Asia/Shanghai")


def exposure(config, positions, cutoff):
    if not positions:
        return {"state": "empty", "holdings": [], "sectors": [], "issues": []}
    local = cutoff.astimezone(_SHANGHAI)
    day = local.date()
    if local.time() <= time(15) or not is_trading_day(day):
        day = prev_trading_day(day)

    holdings = []
    for position in positions:
        row = {"symbol": position.symbol, "account": position.account.value, "quantity": position.quantity}
        try:
            code = to_baostock_code(position.symbol)
            if code.startswith("bj.") or is_index_symbol(position.symbol):
                code = None
            fund = (infer_instrument_kind(position.symbol) is InstrumentKind.ETF or is_lof_symbol(position.symbol))
        except ProviderError:
            code, fund = None, False
        holdings.append((row, code, fund))

    codes = sorted({code for _, code, _ in holdings if code is not None})
    check_execution_active()
    responses = {}
    if codes and config.data_provider != "sample":
        try:
            responses = BaostockProvider(timeout=12).get_sector_snapshot(codes, day)
        except (ProviderError, RuntimeError):
            pass
    check_execution_active()
    if not isinstance(responses, dict):
        responses = {}

    classified = defaultdict(Decimal)
    issues, verified = [], []
    for row, code, fund in holdings:
        response = responses.get(code)
        raw = response if isinstance(response, dict) else {}
        quote = _close(raw.get("bars"), code, day.isoformat())
        classification = None if fund else _classification(raw.get("classifications"), code, day)
        if quote is None:
            issues.append({"holding": row["symbol"], "account": row["account"], "kind": "close"})
        if classification is None:
            issues.append({"holding": row["symbol"], "account": row["account"],
                           "kind": "fund" if fund else "classification"})
        value = Decimal(quote["close"]) * row["quantity"] if quote else None
        if classification is not None and value is not None:
            classified[(classification["industryClassification"], classification["industry"])] += value
        verified.append({**row, "code": code, "classification": classification, "close": quote,
                         "market_value": str(value) if value is not None else None})

    schemes = {classification[0] for classification in classified}
    if len(schemes) > 1:
        issues.append({"kind": "mixed_classification"})
    total = sum(classified.values(), Decimal())
    return {
        "state": "partial" if issues else "verified", "provider": "baostock",
        "valuation_day": day.isoformat(), "holdings": verified, "issues": issues,
        "total_market_value": None if issues else str(total),
        "sectors": [
            {"scheme": scheme, "industry": industry, "value": str(value),
             "share_pct": None if issues else str(value * 100 / total)}
            for (scheme, industry), value in sorted(classified.items(), key=lambda item: (-item[1], item[0]))
        ],
    }


def _exact_row(rows, code):
    if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict) and rows[0].get("code") == code:
        return rows[0]
    return None


def _close(rows, code, day):
    row = _exact_row(rows, code)
    if not row or row.get("date") != day or row.get("adjustflag") != "3" or row.get("tradestatus") != "1":
        return None
    try:
        value = Decimal(row["close"])
        if value.is_finite() and value > 0:
            return {key: row[key] for key in ("date", "code", "close", "adjustflag", "tradestatus")}
    except (InvalidOperation, KeyError, TypeError, ValueError):
        pass
    return None


def _classification(rows, code, day):
    row = _exact_row(rows, code)
    if not row:
        return None
    try:
        valid = date.fromisoformat(row["updateDate"]) <= day
    except (KeyError, TypeError, ValueError):
        return None
    if not valid or not all(isinstance(row.get(key), str) and row[key].strip() not in {"", "-", "--", "None"}
                            for key in ("industry", "industryClassification")):
        return None
    return {key: row[key].strip() for key in ("updateDate", "code", "industry", "industryClassification")}
