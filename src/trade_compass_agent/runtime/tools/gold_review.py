"""Source-bound daily observations and attribution for the HuAn gold ETF."""

from __future__ import annotations

import csv
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from html.parser import HTMLParser
from io import StringIO
import json
import math
import re
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from trade_compass_agent.data import gold_attribution
from trade_compass_agent.data.providers import ProviderError
from trade_compass_agent.data.tencent_provider import TencentProvider
from trade_compass_agent.llm.providers import check_execution_active
from trade_compass_agent.runtime.tools.fetch_url import _decode_body, _fetch_with_redirects

TOOL = "get_gold_etf_review_data"
SYMBOL = "518880"
SHANGHAI = ZoneInfo("Asia/Shanghai")
SGE = "https://www.sge.com.cn/sjzx/quotation_daily_new"
SGE_ETF_NOTICE = "https://www.sge.com.cn/sjzx/goldEtf"
HUAAN = "https://huaan.com.cn/funds/518880/index.shtml"
FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv"
CFETS = "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-fx/RefRateHis"
CFETS_HISTORY = "https://www.chinamoney.com.cn/chinese/homefxrrm/index.html"
PROSPECTUS = "https://www.huaan.com.cn/upload2010/2026/03/17/001306349_f08a4586-e0a9-3a0b-b434-4de5b5fdeb84.pdf"
_ENGLISH_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
PCF = "https://query.sse.com.cn/commonQuery.do"
NAV_HISTORY = "https://api.fund.eastmoney.com/f10/lsjz"
NAV_HISTORY_PAGE = "https://fundf10.eastmoney.com/jjlsjz_518880.html"
LBMA = "https://www.lbma.org.uk/prices-and-data/lbma-precious-metal-prices"
ETF_CLOSE_SOURCE = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
INTERNATIONAL_SPOT_HISTORY = "https://standardbullion.com/api/v1/market/history"
INTERNATIONAL_SPOT_DOCS = "https://standardbullion.com/gold-price-api"
FUND_RETURN_CHART = "https://fund.eastmoney.com/pingzhongdata/518880.js"

SCHEMA = {
    "type": "function", "function": {
        "name": TOOL,
        "description": (
            "Get dated, source-bound data for 518880 gold ETF research and exact calculations for each "
            "supported attribution input. Use for 518880, Au99.99, gold benchmark, CNY FX, ETF NAV and real "
            "yields before trying general web search. For a last-month comparison use a one-month window "
            "ending on the latest verified ETF trading day. Use a separate window if studying a longer period. "
            "Use each measurement's label and unit. ETF exchange prices and fund NAV are distinct. "
            "Each unavailable calculation has its own reason. "
            "Use the results to form your own research judgment. Unavailable attribution has no measured "
            "size or direction; an unequal-time proxy or the residual between two observed returns cannot "
            "quantify a missing component. Keep those judgments open unless independently verified."
        ),
        "parameters": {"type": "object", "properties": {
            "symbol": {"type": "string", "enum": [SYMBOL]},
            "start_date": {"type": "string", "description": "Inclusive YYYY-MM-DD, up to 62 days before end_date"},
            "end_date": {"type": "string", "description": "Inclusive YYYY-MM-DD"},
        }, "required": ["symbol", "start_date", "end_date"], "additionalProperties": False},
    },
}


@dataclass(frozen=True)
class Observation:
    day: date
    value: float
    source_url: str
    observed_at: datetime | None = None
    supporting_source_urls: tuple[str, ...] = ()
    quote_time: str | None = None

    def receipt(self) -> dict:
        result = {"date": self.day.isoformat(), "value": self.value, "source_url": self.source_url,
                  "observed_at": self.observed_at.isoformat() if self.observed_at else None}
        if self.supporting_source_urls:
            result["supporting_source_urls"] = list(self.supporting_source_urls)
        if self.quote_time:
            result["quote_time"] = self.quote_time
        return result


class _TableRows(HTMLParser):
    def __init__(self, text: str) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self.row: list[str] | None = None
        self.cell: list[str] | None = None
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in {"td", "th"} and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in {"td", "th"} and self.row is not None and self.cell is not None:
            self.row.append("".join(self.cell).strip())
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None


def _url(base: str, params: dict) -> str:
    return base + "?" + urlencode(params)


