"""Dated public listings for the premarket brief, scoped locally to watched stocks."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, time
from time import monotonic
from typing import Literal
from zoneinfo import ZoneInfo

import requests

from trade_compass_agent.config import DataConfig
from trade_compass_agent.data import issuer_calendar
from trade_compass_agent.data.network import rate_limit_domain
from trade_compass_agent.data.providers import ProviderError, split_symbol
from trade_compass_agent.data.suspensions import stock_exchange
from trade_compass_agent.llm.providers import _remaining_request_time, check_execution_active

SHANGHAI = ZoneInfo("Asia/Shanghai")
CNINFO = "https://www.cninfo.com.cn/new/information"
APPOINTMENTS = "https://www.cninfo.com.cn/new/commonUrl?url=data/yuyuepilu"
SHENZHEN_CALENDAR = "https://www.cninfo.com.cn/new/commonUrl?url=disclosure/tradingTips"
DATA_CENTER = "https://datacenter-web.eastmoney.com/api/data/v1/get"
DIVIDENDS = "https://data.eastmoney.com/yjfp/"
UNLOCKS = "https://emdata.eastmoney.com/xsjj/index.html"
_BOARDS = {"shmb": ("sh", ("600", "601", "603", "605")), "shkcp": ("sh", ("688",)),
           "szmb": ("sz", ("000", "001", "002", "003")), "szcn": ("sz", ("300", "301"))}
_BOARD_LABELS = {"shmb": "沪市主板", "shkcp": "科创板", "szmb": "深市主板", "szcn": "创业板"}
_MEMO_KINDS = {"076015": "dividend_record", "076016": "dividend_ex"}
_KIND_LABELS = {"report_due": "预约披露财报", "report_disclosed": "财报已披露", "unlock": "限售股上市流通",
                "dividend_record": "分红股权登记", "dividend_ex": "除权除息"}
_GAP_LABELS = {"unavailable": "来源暂不可读", "partial": "分页或返回记录不完整", "unconfirmed": "空返回，覆盖待核对",
               "unsupported": "来源未覆盖", "sample": "样本模式", "historical": "缺少当日留存快照",
               "permission_denied": "接口权限未开通", "missing_credential": "缺少 Tushare 凭据"}
_TUSHARE = "Tushare Pro"
_TUSHARE_QUERIES = {
    "report_due": ("disclosure_date", "pre_date", "https://tushare.pro/document/2?doc_id=162", 6000),
    "report_disclosed": ("disclosure_date", "actual_date", "https://tushare.pro/document/2?doc_id=162", 6000),
    "dividend_record": ("dividend", "record_date", "https://tushare.pro/document/2?doc_id=103", 2000),
    "dividend_ex": ("dividend", "ex_date", "https://tushare.pro/document/2?doc_id=103", 2000),
    "unlock": ("share_float", "float_date", "https://tushare.pro/document/2?doc_id=160", 6000),
}
_REPORT_KINDS = {"report_due", "report_disclosed"}
_TUSHARE_EXTRA_FIELDS = {"report_due": ("end_date", "actual_date"), "report_disclosed": ("end_date",),
                        "dividend_record": ("div_proc",), "dividend_ex": ("div_proc",)}
CalendarState = Literal["read", "partial", "unavailable", "unconfirmed", "unsupported", "permission_denied", "missing_credential"]


@dataclass(frozen=True, order=True)
class CalendarEvent:
    security: str
    kind: str
    day: str
    source: str
    source_url: str
    period: str = ""


@dataclass(frozen=True)
class CalendarCoverage:
    category: str
    scope: str
    source_url: str
    state: CalendarState
    period: str = ""


class CalendarGap(Exception):
    def __init__(self, state: Literal["partial", "unavailable", "unconfirmed"]):
        super().__init__(state)
        self.state = state


def _request(url: str, source_url: str, deadline: float, *, params=None, form=None):
    check_execution_active()
    if monotonic() >= deadline:
        raise CalendarGap("unavailable")
    rate_limit_domain(url)
    remaining = min(deadline - monotonic(), _remaining_request_time() or 5, 5)
    if remaining <= 0:
        raise CalendarGap("unavailable")
    try:
        result = requests.request(
            "GET" if form is None else "POST", url, params=params, data=form,
            headers={"Referer": source_url, "User-Agent": "Mozilla/5.0"}, timeout=remaining,
            allow_redirects=False,
        )
        if result.status_code != 200:
            raise CalendarGap("unavailable")
        return result.json()
    except (requests.RequestException, ValueError) as exc:
        raise CalendarGap("unavailable") from exc


def _date_field(row, name: str) -> str:
    raw = row.get(name)
    if raw in (None, ""):
        return ""
    if not isinstance(raw, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d(?: 00:00:00)?", raw):
        raise CalendarGap("partial")
    try:
        return date.fromisoformat(raw[:10]).isoformat()
    except ValueError as exc:
        raise CalendarGap("partial") from exc


def _collect_appointments(day: str, boards, deadline: float, events, coverage):
    try:
        periods = _request(f"{CNINFO}/getSelectData", APPOINTMENTS, deadline, form={"rows": 4})
        if not isinstance(periods, list) or not 1 <= len(periods) <= 4 or not all(isinstance(row, dict) for row in periods):
            raise CalendarGap("unconfirmed")
        period_dates = [_date_field(row, "value0") for row in periods]
        if len(set(period_dates)) != len(period_dates) or any(not p or p[5:] not in {"03-31", "06-30", "09-30", "12-31"} for p in period_dates):
            raise CalendarGap("partial")
    except CalendarGap as exc:
        scope = "、".join(_BOARD_LABELS[board] for board in boards)
        coverage.append(CalendarCoverage("财报预约", scope, APPOINTMENTS, exc.state))
        return

    for period in period_dates:
        for board, targets in boards.items():
            start = len(events)
            try:
                _appointment_pages(day, period, board, targets, deadline, events)
                state = "read"
            except CalendarGap as exc:
                state = "partial" if len(events) > start else exc.state
            coverage.append(CalendarCoverage("财报预约", _BOARD_LABELS[board], APPOINTMENTS, state, period))


def _appointment_pages(day: str, period: str, board: str, targets, deadline: float, events):
    market, prefixes = _BOARDS[board]
    seen = set()
    baseline = None
    for page in range(1, 9):
        value = _request(f"{CNINFO}/getPrbookInfo", APPOINTMENTS, deadline, form={
            "sectionTime": period.replace("-", ""), "firstTime": day, "lastTime": "", "market": board,
            "stockCode": "", "isDesc": "false", "pagenum": page,
        })
        if not isinstance(value, dict):
            raise CalendarGap("partial")
        count, pages, rows = value.get("totalRows"), value.get("totalPages"), value.get("prbookinfos")
        if (type(count) is not int or count < 0 or type(pages) is not int or pages != (count + 9) // 10
                or value.get("hasNextPage") is not (page < pages) or (baseline is not None and baseline != count)):
            raise CalendarGap("partial")
        if count == 0 and rows in (None, []):
            return
        if not isinstance(rows, list) or len(rows) != min(10, count - (page - 1) * 10):
            raise CalendarGap("partial")
        baseline = count
        for row in rows:
            code = row.get("seccode") if isinstance(row, dict) else None
            if (not isinstance(code, str) or not re.fullmatch(r"\d{6}", code) or not code.startswith(prefixes)
                    or code in seen or _date_field(row, "f001d_0102") != period):
                raise CalendarGap("partial")
            seen.add(code)
            last = next((_date_field(row, field) for field in ("f005d_0102", "f004d_0102", "f003d_0102", "f002d_0102") if row.get(field)), "")
            actual = _date_field(row, "f006d_0102")
            if last != day:
                raise CalendarGap("partial")
            if code in targets and actual in ("", day):
                events.append(CalendarEvent(f"{code}.{market.upper()}", "report_disclosed" if actual else "report_due",
                                            day, "巨潮预约披露", APPOINTMENTS, period))
        if page == pages:
            return
    raise CalendarGap("partial")


def _shenzhen_dividends(day: str, targets, deadline: float, events, coverage):
    try:
        value = _request(f"{CNINFO}/memoQuery", SHENZHEN_CALENDAR, deadline, params={"queryDate": day}, form={})
        listing = value.get("clusterSRTbTrade0112") if isinstance(value, dict) else None
        if not isinstance(listing, dict) or listing.get("queryDate") != day or listing.get("message"):
            raise CalendarGap("unconfirmed")
        groups = listing.get("srTbTrade0112s")
        if not isinstance(groups, list) or not all(isinstance(group, dict) for group in groups):
            raise CalendarGap("partial")
        relevant = {}
        for group in groups:
            code = group.get("tradingTipsCode")
            if isinstance(code, str) and code in _MEMO_KINDS:
                if code in relevant:
                    raise CalendarGap("partial")
                relevant[code] = group
        if set(relevant) != set(_MEMO_KINDS):
            raise CalendarGap("partial")
        for category, group in relevant.items():
            rows = group.get("tbTrade0112s")
            if rows is None and "tbTrade0112s" in group:
                continue
            if not isinstance(rows, list):
                raise CalendarGap("partial")
            for row in rows:
                symbol = row.get("obSeccode0110") if isinstance(row, dict) else None
                if not isinstance(symbol, str):
                    raise CalendarGap("partial")
                if symbol not in targets or row.get("f006v0110") != "A股":
                    continue
                stamp = row.get("f003d0110")
                if (row.get("f001v0110") != category or row.get("obIsvalid0110") != "1"
                        or type(stamp) is not int or not 0 < stamp < 4102444800000
                        or datetime.fromtimestamp(stamp / 1000, SHANGHAI).date().isoformat() != day):
                    raise CalendarGap("partial")
                events.append(CalendarEvent(f"{symbol}.SZ", _MEMO_KINDS[category], day, "巨潮深市日历", SHENZHEN_CALENDAR))
        state = "read"
    except CalendarGap as exc:
        state = exc.state
    coverage.append(CalendarCoverage("分红登记、除权除息", "深市 A 股", SHENZHEN_CALENDAR, state))


def _eastmoney_pages(day: str, kind: str, report: str, field: str, source_url: str, targets, deadline, events):
    count_before = None
    previous_page = ()
    for page in range(1, 5):
        value = _request(DATA_CENTER, source_url, deadline, params={
            "reportName": report, "filter": f"({field}='{day}')", "columns": "ALL", "source": "WEB", "client": "WEB",
            "pageNumber": page, "pageSize": 100, "sortColumns": "SECURITY_CODE", "sortTypes": 1,
        })
        if not isinstance(value, dict):
            raise CalendarGap("partial")
        if page == 1 and value.get("success") is False and value.get("code") == 9201 and value.get("result") is None:
            raise CalendarGap("unconfirmed")
        result = value.get("result")
        if value.get("success") is not True or value.get("code") != 0 or not isinstance(result, dict):
            raise CalendarGap("unavailable")
        count, pages, rows = result.get("count"), result.get("pages"), result.get("data")
        if (type(count) is not int or count <= 0 or type(pages) is not int or pages != (count + 99) // 100
                or (count_before is not None and count_before != count)
                or not isinstance(rows, list) or len(rows) != min(100, count - (page - 1) * 100)):
            raise CalendarGap("partial")
        count_before = count
        codes = []
        for row in rows:
            code = row.get("SECURITY_CODE") if isinstance(row, dict) else None
            if not isinstance(code, str) or _date_field(row, field) != day:
                raise CalendarGap("partial")
            security = row.get("SECUCODE")
            if not isinstance(security, str) or not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", security) or security[:6] != code:
                raise CalendarGap("partial")
            codes.append(security)
            if security not in targets or (kind != "unlock" and row.get("ASSIGN_PROGRESS") != "实施分配"):
                continue
            events.append(CalendarEvent(security, kind, day, "东方财富", source_url))
        if tuple(codes) == previous_page or (previous_page and previous_page[-1][:6] > codes[0][:6]):
            raise CalendarGap("partial")
        previous_page = tuple(codes)
        if page == pages:
            return
    raise CalendarGap("partial")


def _tushare_event(row, kind, day, targets, url):
    code = row["ts_code"]
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", code):
        raise ValueError("invalid Tushare security")
    if code not in targets:
        return None
    period = ""
    if kind in _REPORT_KINDS:
        fiscal = row["end_date"]
        if not isinstance(fiscal, str) or not re.fullmatch(r"[0-9]{8}", fiscal):
            raise ValueError("invalid Tushare report period")
        period = date.fromisoformat(fiscal).isoformat()
        if period >= day or period[5:] not in {"03-31", "06-30", "09-30", "12-31"}:
            raise ValueError("invalid Tushare report period")
        if kind == "report_due" and row["actual_date"] not in (None, ""):
            actual = row["actual_date"]
            if not isinstance(actual, str) or not re.fullmatch(r"[0-9]{8}", actual):
                raise ValueError("invalid Tushare disclosure date")
            date.fromisoformat(actual)
            return None  # The actual-disclosure query owns completed reports.
    elif kind != "unlock":
        stage = row["div_proc"]
        if not isinstance(stage, str) or not stage.strip():
            raise ValueError("missing Tushare dividend stage")
        if stage != "实施":
            return None
    return CalendarEvent(code, kind, day, _TUSHARE, url, period)


def _collect_tushare(day, targets, data):
    from trade_compass_agent.data.tushare_provider import TushareAPIError, query_tushare

    token = os.getenv(data.tushare_token_env, "").strip()
    date_key = day.replace("-", "")
    deadline = monotonic() + 18
    events, coverage = [], []
    for kind, (api, date_field, url, limit) in _TUSHARE_QUERIES.items():
        parent = _remaining_request_time()
        timeout = min(deadline - monotonic(), parent if parent is not None else 5, 5)
        state = "missing_credential" if not token else "unavailable"
        if token and timeout > 0:
            params = {"start_date": date_key, "end_date": date_key} if kind == "unlock" else {date_field: date_key}
            fields = ("ts_code", date_field, *_TUSHARE_EXTRA_FIELDS.get(kind, ()))
            try:
                frame = query_tushare(api, token=token, timeout=timeout, fields=",".join(fields), **params)
            except TushareAPIError as exc:
                if exc.code == 40203:
                    state = "permission_denied"
            except ProviderError:
                pass
            else:
                check_execution_active()
                if not frame.columns.is_unique or not set(fields).issubset(frame.columns):
                    state = "partial"
                else:
                    state = "unconfirmed" if frame.empty else "partial" if len(frame) >= limit else "read"
                    for row in frame.loc[:, list(fields)].head(limit).to_dict(orient="records"):
                        try:
                            if row[date_field] != date_key:
                                raise ValueError("Tushare returned a different day")
                            event = _tushare_event(row, kind, day, targets, url)
                        except ValueError:
                            state = "partial"
                        else:
                            if event is not None:
                                events.append(event)
        coverage.append(CalendarCoverage(_KIND_LABELS[kind], f"{_TUSHARE} 按日查询", url, state))
    return events, coverage


def read_corporate_calendar(day: date, symbols, *, sample: bool = False, clock=None, data: DataConfig | None = None) -> dict:
    """Fetch market listings once per partition. Holdings and watchlists stay local."""
    clock = clock or (lambda: datetime.now(SHANGHAI))
    started = clock()
    targets: set[str] = set()
    excluded: set[str] = set()
    boards: dict[str, set[str]] = {}
    for symbol in symbols:
        try:
            market, code = split_symbol(symbol)
        except ProviderError:
            excluded.add(symbol)
            continue
        if stock_exchange(code) != market:
            excluded.add(symbol)
            continue
        targets.add(f"{code}.{market.upper()}")
        for board, (exchange, prefixes) in _BOARDS.items():
            if market == exchange and code.startswith(prefixes):
                boards.setdefault(board, set()).add(code)
    from trade_compass_agent.ops.trading_calendar import is_trading_day

    events: list[CalendarEvent] = []
    supplements: list[CalendarEvent] = []
    coverage: list[CalendarCoverage] = []
    tushare_enabled = data is not None and data.tushare_calendar_enabled
    state = ("market_closed" if not is_trading_day(day) else "not_needed" if not targets else
             "historical" if day != started.date() else "sample" if sample else "observed")
    date_text = day.isoformat()
    if state == "observed":
        for kind, report, field, source_url in (
            ("unlock", "RPT_LIFT_STAGE", "FREE_DATE", UNLOCKS),
            ("dividend_record", "RPT_SHAREBONUS_DET", "EQUITY_RECORD_DATE", DIVIDENDS),
            ("dividend_ex", "RPT_SHAREBONUS_DET", "EX_DIVIDEND_DATE", DIVIDENDS),
        ):
            before = len(events)
            try:
                _eastmoney_pages(date_text, kind, report, field, source_url, targets, monotonic() + 5, events)
                result = "read"
            except CalendarGap as exc:
                result = "partial" if len(events) > before else exc.state
            coverage.append(CalendarCoverage(_KIND_LABELS[kind], "东方财富沪深京股票列表", source_url, result))
        shenzhen = {security[:6] for security in targets if security.endswith(".SZ")}
        if shenzhen:
            _shenzhen_dividends(date_text, shenzhen, monotonic() + 5, events, coverage)
        if boards:
            _collect_appointments(date_text, boards, monotonic() + 21, events, coverage)
        if any(security.endswith(".BJ") for security in targets):
            scope = "北交所免费预约列表" if tushare_enabled else "北交所"
            coverage.append(CalendarCoverage("财报预约", scope, "", "unsupported"))
        if tushare_enabled:
            supplements, supplemental_coverage = _collect_tushare(date_text, targets, data)
            coverage.extend(supplemental_coverage)
    check_execution_active()
    # Prefer the official calendar for the same Shenzhen listing. Two listing
    # rows do not establish two different dividends on the same date.
    unique = {}
    for row in sorted(set(events)):
        key = row.security, row.kind, row.day, row.period
        if key not in unique or row.source == "巨潮深市日历":
            unique[key] = row
    report_periods = {(row.security, row.period) for row in unique.values() if row.kind in _REPORT_KINDS}
    for row in sorted(set(supplements)):  # Actual disclosure sorts before an appointment for the same report.
        if row.kind in _REPORT_KINDS:
            report_key = row.security, row.period
            if report_key in report_periods:
                continue
            report_periods.add(report_key)
        unique.setdefault((row.security, row.kind, row.day, row.period), row)
    rows = [asdict(event) for event in unique.values()]
    if rows:
        issuer_calendar.confirm_events(rows, day)
    checked_at = clock()
    return {"day": date_text, "started_at": started.isoformat(), "checked_at": checked_at.isoformat(),
            "late": started.date() != day or checked_at.date() != day or checked_at.time() >= time(9, 30),
            "state": state, "securities": sorted(targets), "excluded": sorted(excluded),
            "events": rows, "coverage": [asdict(row) for row in coverage]}


def issuer_coverage_gaps(calendar):
    for index, row in enumerate(calendar["events"]):
        confirmation = row.get("issuer_confirmation")
        if isinstance(confirmation, dict) and issuer_calendar.valid_confirmation(row) is None:
            reason = issuer_calendar.GAPS.get(confirmation.get("state"), "原公告证据待核对")
            yield index, row, reason


def calendar_coverage_gaps(calendar: dict) -> list[dict[str, str]]:
    if calendar["state"] != "observed":
        state = calendar["state"]
        gaps = [("持仓与自选日历", "", "", state)] if state in _GAP_LABELS else []
    else:
        gaps = sorted({(row["category"], row["scope"], row.get("period", ""), row["state"])
                       for row in calendar["coverage"] if row["state"] != "read"})
    return [{"category": category, "scope": scope, "period": period, "state": state, "reason": _GAP_LABELS[state]}
            for category, scope, period, state in gaps]


def calendar_gap_text(gap: dict[str, str]) -> str:
    period = f" · 报告期 {gap['period']}" if gap["period"] else ""
    scope = f"（{gap['scope']}{period}）" if gap["scope"] else ""
    return f"{gap['category']}{scope}· {gap['reason']}。"


def render_corporate_calendar(calendar: dict) -> str:
    day = calendar["day"]
    title = f"## {day} 持仓与自选日历" + ("（补验）" if calendar["late"] and calendar["state"] not in {"market_closed", "not_needed"} else "")
    lines = [title]
    state = calendar["state"]
    if state == "market_closed":
        lines.append("当日休市，未运行盘前日历检查。")
    elif state == "not_needed":
        lines.append("持仓与自选中没有纳入日历检查的股票。")
    elif state != "observed":
        lines.append(f"数据缺口 · {_GAP_LABELS[state]}。")
    else:
        lines.extend([f"核对 {len(calendar['securities'])} 只股票 · {datetime.fromisoformat(calendar['checked_at']):%H:%M}（上海）", ""])
        gaps_by_event = {index: reason for index, _, reason in issuer_coverage_gaps(calendar)}
        for index, row in enumerate(calendar["events"]):
            label = _KIND_LABELS[row["kind"]]
            detail = f"（报告期 {row['period']}）" if row["period"] else ""
            confirmation = issuer_calendar.valid_confirmation(row)
            if confirmation:
                detail += issuer_calendar.amount_text(confirmation)
            elif row["source"] == "东方财富" or row["source"] == _TUSHARE and row["kind"] not in _REPORT_KINDS:
                detail += "（以发行人公告为准）"
            elif row["source"] == _TUSHARE:
                detail += "（来源所列）"
            line = f"- {row['security']} · {label}{detail} · [{row['source']}]({row['source_url']})"
            if confirmation:
                line += f" · [发行人公告已核对]({issuer_calendar.document_link(confirmation)})"
            elif index in gaps_by_event:
                line += f" · {gaps_by_event[index]}"
            lines.append(line)
        if not calendar["events"]:
            lines.append("已读取的列表中未见匹配事项。" if any(r["state"] == "read" for r in calendar["coverage"])
                         else "今日事项待核对。")
        checked: dict[tuple[str, str], set[str]] = {}
        for row in calendar["coverage"]:
            if row["state"] == "read":
                checked.setdefault((row["category"], row["scope"]), set()).add(row.get("period", ""))
        if checked:
            sources = []
            for (category, scope), periods in sorted(checked.items()):
                periods_text = " · 报告期 " + "、".join(sorted(periods - {""})) if periods - {""} else ""
                sources.append(f"{category}（{scope}{periods_text}）")
            lines.extend(["", "已读取 · " + "、".join(sources) + "。"])
        gaps = calendar_coverage_gaps(calendar)
        if gaps:
            lines.append("")
        lines.extend(f"- 数据缺口 · {calendar_gap_text(gap)}" for gap in gaps)
    if calendar["excluded"]:
        lines.extend(["", "本日历仅覆盖 A 股股票，其他自选或持仓类别不在本次检查范围内。"])
    return "\n".join(lines)


def calendar_facts(snapshot: dict, receipt_id: str):
    """Bind dated listings and coverage without inferring occurrence or an empty market."""
    from trade_compass_agent.runtime.bot_report_contract import Fact, observation_time

    if snapshot.get("state") != "observed":
        return
    try:
        day = date.fromisoformat(snapshot["day"])
        checked_at = datetime.fromisoformat(snapshot["checked_at"])
    except (KeyError, ValueError, TypeError):
        return
    if (checked_at.utcoffset() is None or checked_at.astimezone(SHANGHAI).date() != day
            or any(not isinstance(snapshot.get(key), list) for key in ("securities", "events", "coverage"))):
        return
    observed_at = observation_time(checked_at.isoformat())
    sources = {
        ("report_due", APPOINTMENTS): "巨潮预约披露",
        ("report_disclosed", APPOINTMENTS): "巨潮预约披露",
        ("dividend_record", SHENZHEN_CALENDAR): "巨潮深市日历",
        ("dividend_ex", SHENZHEN_CALENDAR): "巨潮深市日历",
        ("dividend_record", DIVIDENDS): "东方财富",
        ("dividend_ex", DIVIDENDS): "东方财富",
        ("unlock", UNLOCKS): "东方财富",
        **{(kind, spec[2]): _TUSHARE for kind, spec in _TUSHARE_QUERIES.items()},
    }

    def fact(pointer, subject, metric, label, value, source, scope):
        fid = hashlib.sha256((receipt_id + pointer).encode()).hexdigest()[:24]
        return Fact(fid, receipt_id, pointer, subject, "", metric, label, value, "", observed_at, "identity",
                    source, subject, scope=json.dumps(scope, ensure_ascii=False))

    for index, row in enumerate(snapshot.get("events") or []):
        if not isinstance(row, dict) or row.get("day") != day.isoformat():
            continue
        security, kind, url = row.get("security"), row.get("kind"), row.get("source_url")
        if not all(isinstance(value, str) for value in (security, kind, url)) or security not in snapshot["securities"]:
            continue
        if not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", security) or stock_exchange(security[:6]) != security[7:].lower():
            continue
        source = sources.get((kind, url))
        if not source or source != row.get("source") or (url == SHENZHEN_CALENDAR and not security.endswith(".SZ")):
            continue
        label = _KIND_LABELS[kind] + "日期"
        verify_issuer = source == "东方财富" or source == _TUSHARE and kind not in _REPORT_KINDS
        scope = {"url": url, "kind": kind, "date_basis": "listing", "issuer_confirmation_required": verify_issuer}
        confirmation = issuer_calendar.valid_confirmation(row)
        if kind in {"report_due", "report_disclosed"}:
            try:
                period = date.fromisoformat(row["period"])
            except (KeyError, ValueError, TypeError):
                continue
            if period >= day:
                continue
            scope["fiscal_period"] = period.isoformat()
        if confirmation:
            evidence = confirmation["date_evidence"]
            scope.update(url=confirmation["url"], listing_url=url, date_basis="issuer_announcement",
                         issuer_confirmation_required=False, notice_id=confirmation["notice_id"], page=evidence["page"])
            source = "发行人公告"
        elif "issuer_confirmation" in row or verify_issuer:
            label = "来源所列" + label + "（待发行人公告核对）"
            scope["issuer_confirmation_required"] = True
        elif source == _TUSHARE:
            label = "来源所列" + label
        pointer = f"/events/{index}/issuer_confirmation/day" if confirmation else f"/events/{index}/day"
        yield fact(pointer, security, f"calendar_{kind}_date", label, day.isoformat(), source, scope)

    coverage_sources = {APPOINTMENTS: "巨潮预约披露", SHENZHEN_CALENDAR: "巨潮深市日历",
                        DIVIDENDS: "东方财富", UNLOCKS: "东方财富", "": "盘前日历覆盖",
                        **{spec[2]: _TUSHARE for spec in _TUSHARE_QUERIES.values()}}
    for index, row in enumerate(snapshot.get("coverage") or []):
        if not isinstance(row, dict):
            continue
        category, scope, state, url = (row.get(key) for key in ("category", "scope", "state", "source_url"))
        if not all(isinstance(value, str) for value in (category, scope, state, url)) or url not in coverage_sources:
            continue
        label = "已读取列表" if state == "read" else _GAP_LABELS.get(state)
        if label is not None:
            yield fact(f"/coverage/{index}/state", f"{category} · {scope}", "calendar_coverage", "日历覆盖状态",
                       label, coverage_sources[url], {"url": url, "report_period": row.get("period", ""), "day": day.isoformat()})
