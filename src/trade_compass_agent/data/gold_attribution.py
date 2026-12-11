"""Read-only history feeds for gold attribution."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from math import isfinite
import os
import re
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests

from trade_compass_agent.data.providers import ProviderError
from trade_compass_agent.llm.providers import check_execution_active

SHANGHAI = ZoneInfo("Asia/Shanghai")
GOLDPRICE = "https://api.goldprice.dev/v1/bars"
LSEG_TOKEN = "https://api.refinitiv.com/auth/oauth2/v2/token"
LSEG_EVENTS = "https://api.refinitiv.com/data/historical-pricing/v1/views/events/CNY%3DCFXS"
INVESTODAY = "https://data-api.investoday.net/data/fund"


@dataclass(frozen=True)
class RetrievedValue:
    day: date
    value: float
    source_url: str
    aligned_at: datetime | None = None
    quote_time: str | None = None
    metadata_url: str | None = None


def _read_json(provider: str, method: str, url: str, **kwargs):
    check_execution_active()
    try:
        response = requests.request(method, url, timeout=(4, 8), allow_redirects=False, **kwargs)
    except requests.RequestException as exc:
        raise ProviderError(f"{provider} 连接失败（{type(exc).__name__}）") from exc
    check_execution_active()
    if response.status_code in {401, 403}:
        raise ProviderError(f"{provider} 未获此数据的读取权限（HTTP {response.status_code}）")
    if response.status_code != 200:
        raise ProviderError(f"{provider} 数据请求失败（HTTP {response.status_code}）")
    try:
        return response.json()
    except ValueError as exc:
        raise ProviderError(f"{provider} 未返回有效的数据响应") from exc


def _required_key(name: str, label: str) -> str:
    key = os.environ.get(name, "").strip()
    if not key:
        raise ProviderError(f"{label} 尚未配置只读数据权限")
    return key


def _positive(value) -> float:
    number = float(value)
    if not isfinite(number) or number <= 0:
        raise ValueError("历史报价无有效价格")
    return number


def _utc(stamp: datetime) -> str:
    return stamp.astimezone(timezone.utc).isoformat()


def _parse_time(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("历史报价缺少时区")
    return stamp


def _cutoff(day: date) -> datetime:
    return datetime.combine(day, time(15, 30), SHANGHAI)


def _quote_timestamp(value: str) -> tuple[datetime, int]:
    fraction = re.search(r"[.,](\d+)(?:Z|[+-])", value)
    nanos = fraction[1] if fraction else ""
    if len(nanos) > 9:
        raise ValueError("在岸报价时间精度不受支持")
    return _parse_time(value), int(nanos[6:].ljust(3, "0"))


def read_gold_at_sge_close(days: tuple[date, ...]) -> list[RetrievedValue]:
    key = _required_key("GOLDPRICE_API_KEY", "国际现货黄金分钟行情")
    observations = []
    for day in days:
        cutoff = _cutoff(day)
        start = cutoff - timedelta(minutes=1)
        url = GOLDPRICE + "?" + urlencode({
            "symbol": "XAU-USD-SPOT", "interval": "1m", "from": _utc(start), "to": _utc(cutoff), "limit": 4,
        })
        payload = _read_json("goldprice.dev", "GET", url, headers={"X-API-Key": key})
        if (payload.get("symbol"), payload.get("interval")) != ("XAU-USD-SPOT", "1m"):
            raise ValueError("国际黄金历史行情的现货标的或分钟周期不匹配")
        matches = [row for row in payload["bars"] if _parse_time(row["bar_start"]) == start]
        if len(matches) != 1 or matches[0].get("is_closed") is not True:
            raise ValueError(f"{day} 缺少在 15:30 结束的已闭合 XAU/USD 分钟行情")
        observations.append(RetrievedValue(day, _positive(matches[0]["close"]), url, cutoff))
    return observations


def read_onshore_fx_at_sge_close(days: tuple[date, ...]) -> list[RetrievedValue]:
    client_id = _required_key("LSEG_CLIENT_ID", "在岸 USD/CNY 历史报价")
    secret = _required_key("LSEG_CLIENT_SECRET", "在岸 USD/CNY 历史报价")
    access = _read_json("LSEG 认证", "POST", LSEG_TOKEN, data={
        "grant_type": "client_credentials", "client_id": client_id, "client_secret": secret, "scope": "trapi",
    }).get("access_token")
    if not isinstance(access, str) or not access:
        raise ProviderError("LSEG 未返回历史行情访问凭证")
    observations = []
    for day in days:
        cutoff = _cutoff(day)
        start = cutoff - timedelta(minutes=1)
        url = LSEG_EVENTS + "?" + urlencode({
            "start": _utc(start), "end": _utc(cutoff), "eventTypes": "quote",
            "fields": "BID,ASK", "count": 500,
        })
        payload = _read_json("LSEG 历史报价", "GET", url, headers={"Authorization": f"Bearer {access}"})
        if not isinstance(payload, list) or len(payload) != 1:
            raise ValueError("LSEG 未返回唯一的在岸报价序列")
        block = payload[0]
        if block.get("universe", {}).get("ric") != "CNY=CFXS":
            raise ValueError("LSEG 返回的在岸人民币报价代码不匹配")
        names = [column["name"] for column in block["headers"]]
        timestamp_index, bid_index, ask_index = (names.index(name) for name in ("DATE_TIME", "BID", "ASK"))
        rows = block["data"]
        if len(rows) >= 500:
            raise ValueError(f"{day} 在岸报价超过单次完整回执范围")
        prices = {}
        for row in rows:
            source_time = row[timestamp_index]
            stamp = _quote_timestamp(source_time)
            if not (start, 0) <= stamp <= (cutoff, 0) or row[bid_index] is None or row[ask_index] is None:
                continue
            bid, ask = _positive(row[bid_index]), _positive(row[ask_index])
            if bid <= ask:
                prices.setdefault(stamp, {})[(bid + ask) / 2] = source_time
        if not prices or len(prices[max(prices)]) != 1:
            raise ValueError(f"{day} 15:30 前一分钟缺少唯一可核实的在岸 USD/CNY 买卖报价")
        latest = max(prices)
        (midpoint, source_time), = prices[latest].items()
        observations.append(RetrievedValue(day, midpoint, url, cutoff, source_time))
    return observations


def _investoday_rows(key: str, path: str, parameters: dict) -> list[dict]:
    result = _read_json("今日投资", "POST", INVESTODAY + path, headers={"apiKey": key}, json={
        **parameters, "pageNum": 1, "pageSize": 500,
    })
    code = result.get("code")
    if code != 0:
        safe_code = str(code) if type(code) is int else "无有效状态码"
        raise ProviderError(f"今日投资未返回可用基准数据（{safe_code}）")
    rows = result["data"]
    if not isinstance(rows, list) or len(rows) >= 500 or result.get("totalCount", len(rows)) > len(rows):
        raise ValueError("今日投资基准回执不完整")
    return rows


def read_official_fund_benchmark(symbol: str, days: tuple[date, ...]) -> list[RetrievedValue]:
    key = _required_key("INVESTODAY_API_KEY", "基金正式业绩基准")
    earliest, latest = min(days), max(days)
    dates = {"beginDate": earliest.isoformat(), "endDate": latest.isoformat()}
    configuration = _investoday_rows(key, "/performance-benchmarks", {**dates, "fundCode": symbol})
    if len(configuration) != 1:
        raise ValueError(f"今日投资未确认 {symbol} 在整个区间采用单一正式基准")
    benchmark = configuration[0]
    code = benchmark.get("indexCode")
    if (benchmark.get("fundCode") != symbol or not isinstance(code, str) or not code
            or date.fromisoformat(benchmark["startDate"]) > earliest
            or (benchmark.get("endDate") and date.fromisoformat(benchmark["endDate"]) < latest)
            or _positive(benchmark["benchmarkWeightPct"]) != 100
            or benchmark.get("benchmarkRateName")
            or benchmark.get("benchmarkRatePct") not in (None, 0, "", "0")):
        raise ValueError(f"今日投资未确认 {symbol} 在整个区间采用权重为 100% 的单一正式基准")
    rows = _investoday_rows(key, "/perf-benchmark-quote", {**dates, "benchmarkIndexCode": code})
    if any(row.get("benchmarkIndexCode") != code for row in rows):
        raise ValueError("今日投资历史行情与基金正式基准代码不匹配")
    prices = {}
    for row in rows:
        day = date.fromisoformat(row["date"])
        if day in prices or not earliest <= day <= latest:
            raise ValueError("正式基准返回重复日期或区间外数据")
        prices[day] = _positive(row["closePrice"])
    if not all(day in prices for day in days):
        raise ValueError("正式基准日线缺少复盘交易日端点")
    quote_url = INVESTODAY + "/perf-benchmark-quote?" + urlencode({**dates, "benchmarkIndexCode": code})
    mapping_url = INVESTODAY + "/performance-benchmarks?" + urlencode({**dates, "fundCode": symbol})
    return [RetrievedValue(day, prices[day], quote_url, metadata_url=mapping_url) for day in days]