def _read_public(url: str) -> str:
    check_execution_active()
    result = _fetch_with_redirects(url, max_bytes=1_000_000)
    check_execution_active()
    if result.status != 200 or result.truncated:
        raise ProviderError(f"公开数据源响应不可用（HTTP {result.status}）")
    return _decode_body(result.body, result.headers.get("content-type", ""))


def _number(value, *, positive: bool = True) -> float:
    result = float(str(value).replace("￥", "").replace(",", "").strip())
    if not math.isfinite(result) or (positive and result <= 0):
        raise ValueError("数值不在有效范围内")
    return result


def _unique(rows) -> list[Observation]:
    observations = sorted(rows, key=lambda row: row.day)
    if len({row.day for row in observations}) != len(observations):
        raise ValueError("来源包含重复日期")
    if not observations:
        raise ValueError("请求区间没有可核实的观测")
    return observations


def read_sge(start: date, end: date) -> list[Observation]:
    output = []
    chunk_start = start
    # The exchange's first results page contains at most 20 rows.
    while chunk_start <= end:
        chunk_end = min(end, chunk_start + timedelta(days=13))
        url = _url(SGE, {"start_date": chunk_start, "end_date": chunk_end, "inst_ids": "Au99.99"})
        for row in _TableRows(_read_public(url)).rows:
            if len(row) < 6 or row[1] != "Au99.99":
                continue
            day = date.fromisoformat(row[0])
            if chunk_start <= day <= chunk_end and row[5] not in {"", "-"}:
                output.append(Observation(
                    day, _number(row[5]), url, datetime.combine(day, time(15, 30), SHANGHAI),
                ))
        chunk_start = chunk_end + timedelta(days=1)
    return _unique(output)


def read_fred(series: str, start: date, end: date) -> list[Observation]:
    url = _url(FRED, {"id": series, "cosd": start, "coed": end})
    reader = csv.DictReader(StringIO(_read_public(url)))
    if reader.fieldnames != ["observation_date", series]:
        raise ValueError("FRED 返回的序列身份不符")
    output = []
    for row in reader:
        day = date.fromisoformat(row["observation_date"])
        if not start <= day <= end or row[series] in {"", ".", None}:
            continue
        output.append(Observation(day, _number(row[series], positive=series != "DFII10"), url))
    return _unique(output)


def read_international_spot(start: date, end: date) -> list[Observation]:
    # The fixed range gives daily observations. The custom date endpoint may
    # mix intraday points and omit the starting day of a short window.
    url = _url(INTERNATIONAL_SPOT_HISTORY, {"metal": "XAU", "range": "1y"})
    payload = json.loads(_read_public(url))
    if (payload.get("source"), payload.get("metal"), payload.get("unit"), payload.get("grain"),
            payload.get("range")) != (
        "Standard Bullion", "XAU", "USD per troy ounce", "daily", "1y"
    ):
        raise ValueError("国际黄金返回的产品、单位、频率或区间与请求不符")
    rows = []
    for row in payload["points"]:
        day = date.fromisoformat(row["t"][:10])
        if row["t"] != f"{day}T00:00:00Z":
            raise ValueError("国际黄金日线的日期标签无效")
        if start <= day <= end and day.weekday() < 5:
            # Midnight is a date label, not the time of the dealer quote.
            rows.append(Observation(day, _number(row["price"]), url))
    return _unique(rows)


def read_fund_return_chart(start: date, end: date) -> list[Observation]:
    """Normalize the vendor's cumulative fund return curve to a base-100 index."""
    script = _read_public(FUND_RETURN_CHART)
    code = re.search(r'\bvar fS_code\s*=\s*"([0-9]+)"\s*;', script)
    name = re.search(r'\bvar fS_name\s*=\s*"([^"]+)"\s*;', script)
    section = re.search(r'\bvar Data_grandTotal\s*=\s*(\[[^;]*\])\s*;', script)
    if not code or code[1] != SYMBOL or not name or not section:
        raise ValueError("天天基金未返回 518880 的累计收益率")
    fund = [line for line in json.loads(section[1]) if line["name"] == name[1]]
    if len(fund) != 1:
        raise ValueError("天天基金未返回唯一的基金累计收益率曲线")
    rows = []
    for stamp, percent in fund[0]["data"]:
        if type(stamp) is not int or not 0 <= stamp <= 4_102_444_800_000:
            raise ValueError("累计收益率曲线的日期口径不符")
        label = datetime.fromtimestamp(stamp / 1000, SHANGHAI)
        if label.time() != time():
            raise ValueError("累计收益率曲线的日期口径不符")
        day = label.date()
        if start <= day <= end:
            rows.append(Observation(day, _number(100 + _number(percent, positive=False)), FUND_RETURN_CHART))
    return _unique(rows)


