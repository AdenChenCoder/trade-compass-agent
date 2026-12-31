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


CSI_HOME = "https://www.csindex.com.cn/csindex-home/"
CSI_HISTORY_URL = CSI_HOME + "perf/index-perf"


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

    found = {}
    for day, row in _history(code, start, end).items():
        try:
            opening, high, low, close, volume = (
                _number(row[key]) for key in ("open", "high", "low", "close", "tradingVol")
            )
            if not (0 < low <= min(opening, close) <= max(opening, close) <= high and volume >= 0):
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ProviderError("中证指数日线的日期、点位或成交量无效") from exc
        found[day] = Bar(symbol=f"CSI:{code}", timestamp=day.replace(hour=15),
                         open=opening, high=high, low=low, close=close, volume=volume, source="csindex")
    return [found[day] for day in sorted(found)[-limit:]]


class CSIFetchError(ProviderError):
    """The request failed; this does not establish that the observations are absent."""


def _request(url, *, params=None, body=None, binary=False):
    deadline = monotonic() + 10

    def expired():
        check_execution_active()
        return monotonic() >= deadline

    def fetch():
        network.rate_limit_domain(url)
        if expired():
            raise TimeoutError("CSI request timed out before request")
        if body is None:
            response = requests.get(url, params=params, timeout=(3, 6), allow_redirects=False)
        else:
            response = requests.post(url, json=body, timeout=(3, 6), allow_redirects=False)
        if response.status_code != 200:
            raise CSIFetchError(f"中证指数请求失败（HTTP {response.status_code}）")
        return response.content if binary else response.json()

    try:
        check_execution_active()
        payload = network.run_with_timeout(fetch, 10, "CSI index", is_cancelled=expired)
        check_execution_active()
    except (requests.RequestException, ValueError) as exc:
        raise CSIFetchError(f"中证指数请求失败（{type(exc).__name__}）") from exc
    if binary:
        return payload
    if isinstance(payload, dict) and (payload.get("success") is False or str(payload.get("code", "200")) != "200"):
        raise CSIFetchError("中证指数服务未完成请求")
    if (not isinstance(payload, dict) or str(payload.get("code")) != "200"
            or payload.get("success", True) is not True or "data" not in payload):
        raise ProviderError("中证指数响应无效")
    return payload


def _history(code, start, end):
    """Shared issuer and session checks for OHLC bars and close-only auxiliary series."""
    payload = _request(CSI_HISTORY_URL, params={"indexCode": code, "startDate": start.strftime("%Y%m%d"),
                                                "endDate": end.strftime("%Y%m%d")})
    if not isinstance(payload["data"], list):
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
            found[day] = row
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ProviderError("中证指数日线的日期无效") from exc
    if not found:
        raise ProviderError("中证指数在查询区间内没有日行情")
    return found
