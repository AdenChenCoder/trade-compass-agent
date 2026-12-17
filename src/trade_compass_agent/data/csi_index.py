"""Read explicitly qualified daily index series from the index publisher."""

import re
from datetime import datetime, timedelta
from math import isfinite
from time import monotonic
from zoneinfo import ZoneInfo

import requests

from trade_compass_agent.data import network
from trade_compass_agent.data.providers import ProviderError
from trade_compass_agent.domain import Bar
from trade_compass_agent.llm.providers import check_execution_active


CSI_HISTORY_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"


def is_csi_symbol(symbol: str) -> bool:
    # Reserve even malformed requests so stock prefetch cannot reinterpret them.
    value = symbol.strip().upper()
    return value.startswith("CSI:") or value.endswith(".CSI")


def index_code(symbol: str) -> str:
    match = re.fullmatch(r"CSI:([0-9]{6})|([0-9]{6})\.CSI", symbol.strip(), re.I | re.ASCII)
    if not match:
        raise ProviderError("中证指数请使用 CSI:六位代码 或 六位代码.CSI")
    return match[1] or match[2]


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (str, float, int)):
        raise ValueError
    number = float(value)
    if not isfinite(number):
        raise ValueError
    return number


def read_index_bars(code: str, limit: int) -> list[Bar]:
    if not re.fullmatch(r"[0-9]{6}", code) or not 1 <= limit <= 250:
        raise ProviderError("中证指数要求六位代码，一次可查询 1 至 250 根日线")
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    end = now.date() - timedelta(days=int(now.hour < 15))
    start = end - timedelta(days=limit * 2 + 14)

    deadline = monotonic() + 10

    def expired():
        check_execution_active()
        return monotonic() >= deadline

    def fetch():
        network.rate_limit_domain(CSI_HISTORY_URL)
        if expired():
            raise TimeoutError("CSI index history timed out before request")
        response = requests.get(
            CSI_HISTORY_URL,
            params={"indexCode": code, "startDate": start.strftime("%Y%m%d"), "endDate": end.strftime("%Y%m%d")},
            timeout=(3, 6), allow_redirects=False,
        )
        if response.status_code != 200:
            raise ProviderError(f"中证指数日线请求失败（HTTP {response.status_code}）")
        return response.json()

    try:
        check_execution_active()
        payload = network.run_with_timeout(fetch, 10, "CSI index history", is_cancelled=expired)
        check_execution_active()
    except (requests.RequestException, ValueError) as exc:
        raise ProviderError(f"中证指数日线请求失败（{type(exc).__name__}）") from exc
    if (not isinstance(payload, dict) or str(payload.get("code")) != "200"
            or payload.get("success", True) is not True or not isinstance(payload.get("data"), list)):
        raise ProviderError("中证指数日线响应无效")

    found = {}
    for row in payload["data"]:
        if not isinstance(row, dict) or row.get("indexCode") != code:
            raise ProviderError("中证指数行情返回的标的与请求不符")
        try:
            day = datetime.strptime(row["tradeDate"], "%Y%m%d")
            if (day.strftime("%Y%m%d") != row["tradeDate"] or day in found
                    or not start <= day.date() <= end):
                raise ValueError
            opening, high, low, close, volume = (
                _number(row[key]) for key in ("open", "high", "low", "close", "tradingVol")
            )
            if not (0 < low <= min(opening, close) <= max(opening, close) <= high and volume >= 0):
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ProviderError("中证指数日线的日期、点位或成交量无效") from exc
        found[day] = Bar(symbol=f"CSI:{code}", timestamp=day.replace(hour=15),
                         open=opening, high=high, low=low, close=close, volume=volume, source="csindex")
    if not found:
        raise ProviderError("中证指数在查询区间内没有日行情")
    return [found[day] for day in sorted(found)[-limit:]]