def read_cfets_reference(start: date, end: date) -> list[Observation]:
    """Read the market-based CFETS USD/CNY reference published at 15:00 Shanghai."""
    def source_date(day: date) -> str:
        return f"{day.day:02} {_ENGLISH_MONTHS[day.month - 1]} {day.year}"

    url = _url(CFETS, {"lang": "cn", "startDateTool": source_date(start),
                       "endDateTool": source_date(end), "currencyCode": "USD.CNY"})
    payload = json.loads(_read_public(url))
    header, metadata = payload["head"], payload["data"]
    if (str(header.get("rep_code")) != "200" or metadata.get("message")
            or metadata.get("startDateTool") != source_date(start)
            or metadata.get("endDateTool") != source_date(end)):
        raise ProviderError("中国外汇交易中心未返回请求区间的参考汇率")
    rows = []
    for row in payload["records"]:
        day = date.fromisoformat(row["dealDate"])
        if row["ccyPair"] != "USD/CNY" or not start <= day <= end:
            raise ValueError("参考汇率返回的币对或日期与请求不符")
        rate = row["rateOf15hour"]
        if rate not in {"---", "-", "", None}:
            rows.append(Observation(day, _number(rate), url, datetime.combine(day, time(15), SHANGHAI)))
    return _unique(rows)


def _read_reference_file(directory: Path, series: str, start: date, end: date) -> list[Observation]:
    path = directory / f"{series}.csv"
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        required = {"date", "value", "source_url", "observed_at"}
        if set(reader.fieldnames or []) != required:
            raise ValueError("参考序列 CSV 需包含 date,value,source_url,observed_at")
        output = []
        for row in reader:
            day = date.fromisoformat(row["date"])
            if not start <= day <= end:
                continue
            if not row["source_url"].startswith("https://"):
                raise ValueError("参考序列缺少 HTTPS 来源地址")
            stamp = datetime.fromisoformat(row["observed_at"]) if row["observed_at"] else None
            if stamp is not None and stamp.utcoffset() is None:
                raise ValueError("参考序列的观测时刻缺少时区")
            output.append(Observation(day, _number(row["value"]), row["source_url"], stamp))
    return _unique(output)


def read_etf_close(start: date, end: date) -> list[Observation]:
    now = datetime.now(SHANGHAI)
    lookback = (now.date() - start).days + 12
    if lookback > 640:
        raise ValueError("需要有来源的长期场内行情时使用参考序列")
    bars = TencentProvider().get_bars("sh518880", timeframe="1d", limit=max(3, lookback), adjusted=False)
    query_url = _url(ETF_CLOSE_SOURCE, {"param": f"sh518880,day,,,{max(3, lookback)},"})
    rows = []
    for bar in bars:
        stamp = bar.timestamp.replace(tzinfo=SHANGHAI) if bar.timestamp.tzinfo is None else bar.timestamp.astimezone(SHANGHAI)
        if bar.symbol != "sh518880" or bar.adjusted is not False or bar.source != "tencent":
            raise ProviderError("场内收盘序列的标的、来源或复权方式与请求不符")
        if start <= stamp.date() <= end and stamp <= now:
            rows.append(Observation(stamp.date(), _number(bar.close), query_url, stamp))
    return _unique(rows)


def _sse_pcf_nav(start: date, end: date) -> list[Observation]:
    import requests

    params = {"sqlId": "COMMON_SSE_CP_JJLB_ETFJJGK_GGSGSHQD_JBXX_C", "isPagination": "false", "FUNDID2": SYMBOL}
    url = _url(PCF, params)
    response = requests.get(
        url, headers={"Referer": "https://www.sse.com.cn/disclosure/fund/etflist/detail.shtml?fundid=518880"},
        allow_redirects=False, timeout=(3, 6),
    )
    response.raise_for_status()
    if response.status_code != 200:
        raise ProviderError("上交所申赎清单响应状态异常")
    entries = response.json()["result"]
    rows = []
    for row in entries:
        if row["TRADE_CODE"] != SYMBOL:
            raise ValueError("申赎清单返回的基金身份与请求不符")
        day = datetime.strptime(row["PRE_TRADING_DAY"], "%Y%m%d").date()
        if day >= datetime.strptime(row["TRADING_DAY"], "%Y%m%d").date():
            raise ValueError("申赎清单净值日期不合法")
        if start <= day <= end:
            rows.append(Observation(day, _number(row["NAV"]), url))
    return _unique(rows)


