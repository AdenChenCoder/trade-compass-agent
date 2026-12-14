"""Read the exchanges' stock suspension notices without inferring tradability."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from math import isfinite
from time import monotonic
from typing import Literal
from zoneinfo import ZoneInfo

import requests

from trade_compass_agent.data.network import rate_limit_domain, run_with_timeout
from trade_compass_agent.data.providers import ProviderError

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_SH_URL = "https://query.sse.com.cn/commonSoaQuery.do"
_SZ_URL = "https://www.szse.cn/api/report/ShowReport/data"
_SZ_SEARCH = "https://www.szse.cn/api/search/content"
_SH_PAGE = "https://www.sse.com.cn/disclosure/dealinstruc/suspension/stock/"
_SH_INTRADAY_PAGE = "https://www.sse.com.cn/disclosure/announcement/tradingsuspension/"
_SZ_PAGE = "https://www.szse.cn/disclosure/memo/index.html"
_SZ_BULLETINS = "www.szse.cn/disclosure/notice/temp/"
_SZ_INTRADAY_PAGE = f"https://{_SZ_BULLETINS}index.html"
_SZ_INTRADAY_CHANNEL = "tempsuspension_news"
_SH_REPORT = "GW_PL_JYTS_TFPXX"
_SH_INTRADAY_LIST = "SSE_PZLSTP_LBYCX"
_SH_INTRADAY_DETAIL = "SSE_PZLSTP_ZW"
_SZ_REPORT = "1798"
_STOCKS = {"sh": ("600", "601", "603", "605", "688"), "sz": ("000", "001", "002", "003", "300", "301")}
_MAX_PAGES = 4
_OPEN, _CLOSE = time(9, 30), time(15)
_SH_WINDOWS = {
    "WH": (_OPEN, _CLOSE), "930": (_OPEN, time(10, 30)),
    "AM": (_OPEN, time(11, 30)), "PM": (time(13), _CLOSE),
}
_SH_INTRADAY_TIME = r"[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日[0-9]{1,2}时[0-9]{1,2}分(?:[0-9]{1,2}秒)?"
_SH_INTRADAY_WINDOW = re.compile(
    rf"本所决定\s*[，,]\s*自(?P<start>{_SH_INTRADAY_TIME})开始暂停[^。\n]{{1,120}}?"
    rf"[（(](?P<symbol>[0-9]{{6}})[）)]\s*交易\s*[，,]\s*自(?P<end>{_SH_INTRADAY_TIME})起恢复交易"
)
_PARENTHESIZED_CODE = re.compile(r"[（(]([0-9]{6})[）)]")
_SZ_INTRADAY_TITLE = re.compile(r"关于“(?P<name>[^”]+)”盘中临时停牌的公告")
_SZ_INTRADAY_SECURITY = re.compile(r"\s*“(?P<name>[^”]+)”\s*[（(](?P<symbol>[0-9]{6})[）)]")
_SZ_INTRADAY_TIME = r"[0-9]{1,2}时[0-9]{1,2}分(?:[0-9]{1,2}秒)?"
_SZ_INTRADAY_WINDOW = re.compile(
    rf"[^。]{{0,320}}?本所自今日(?P<start>{_SZ_INTRADAY_TIME})起对该证券实施临时停牌[，,]"
    rf"\s*于(?P<end>{_SZ_INTRADAY_TIME})复牌。"
)


@dataclass(frozen=True)
class SuspensionNotice:
    exchange: Literal["sh", "sz", "bj"]
    symbol: str
    starts_at: datetime
    ends_at: datetime | None
    queried_day: date
    source_url: str
    source_name: str | None = None

    def state_at(self, at: datetime) -> Literal["scheduled", "in_effect", "ended", "unconfirmed"]:
        if at.utcoffset() is None:
            raise ValueError("suspension checks require a timezone")
        local = at.astimezone(_SHANGHAI)
        if local < self.starts_at:
            return "scheduled"
        if local.date() != self.queried_day:
            return "unconfirmed"
        if self.ends_at is not None:
            return "in_effect" if local < self.ends_at else "ended"
        # Shenzhen's memo searches by start date. An old open-ended record does
        # not prove that nothing happened afterward. Shanghai's day query also
        # returns records that started earlier and still cover the selected day.
        if self.exchange == "sz" and local.date() != self.starts_at.date():
            return "unconfirmed"
        return "in_effect"


@dataclass(frozen=True)
class SuspensionListing:
    exchange: Literal["sh", "sz", "bj"]
    day: date
    source_url: str
    notices: tuple[SuspensionNotice, ...]
    unparsed_symbols: tuple[str, ...]
    coverage_gap: str | None = None
    intraday: SuspensionListing | None = None


class SuspensionGap(ProviderError):
    """The listing was unavailable or its completeness could not be checked."""


def stock_exchange(symbol: str) -> Literal["sh", "sz", "bj"] | None:
    """Route canonical stock symbols without treating funds or bonds as holdings of stock."""
    if not re.fullmatch(r"[0-9]{6}", symbol):
        return None
    if symbol.startswith(_STOCKS["sh"]):
        return "sh"
    if symbol.startswith(_STOCKS["sz"]):
        return "sz"
    if symbol.startswith(("920", "43", "83", "87", "88")):
        return "bj"
    return None


def _notice_at(listing: SuspensionListing, symbol: str, at: datetime):
    if symbol in listing.unparsed_symbols:
        return "unconfirmed", None
    notices = [notice for notice in listing.notices if notice.symbol == symbol]
    if not notices:
        return "not_listed", None
    started = [notice for notice in notices if notice.starts_at <= at]
    chosen = max(started, key=lambda notice: notice.starts_at) if started else min(notices, key=lambda notice: notice.starts_at)
    if sum(notice.starts_at == chosen.starts_at for notice in notices) != 1:
        return "unconfirmed", None
    return chosen.state_at(at), chosen


def suspension_notice_at(listing: SuspensionListing, symbol: str, at: datetime):
    regular = _notice_at(listing, symbol, at)
    if listing.intraday is None:
        return regular
    intraday = _notice_at(listing.intraday, symbol, at)
    if regular[0] == "in_effect":
        if (intraday[0] == "in_effect" and regular[1].starts_at == intraday[1].starts_at
                and regular[1].ends_at == intraday[1].ends_at):
            return intraday
        return regular
    if intraday[0] == "in_effect" or regular[0] == "not_listed":
        return intraday
    if listing.exchange == "bj" and regular[0] == "ended" and intraday[0] == "scheduled":
        return regular
    if regular[0] == "unconfirmed" or intraday[0] == "not_listed":
        return regular
    if intraday[0] == "unconfirmed" or intraday[1].starts_at >= regular[1].starts_at:
        return intraday
    return regular


def _local(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, _SHANGHAI)


def _compact_date(value: str) -> date:
    if not re.fullmatch(r"[0-9]{8}", value):
        raise ValueError("invalid Shanghai suspension date")
    return date.fromisoformat(value)


def _sh_notice(row: dict, symbol: str, day: date) -> SuspensionNotice:
    first = _compact_date(row["startStopDate"])
    last = _compact_date(row["endStopDate"]) if row["endStopDate"] else None
    if first > day or last is not None and last < day:
        raise ValueError("Shanghai row does not cover the queried day")
    if row["type"] == "LXTP" and row["stopTime"] in {"", "WH"}:
        start, end = _OPEN, _CLOSE
    elif row["type"] == "LSTP" and first == last:
        start, end = _SH_WINDOWS[row["stopTime"]]
    else:
        raise ValueError("unrecognized Shanghai suspension window")
    return SuspensionNotice("sh", symbol, _local(first, start), _local(last, end) if last else None, day, _SH_PAGE)


def _sz_time(value: str) -> datetime:
    day, clock = value.strip().split(" ", 1)
    clock = clock.strip()
    if clock == "开市":
        return _local(date.fromisoformat(day), _OPEN)
    if clock == "收市":
        return _local(date.fromisoformat(day), _CLOSE)
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}(:[0-9]{2})?", clock):
        raise ValueError("unrecognized Shenzhen suspension time")
    return _local(date.fromisoformat(day), time.fromisoformat(clock))


def _sz_notice(row: dict, symbol: str, start_day: date, day: date) -> SuspensionNotice:
    start = _sz_time(row["tpkssj"])
    end = _sz_time(row["fpkssj"]) if row["fpkssj"] else None
    if not start_day <= start.date() <= day or end is not None and end <= start:
        raise ValueError("invalid Shenzhen suspension interval")
    return SuspensionNotice("sz", symbol, start, end, day, _SZ_PAGE)


def _page(exchange, day, start, page, deadline, symbol):
    if exchange == "sh":
        url, reference = _SH_URL, _SH_PAGE
        params = {"sqlId": _SH_REPORT, "isPagination": "true", "pageHelp.pageSize": 25,
                  "pageHelp.pageNo": page, "startStopDate": day.strftime("%Y%m%d"),
                  "endStopDate": day.strftime("%Y%m%d"), "productCode": symbol or "", "keyWords": ""}
    else:
        url, reference = _SZ_URL, _SZ_PAGE
        params = {"SHOWTYPE": "JSON", "CATALOGID": _SZ_REPORT, "TABKEY": "tab1", "PAGENO": page,
                  "txtKsrq": start.isoformat(), "txtZzrq": day.isoformat()}
        if symbol is not None:
            params["txtDmorjc"] = symbol
    payload = _payload(url, reference, params, deadline)
    if exchange == "sh":
        return _sh_page_fields(payload, _SH_REPORT)
    report, = payload
    meta = report["metadata"]
    if meta["catalogid"] != _SZ_REPORT or meta["tabkey"] != "tab1":
        raise SuspensionGap("listing_unverified")
    return meta["pageno"], meta["pagesize"], meta["pagecount"], meta["recordcount"], report["data"]


def _payload(url, reference, params, deadline, *, form=False):
    rate_limit_domain(url)
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise SuspensionGap("source_unavailable")
    options = {"headers": {"Referer": reference}, "timeout": remaining, "allow_redirects": False}
    response = requests.post(url, data=params, **options) if form else requests.get(url, params=params, **options)
    if response.status_code != 200:
        raise SuspensionGap("source_unavailable")
    return response.json()


def _sh_page_fields(payload, report):
    if payload["sqlId"] != report or payload.get("actionErrors") or payload.get("fieldErrors"):
        raise SuspensionGap("listing_unverified")
    meta = payload["pageHelp"]
    return meta["pageNo"], meta["pageSize"], meta["pageCount"], meta["total"], payload["result"]


def _read(exchange, day, start, deadline, requested_symbol):
    notices, unparsed = set(), set()
    previous = None
    for page in range(1, _MAX_PAGES + 1):
        size, pages, total, rows = _checked_page(_page(exchange, day, start, page, deadline, requested_symbol), page, previous)
        if pages > _MAX_PAGES:
            raise SuspensionGap("listing_incomplete")
        previous = size, pages, total
        for row in rows:
            symbol = row["productCode" if exchange == "sh" else "zqdm"]
            if not isinstance(symbol, str) or not re.fullmatch(r"[0-9]{6}", symbol):
                raise SuspensionGap("listing_unverified")
            if requested_symbol is not None and symbol != requested_symbol:
                raise SuspensionGap("listing_unverified")
            if not symbol.startswith(_STOCKS[exchange]) or exchange == "sh" and row["controlType"] != "TR":
                continue
            try:
                notice = _sh_notice(row, symbol, day) if exchange == "sh" else _sz_notice(row, symbol, start, day)
            except (KeyError, TypeError, ValueError):
                unparsed.add(symbol)
            else:
                if notice in notices:
                    raise SuspensionGap("listing_unverified")
                notices.add(notice)
        if page >= pages:
            break
    reference = _SH_PAGE if exchange == "sh" else _SZ_PAGE
    return SuspensionListing(exchange, day, reference,
                             tuple(sorted(notices, key=lambda item: (item.symbol, item.starts_at, item.ends_at or item.starts_at))),
                             tuple(sorted(unparsed)))


def _checked_page(result, page, previous):
    number, size, pages, total, rows = result
    if (any(type(value) is not int for value in (number, size, pages, total)) or number != page
            or not 1 <= size <= 200 or total < 0 or pages != (total + size - 1) // size
            or not isinstance(rows, list) or len(rows) != min(size, max(total - (page - 1) * size, 0))
            or previous is not None and previous != (size, pages, total)):
        raise SuspensionGap("listing_unverified")
    return size, pages, total, rows


def _sh_intraday_page(report, page, deadline, **filters):
    payload = _payload(_SH_URL, _SH_INTRADAY_PAGE, {
        "sqlId": report, "isPagination": "true", "pageHelp.pageSize": 50,
        "pageHelp.pageNo": page, **filters,
    }, deadline)
    return _sh_page_fields(payload, report)


def _sh_intraday_notice(record, code, day, deadline):
    identifier = record["id"]
    _, _, _, rows = _checked_page(_sh_intraday_page(_SH_INTRADAY_DETAIL, 1, deadline, id=identifier), 1, None)
    detail, = rows
    board = 2 if code.startswith("688") else 1
    if (detail["tpType"] != board or detail["publishDate"] != day.isoformat() or detail["title"] != record["title"]):
        raise ValueError("unmatched intraday bulletin")
    match, = _SH_INTRADAY_WINDOW.finditer(detail["content"])
    clock = "%Y年%m月%d日%H时%M分"
    start, end = (datetime.strptime(value, clock + ("%S秒" if value.endswith("秒") else "")).replace(tzinfo=_SHANGHAI)
                  for value in (match["start"], match["end"]))
    if (match["symbol"] != code or start.date() != day or end.date() != day or start >= end
            or start.time() < _OPEN or end.time() > _CLOSE):
        raise ValueError("invalid intraday bulletin interval")
    source = f"{_SH_INTRADAY_PAGE}index_article_detail.shtml?id={identifier}"
    return SuspensionNotice("sh", code, start, end, day, source)


def _read_sh_intraday(day, requested_symbol, deadline):
    selected, seen = [], set()
    previous, last_day = None, date.max
    gap = None
    for page in range(1, _MAX_PAGES + 1):
        size, pages, total, rows = _checked_page(_sh_intraday_page(_SH_INTRADAY_LIST, page, deadline), page, previous)
        previous = size, pages, total
        for row in rows:
            published = date.fromisoformat(row["publishDate"])
            identifier = row["id"]
            if published > last_day or not re.fullmatch(r"[0-9A-F]{32}", identifier) or identifier in seen:
                raise SuspensionGap("listing_unverified")
            last_day = published
            seen.add(identifier)
            if published != day:
                continue
            codes = set(_PARENTHESIZED_CODE.findall(row["title"]))
            if len(codes) != 1:
                gap = "listing_unverified"
                continue
            code, = codes
            if stock_exchange(code) == "sh" and (requested_symbol is None or code == requested_symbol):
                selected.append((code, row))
        if last_day < day or page >= pages:
            break
    else:
        gap = "listing_incomplete"
    notices, unparsed = [], {code for code, _ in selected[_MAX_PAGES:]}
    for code, row in selected[:_MAX_PAGES]:
        try:
            notices.append(_sh_intraday_notice(row, code, day, deadline))
        except (SuspensionGap, requests.RequestException, OSError, ValueError, KeyError, TypeError):
            unparsed.add(code)
    return SuspensionListing("sh", day, _SH_INTRADAY_PAGE, tuple(notices), tuple(sorted(unparsed)), gap)


def _sz_intraday_page(day_ms, page, deadline):
    payload = _payload(_SZ_SEARCH, _SZ_INTRADAY_PAGE, {
        "keyword": "", "time": day_ms, "range": "title", "channelCode[]": _SZ_INTRADAY_CHANNEL,
        "currentPage": page, "pageSize": 20,
    }, deadline, form=True)
    number, size, total = (payload[key] for key in ("currentPage", "pageSize", "totalSize"))
    if any(type(value) is not int for value in (number, size, total)) or size <= 0:
        raise SuspensionGap("listing_unverified")
    if number == 0 and page == 1 and total == 0:
        number = 1  # The search UI returns page zero for an empty date.
    return number, size, (total + size - 1) // size, total, payload["data"]


def _sz_intraday_notice(content, title, identity, day, source):
    match = _SZ_INTRADAY_WINDOW.match(content, identity.end())
    if match is None or title["name"] != identity["name"]:
        raise ValueError("unmatched intraday bulletin")
    clock = "%H时%M分"
    start, end = (_local(day, datetime.strptime(value, clock + ("%S秒" if value.endswith("秒") else "")).time())
                  for value in (match["start"], match["end"]))
    if not _OPEN <= start.time() < end.time() <= _CLOSE:
        raise ValueError("invalid intraday bulletin interval")
    return SuspensionNotice("sz", identity["symbol"], start, end, day, source)


def _read_sz_intraday(day, requested_symbol, deadline):
    first, after = (int(_local(value, time.min).timestamp() * 1000) for value in (day, day + timedelta(days=1)))
    notices, unparsed, seen = [], set(), set()
    previous = gap = None
    for page in range(1, _MAX_PAGES + 1):
        size, pages, total, rows = _checked_page(_sz_intraday_page(first, page, deadline), page, previous)
        previous = size, pages, total
        for row in rows:
            identifier, published = row["id"], row["docpubtime"]
            if (row["chnlcode"] != _SZ_INTRADAY_CHANNEL or type(published) is not int or not first <= published < after
                    or not isinstance(identifier, str) or not re.fullmatch(r"[1-9][0-9]{0,15}", identifier) or identifier in seen):
                raise SuspensionGap("listing_unverified")
            seen.add(identifier)
            title = _SZ_INTRADAY_TITLE.fullmatch(row["doctitle"])
            if title is None:
                if "盘中临时停牌" in row["doctitle"]:
                    gap = "listing_unverified"
                continue
            content = row["doccontent"]
            identity = _SZ_INTRADAY_SECURITY.match(content) if isinstance(content, str) else None
            if identity is None:
                gap = "listing_unverified"
                continue
            code = identity["symbol"]
            if stock_exchange(code) != "sz" or requested_symbol is not None and code != requested_symbol:
                continue
            document = f"{_SZ_BULLETINS}t{day:%Y%m%d}_{identifier}.html"
            source = f"https://{document}"
            if row["doctype"] != "html" or row["docpuburl"] not in (f"http://{document}", source):
                unparsed.add(code)
                continue
            try:
                notices.append(_sz_intraday_notice(content, title, identity, day, source))
            except ValueError:
                unparsed.add(code)
        if page >= pages:
            break
    else:
        gap = "listing_incomplete"
    return SuspensionListing("sz", day, _SZ_INTRADAY_PAGE, tuple(notices), tuple(sorted(unparsed)), gap)


def read_suspension_listing(exchange: Literal["sh", "sz"], day: date, *, since: date | None = None,
                            symbol: str | None = None, timeout: float = 6) -> SuspensionListing:
    """Read structured exchange notices. An empty listing does not establish trading status.

    Shanghai returns notices overlapping the requested day. Shenzhen filters by
    the beginning of the suspension, so callers can specify an earlier date.
    The separate intraday bulletins are outside these two listings.
    """
    start = since if since is not None else day
    if exchange not in _STOCKS or start > day or exchange == "sh" and start != day or not isfinite(timeout) or timeout <= 0:
        raise ValueError("invalid exchange suspension query")
    if symbol is not None and stock_exchange(symbol) != exchange:
        raise ValueError("symbol does not belong to the requested stock exchange")
    deadline = monotonic() + timeout
    try:
        return run_with_timeout(lambda: _read(exchange, day, start, deadline, symbol), timeout, "exchange suspension listing")
    except (requests.RequestException, TimeoutError, OSError) as exc:
        raise SuspensionGap("source_unavailable") from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise SuspensionGap("listing_unverified") from exc


def read_market_suspensions(exchange: Literal["sh", "sz", "bj"], day: date, *, since: date | None = None,
                            symbol: str | None = None, timeout: float = 6,
                            targets: frozenset[str] | None = None) -> SuspensionListing:
    deadline = monotonic() + timeout
    if exchange == "bj":
        if ((since is not None and since != day) or not isfinite(timeout) or timeout <= 0
                or (symbol is not None and stock_exchange(symbol) != exchange)):
            raise ValueError("invalid Beijing Stock Exchange suspension query")
        return _read_beijing(day, symbol, deadline, targets)
    try:
        regular = read_suspension_listing(exchange, day, since=since, symbol=symbol, timeout=timeout)
    except SuspensionGap as exc:
        reference = _SH_PAGE if exchange == "sh" else _SZ_PAGE
        regular = SuspensionListing(exchange, day, reference, (), (), str(exc))
    read = _read_sh_intraday if exchange == "sh" else _read_sz_intraday
    try:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise SuspensionGap("source_unavailable")
        intraday = run_with_timeout(lambda: read(day, symbol, deadline), remaining, "exchange intraday suspensions")
    except SuspensionGap as exc:
        return replace(regular, coverage_gap=regular.coverage_gap or str(exc))
    except (requests.RequestException, TimeoutError, OSError):
        return replace(regular, coverage_gap=regular.coverage_gap or "source_unavailable")
    except (KeyError, TypeError, ValueError):
        return replace(regular, coverage_gap=regular.coverage_gap or "listing_unverified")
    return replace(regular, intraday=intraday, coverage_gap=regular.coverage_gap or intraday.coverage_gap)


def _read_beijing(day, symbol, deadline, targets):
    from trade_compass_agent.data.bse_company_suspensions import read_company_suspensions
    from trade_compass_agent.data.bse_suspensions import _DAILY, read_bse_suspensions

    def read(source):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise SuspensionGap("source_unavailable")
        try:
            return run_with_timeout(lambda: source(day, symbol, deadline, targets=targets), remaining,
                                    "Beijing Stock Exchange suspensions")
        except (requests.RequestException, TimeoutError, OSError) as exc:
            raise SuspensionGap("source_unavailable") from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise SuspensionGap("listing_unverified") from exc
        except ProviderError as exc:
            if isinstance(exc, SuspensionGap):
                raise
            raise SuspensionGap("source_unavailable") from exc

    intraday, intraday_gap = None, None
    with ThreadPoolExecutor(max_workers=2) as sources:
        bulletin = sources.submit(copy_context().run, read, read_bse_suspensions)
        company = sources.submit(copy_context().run, read, read_company_suspensions)
        try:
            intraday = bulletin.result()
        except SuspensionGap as exc:
            intraday_gap = str(exc)
        try:
            regular = company.result()
        except SuspensionGap as exc:
            if intraday is None:
                raise
            regular = SuspensionListing("bj", day, _DAILY, (), (), str(exc))
    return replace(regular, intraday=intraday, coverage_gap=regular.coverage_gap or intraday_gap)
