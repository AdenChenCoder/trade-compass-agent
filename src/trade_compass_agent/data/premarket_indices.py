"""Completed US index sessions for the A-share premarket brief."""

from __future__ import annotations

import math
import os
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from trade_compass_agent.config import AppConfig
from trade_compass_agent.data.providers import ProviderError
from trade_compass_agent.data.tushare_provider import TushareAPIError, query_tushare
from trade_compass_agent.llm.providers import _remaining_request_time, check_execution_active

SHANGHAI = ZoneInfo("Asia/Shanghai")
NEW_YORK = ZoneInfo("America/New_York")
US_INDEX_CLOSE_TOOL = "premarket_us_index_closes"
_SOURCE_URL = "https://tushare.pro/document/2?doc_id=211"
_INDICES = {"DJI": ("gb_dji", "道琼斯工业指数"), "IXIC": ("gb_ixic", "纳斯达克综合指数"),
            "SPX": ("gb_inx", "标普500指数")}
_FIELDS = ("ts_code", "trade_date", "close", "pct_chg")


def read_us_index_closes(day: date, config: AppConfig, *, now: datetime | None = None) -> dict | None:
    if config.data_provider != "auto" or not config.data.tushare_enabled:
        return None
    from exchange_calendars import get_calendar

    now = now or datetime.now(SHANGHAI)
    if day > now.astimezone(SHANGHAI).date():
        return None
    cutoff = min(now, datetime.combine(day, time(9, 30), SHANGHAI))
    result = {"market_date": None, "retrieved_at": now.isoformat(), "source_url": _SOURCE_URL,
              "state": "unavailable", "rows": [], "missing_indices": [name for _, name in _INDICES.values()]}
    try:
        exchange = get_calendar("XNYS")
        session = exchange.date_to_session(cutoff.astimezone(NEW_YORK).date().isoformat(), direction="previous")
        if exchange.session_close(session) >= cutoff:
            session = exchange.previous_session(session)
    except ValueError:
        return {**result, "state": "calendar_unavailable"}
    market_date = session.date()
    date_key = market_date.strftime("%Y%m%d")
    result["market_date"] = market_date.isoformat()
    token = os.getenv(config.data.tushare_token_env, "").strip()
    if not token:
        return {**result, "state": "missing_credential"}
    remaining = _remaining_request_time()
    timeout = min(5.0, remaining) if remaining is not None else 5.0
    try:
        frame = query_tushare("index_global", token=token, timeout=timeout, trade_date=date_key, fields=",".join(_FIELDS))
    except TushareAPIError as exc:
        if exc.code == 40203:
            result["state"] = "permission_denied"
        return result
    except ProviderError:
        return result
    check_execution_active()
    if not frame.columns.is_unique or not set(_FIELDS).issubset(frame.columns):
        return {**result, "state": "unconfirmed"}
    rows, missing = [], []
    for code, (symbol, name) in _INDICES.items():
        matches = frame.loc[frame["ts_code"] == code, list(_FIELDS)].to_dict(orient="records")
        if len(matches) == 1 and matches[0]["trade_date"] == date_key:
            close, change = matches[0]["close"], matches[0]["pct_chg"]
            if type(close) in (int, float) and math.isfinite(close) and close > 0:
                row = {"symbol": symbol, "name": name, "date": market_date.isoformat(), "market_date": market_date.isoformat(),
                       "timezone": "America/New_York", "price_type": "regular_close", "price_unit": "index_points",
                       "provider": "Tushare Pro", "url": _SOURCE_URL, "close": close}
                if type(change) in (int, float) and math.isfinite(change):
                    row["change_pct"] = change
                rows.append(row)
                continue
        missing.append(name)
    state = "read" if not missing else "partial" if rows else "unconfirmed"
    return {**result, "state": state, "rows": rows, "missing_indices": missing}