_ISSUER_NAV = re.compile(
    r'<div class="fund_infos_bx_t">\s*<ul>\s*'
    r'<li class="li1"><span class="f_333">日期</span><br><span>([0-9-]+)</span></li>\s*'
    r'<li class="li2"><span class="f_333">单位净值</span><br><span>([0-9.]+)</span></li>'
)


def _issuer_nav(start: date, end: date) -> list[Observation]:
    result = _ISSUER_NAV.findall(_read_public(HUAAN))
    if len(result) != 1:
        raise ValueError("华安基金页面缺少唯一的日期和单位净值")
    raw_day, raw_value = result[0]
    day = date.fromisoformat(raw_day)
    return [Observation(day, _number(raw_value), HUAAN)] if start <= day <= end else []


_SOURCE_FAILURES = (OSError, ProviderError, ValueError, KeyError, TypeError)


def _sge_pcf_endpoint(day: date) -> Observation:
    """Read the NAV date inside the notice rather than its publication date."""
    today = datetime.now(SHANGHAI).date()
    for offset in range(1, 9):
        notice_day = day + timedelta(days=offset)
        if notice_day > today:
            break
        if notice_day.weekday() >= 5:
            continue
        listing = _read_public(_url(SGE_ETF_NOTICE, {"start_date": notice_day, "end_date": notice_day}))
        matches = []
        for item in re.findall(r"<tr\b[^>]*>.*?</tr>", listing, re.S):
            if re.search(r">\s*518880\s*</td>", item):
                identity = _TableRows(item).rows[0]
                if identity[1:4] != [notice_day.isoformat(), "上海证券交易所", SYMBOL]:
                    raise ValueError("上金所申赎清单公告日期或基金代码与请求不符")
                matches.extend(re.findall(r'class="detailButton"\s+name="([0-9]+)"', item))
        if not matches:
            continue
        if len(matches) != 1:
            raise ValueError("上金所申赎清单公告不唯一")
        url = _url(SGE_ETF_NOTICE + "Detail", {"id": matches[0]})
        fields = _TableRows(_read_public(url)).rows
        info = {row[0]: row[1] for row in fields if len(row) == 2}
        if (info.get("基金代码"), info.get("上市证券交易所"), info.get("最新公告日期")) != (
            SYMBOL, "上海证券交易所", notice_day.isoformat()
        ):
            raise ValueError("上金所申赎清单详情日期或基金身份与公告不符")
        sections = [index for index, row in enumerate(fields) if row and re.fullmatch(r"[0-9-]+信息内容", row[0])]
        if len(sections) != 2 or fields[sections[0]][0] != f"{day}信息内容":
            raise ValueError("上金所申赎清单未确认请求日的净值")
        values = [row[1] for row in fields[sections[0] + 1:sections[1]]
                  if len(row) == 2 and row[0] == "基金份额净值（单位：元）"]
        if len(values) != 1:
            raise ValueError("上金所申赎清单缺少唯一的基金份额净值")
        return Observation(day, _number(values[0]), url)
    raise ValueError("对应估值日的官方申赎清单尚不可用")


def _verified_fund_return_endpoints(dates, nav) -> list[Observation]:
    if len(dates) != 2:
        raise ValueError("基金总回报需要两个已确认的场内交易日")
    start, end = dates
    issuer = _read_public(HUAAN)
    as_of = _ISSUER_NAV.findall(issuer)
    tables = re.findall(r'<table class="table_fh">.*?</table>', issuer, re.S)
    if (len(as_of) != 1 or date.fromisoformat(as_of[0][0]) < end or len(tables) != 1
            or not re.search(r'\bfundCode\s*=\s*"518880"\s*;', issuer)):
        raise ValueError("无法核实华安的基金身份及分红拆分记录覆盖范围")
    action_rows = _TableRows(tables[0]).rows
    if len(action_rows) < 2 or action_rows[0][:5] != ["年份", "分配方案", "登记日", "除息日", "分配方式"]:
        raise ValueError("无法核实华安的分红拆分记录字段")
    header, *events = action_rows
    for row in events:
        if len(row) != len(header) or not row[1] or not row[4]:
            raise ValueError("华安分红拆分记录不完整")
        if start < date.fromisoformat(row[3]) <= end:
            raise ValueError("区间内有分红或拆分，需要可核实的分红再投资净值")
    verified = []
    for day in dates:
        known = nav.get(day)
        if day.isoformat() == as_of[0][0]:
            row = Observation(day, _number(as_of[0][1]), HUAAN)
        else:
            row = _sge_pcf_endpoint(day)
        if known and known.value != row.value:
            raise ValueError("净值来源在同一估值日存在差异")
        verified.append(Observation(day, row.value, row.source_url, supporting_source_urls=(HUAAN,)))
    return verified


def _vendor_nav(start: date, end: date) -> list[Observation]:
    import requests

    rows = []
    chunk_start = start
    while chunk_start <= end:
        check_execution_active()
        chunk_end = min(end, chunk_start + timedelta(days=13))
        url = _url(NAV_HISTORY, {"fundCode": SYMBOL, "pageIndex": 1, "pageSize": 20,
                                "startDate": chunk_start, "endDate": chunk_end})
        response = requests.get(url, headers={"Referer": NAV_HISTORY_PAGE}, allow_redirects=False, timeout=(3, 6))
        response.raise_for_status()
        if response.status_code != 200:
            raise ProviderError("净值历史响应状态异常")
        payload = response.json()
        entries = payload["Data"]["LSJZList"]
        if payload.get("ErrCode") != 0 or len(entries) != payload.get("TotalCount"):
            raise ProviderError("净值历史响应异常或数据不完整")
        for item in entries:
            day = date.fromisoformat(item["FSRQ"])
            if not chunk_start <= day <= chunk_end or item["NAVTYPE"] != "1":
                raise ValueError("净值历史响应的日期或净值类型与请求不符")
            rows.append(Observation(day, _number(item["DWJZ"]), url))
        chunk_start = chunk_end + timedelta(days=1)
    return _unique(rows)


def _read_nav(start: date, end: date) -> list[Observation]:
    observations = {}
    errors = []
    for acquire in (_issuer_nav, _sse_pcf_nav):
        try:
            for row in acquire(start, end):
                observations.setdefault(row.day, row)
        except _SOURCE_FAILURES as exc:
            check_execution_active()
            errors.append(str(exc))
    if not observations:
        raise ProviderError("；".join(errors) or "区间内没有可核实的净值")
    try:
        history = {row.day: row for row in _vendor_nav(start, end)}
    except _SOURCE_FAILURES:
        check_execution_active()
        return _unique(observations.values())
    same_dates = history.keys() & observations.keys()
    if same_dates and all(history[day].value == observations[day].value for day in same_dates):
        return _unique({**history, **observations}.values())
    return _unique(observations.values())


def _prefer_file(directory, series, start, end, live):
    try:
        return _read_reference_file(directory, series, start, end)
    except FileNotFoundError:
        return live(start, end)


def _from_attribution_feed(acquire):
    try:
        rows = acquire()
        return _unique(
            Observation(row.day, row.value, row.source_url, row.aligned_at,
                        (row.metadata_url,) if row.metadata_url else (), row.quote_time)
            for row in rows
        )
    except (AttributeError, IndexError) as exc:
        raise ValueError("行情或基准数据回执结构异常") from exc


_METRIC_LABELS = {
    "etf_price_return": "ETF 场内未复权收盘价区间涨跌",
    "domestic_gold_return": "Au99.99 收盘区间涨跌",
    "international_gold_return": "国际金价区间涨跌",
    "latest_confirmed_close_premium": "同日收盘折溢价",
    "cfets_1500_fx_reference_return": "中国外汇交易中心 15:00 参考汇率涨跌",
    "close_premium_change": "收盘折溢价区间变动",
    "fund_total_return": "基金区间总回报",
    "fund_tracking_difference": "含收益净值相对正式基准的区间偏离",
    "fx_contribution_to_cny_gold": "汇率对人民币计价黄金收益的贡献（同一时点对齐）",
}


def _calculation(metric: str, unit: str, row_groups, dates, calc):
    if not dates or any(day not in series for day in dates for series in row_groups):
        return {"metric": metric, "unit": unit, "data_status": "unavailable", "value": None,
                "reason": "一个或多个序列缺少同日输入"}
    operands = [[series[day] for day in dates] for series in row_groups]
    value = calc(operands)
    if value is None:
        return {"metric": metric, "unit": unit, "data_status": "unavailable", "value": None,
                "reason": "输入观测时刻或口径不一致"}
    from_return_chart = any(row.source_url == FUND_RETURN_CHART for group in operands for row in group)
    return {"metric": metric, "unit": unit, "data_status": "available",
            "value": round(value, 2) if from_return_chart else value,
            "operands": [[row.receipt() for row in series] for series in operands]}


def _growth(first: Observation, last: Observation) -> float:
    return last.value / first.value - 1


def _aligned_fx_contribution(groups):
    foreign, fx, domestic = groups
    if any(len({row.observed_at for row in sample}) != 1 or sample[0].observed_at is None
           for sample in zip(foreign, fx, domestic, strict=True)):
        return None
    return (1 + _growth(*foreign)) * _growth(*fx) * 100


def _explain_missing_attribution(calculations, endpoints, international, fx, gold, fund, benchmark):
    if not endpoints:
        return
    by_metric = {row["metric"]: row for row in calculations}
    fx_result = by_metric["fx_contribution_to_cny_gold"]
    if fx_result["value"] is None:
        missing = []
        for rows, label in (
            (international, "15:30 国际现货金价"), (fx, "15:30 在岸 USD/CNY"),
            (gold, "上金所 Au99.99 收盘价"),
        ):
            days = [day.isoformat() for day in endpoints if day not in rows or
                    rows[day].observed_at != datetime.combine(day, time(15, 30), SHANGHAI)]
            if days:
                missing.append(f"{label}（{'、'.join(days)}）")
        if missing:
            fx_result["reason"] = "缺少 " + "、".join(missing)
    tracking = by_metric["fund_tracking_difference"]
    if tracking["value"] is None:
        missing = []
        for rows, label in ((fund, "已核实的 518880 总回报输入"), (benchmark, "华安正式基准")):
            days = [day.isoformat() for day in endpoints if day not in rows]
            if days:
                missing.append(f"{label}（{'、'.join(days)}）")
        if missing:
            tracking["reason"] = "缺少 " + "、".join(missing)


def tool_gold_etf_review_data(stack, *, symbol: str, start_date: str, end_date: str) -> str:
    start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if symbol != SYMBOL or not 0 <= (end - start).days <= 62 or end > datetime.now(SHANGHAI).date():
        raise ValueError("此工具支持 518880，日期必须为不超过 62 天的已发生区间")
    directory = stack.config.data_dir / "market_reference" / SYMBOL
    sources = {
        "etf_close_cny_per_share": lambda: _prefer_file(directory, "etf_close", start, end, read_etf_close),
        "domestic_gold_cny_per_gram": lambda: read_sge(start, end),
        "cfets_1500_fx_reference_cny_per_usd": lambda: read_cfets_reference(start, end),
        "fx_reference_cny_per_usd": lambda: read_fred("DEXCHUS", start, end),
        "broad_dollar_index": lambda: read_fred("DTWEXBGS", start, end),
        "real_yield_percent": lambda: read_fred("DFII10", start, end),
        "etf_nav_cny_per_share": lambda: _prefer_file(directory, "etf_nav", start, end, _read_nav),
        "international_gold_usd_per_oz": lambda: _prefer_file(
            directory, "international_gold", start, end, read_international_spot),
        "verified_etf_total_return_nav": lambda: _read_reference_file(directory, "etf_total_return_nav", start, end),
    }

    def guarded(acquire):
        check_execution_active()
        try:
            rows = acquire()
        except FileNotFoundError:
            return [], "未配置有权使用的历史序列"
        except _SOURCE_FAILURES as exc:
            check_execution_active()
            return [], (str(exc).splitlines() or [type(exc).__name__])[0][:160]
        return rows, None

    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = {key: pool.submit(copy_context().run, guarded, acquire) for key, acquire in sources.items()}
        loaded = {key: future.result() for key, future in futures.items()}
    check_execution_active()
    series = {key: {row.day: row for row in rows} for key, (rows, _) in loaded.items()}
    close = series["etf_close_cny_per_share"]
    nav = series["etf_nav_cny_per_share"]
    gold = series["domestic_gold_cny_per_gram"]
    international = series["international_gold_usd_per_oz"]
    dates = list(close)
    endpoints = (dates[0], dates[-1]) if len(dates) >= 2 else ()
    def for_endpoints(acquire):
        if not endpoints:
            raise ValueError("缺少两个 ETF 交易日端点")
        return _from_attribution_feed(lambda: acquire(endpoints))

    def gold_for_attribution():
        if endpoints and all(day in international and international[day].observed_at ==
                             datetime.combine(day, time(15, 30), SHANGHAI) for day in endpoints):
            return [international[day] for day in endpoints]
        return for_endpoints(gold_attribution.read_gold_at_sge_close)

    attribution_sources = {
        "aligned_international_gold_usd_per_oz": gold_for_attribution,
        "aligned_fx_cny_per_usd": lambda: _prefer_file(
            directory, "aligned_fx", start, end, lambda *_: for_endpoints(gold_attribution.read_onshore_fx_at_sge_close)),
        "official_benchmark_total_return": lambda: _prefer_file(
            directory, "official_benchmark_total_return", start, end,
            lambda *_: for_endpoints(lambda days: gold_attribution.read_official_fund_benchmark(symbol, days))),
    }
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {key: pool.submit(copy_context().run, guarded, acquire) for key, acquire in attribution_sources.items()}
        for key, future in futures.items():
            loaded[key] = future.result()
            series[key] = {row.day: row for row in loaded[key][0]}
    check_execution_active()
    paired_nav_dates = sorted(close.keys() & nav.keys())
    premium_date = paired_nav_dates[-1:] if paired_nav_dates else ()
    cfets = series["cfets_1500_fx_reference_cny_per_usd"]
    has_fund_file = (directory / "etf_total_return_nav.csv").is_file()
    if endpoints and not has_fund_file:
        loaded["verified_etf_total_return_nav"] = guarded(lambda: _verified_fund_return_endpoints(endpoints, nav))
        series["verified_etf_total_return_nav"] = {row.day: row for row in loaded["verified_etf_total_return_nav"][0]}
    verified_fund = series["verified_etf_total_return_nav"]
    loaded["etf_total_return_nav"] = loaded["verified_etf_total_return_nav"]
    if not verified_fund and not has_fund_file:
        loaded["etf_total_return_nav"] = guarded(lambda: read_fund_return_chart(start, end))
    check_execution_active()
    series["etf_total_return_nav"] = {row.day: row for row in loaded["etf_total_return_nav"][0]}
    fund_return = series["etf_total_return_nav"]
    benchmark = series["official_benchmark_total_return"]
    fx = series["aligned_fx_cny_per_usd"]
    aligned_gold = series["aligned_international_gold_usd_per_oz"]
    calculations = [
        _calculation("etf_price_return", "%", [close], endpoints, lambda x: 100 * _growth(*x[0])),
        _calculation("domestic_gold_return", "%", [gold], endpoints, lambda x: 100 * _growth(*x[0])),
        _calculation("international_gold_return", "%", [international], endpoints, lambda x: 100 * _growth(*x[0])),
        _calculation("latest_confirmed_close_premium", "%", [close, nav], premium_date,
                     lambda x: 100 * (x[0][0].value / x[1][0].value - 1)),
        _calculation("cfets_1500_fx_reference_return", "%", [cfets], endpoints, lambda x: 100 * _growth(*x[0])),
        _calculation("close_premium_change", "pp", [close, nav], endpoints,
                     lambda x: 100 * (x[0][1].value / x[1][1].value - x[0][0].value / x[1][0].value)),
        _calculation("fund_total_return", "%", [fund_return], endpoints, lambda x: 100 * _growth(*x[0])),
        _calculation("fund_tracking_difference", "pp",
                     [verified_fund, benchmark], endpoints,
                     lambda x: 100 * (_growth(*x[0]) - _growth(*x[1]))),
        _calculation("fx_contribution_to_cny_gold", "pp",
                     [aligned_gold, fx, gold], endpoints, _aligned_fx_contribution),
    ]
    for row in calculations:
        row["label"] = _METRIC_LABELS[row["metric"]]
    _explain_missing_attribution(calculations, endpoints, aligned_gold, fx, gold, verified_fund, benchmark)
    series_receipts = {}
    for key, (rows, error) in loaded.items():
        series_receipts[key] = ({"data_status": "unavailable", "reason": error} if error else {
            "data_status": "available", "observations": len(rows),
            "covers_etf_endpoints": bool(endpoints) and all(day in series[key] for day in endpoints),
            "first": rows[0].receipt(), "last": rows[-1].receipt()})
    if any(c["data_status"] != "available" for c in calculations if c["metric"] != "cfets_1500_fx_reference_return"):
        result_status = "partial"
    else:
        result_status = "available"
    return json.dumps({
        "symbol": f"SH:{SYMBOL}", "start_date": start_date, "end_date": end_date, "data_status": result_status,
        "status": "partial" if result_status == "partial" else "ok",
        "series": series_receipts, "calculations": calculations,
        "coverage_notes": [
            "中国外汇交易中心 15:00 参考汇率只用于描述窗口内汇率背景。上金所日盘 15:30 收盘，二者时点不同。",
            "FRED DEXCHUS 为纽约中午参考汇率，独立展示，不能代替跨市场同一时刻的归因汇率。",
            "场内价格涨跌按未复权收盘价计算，基金净值和基金总回报分别有独立的数据来源。汇率贡献衡量人民币计价黄金收益，不代表基金净值归因。",
            "盘中 IOPV 与日终基金净值不同。本工具只计算已核对同一交易日的收盘折溢价。",
            "Standard Bullion 日线是美元计价的批发现货参考，日标签不代表报价时刻，也不代表 LBMA 定盘价。",
            "授权的国际现货分钟线使用 15:30 已闭合的价格。在岸汇率取截至 15:30 的前一分钟内最后一笔买卖中点，回执保留实际报价时间。",
            "汇率贡献以起点汇率保持不变为对照，衡量对美元现货金折算人民币收益的影响。",
            "天天基金累计收益率曲线可换算区间总回报，原始曲线只保留两位小数。不要把它称为华安披露的复权单位净值。",
            "带华安分红记录支持链接的基金总回报，以两端官方单位净值计算，华安披露期间未发生分红或拆分。",
            "基金跟踪偏离只使用已核实的基金总回报与正式基准。Au99.99 日收盘作为境内现货观察序列。",
            "未取得对齐输入的因素，贡献的方向和大小均无法量化。两条走势的差额不能单独证明某项归因。",
            "DTWEXBGS 是美联储广义美元指数。它的最后公布日独立于 ETF 收盘日。",
        ],
        "reference_links": {"fund_issuer": HUAAN, "fund_prospectus": PROSPECTUS, "international_licensing": LBMA,
                            "international_spot": INTERNATIONAL_SPOT_DOCS,
                            "cfets_reference_history": CFETS_HISTORY,
                            "fomc_calendar": "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
                            "bls_calendar": "https://www.bls.gov/schedule/"},
    }, ensure_ascii=False)


def report_facts(receipt: dict, receipt_id: str):
    """Bind published numerical facts to the exact dated source operands."""
    from hashlib import sha256
    from trade_compass_agent.runtime.bot_report_contract import Fact

    if receipt.get("symbol") != f"SH:{SYMBOL}":
        return
    for index, result in enumerate(receipt.get("calculations", [])):
        metric = result.get("metric")
        if metric not in _METRIC_LABELS or result.get("data_status") != "available":
            continue
        number = result.get("value")
        if type(number) not in {int, float} or not math.isfinite(number):
            continue
        operands = result["operands"]
        from_return_chart = any(row["source_url"] == FUND_RETURN_CHART for group in operands for row in group)
        first, last = operands[0][0]["date"], operands[0][-1]["date"]
        if first != last:
            label = f"{_METRIC_LABELS[metric]}（{first} 至 {last}）"
        else:
            label = _METRIC_LABELS[metric]
        unit = "%" if result["unit"] == "%" else "个百分点"
        pointer = f"/calculations/{index}/value"
        fact_id = sha256((receipt_id + pointer).encode()).hexdigest()[:24]
        yield Fact(
            fact_id, receipt_id, pointer, SYMBOL, "", metric, label, str(number), unit, last,
            "percentage", "黄金 ETF 复盘计算",
            scope=json.dumps({"operands": operands}, ensure_ascii=False),
            display_decimals=2 if from_return_chart else 4 if unit == "%" else None,
        )
