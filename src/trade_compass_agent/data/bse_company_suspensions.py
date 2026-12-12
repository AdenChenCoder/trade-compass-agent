"""Verify whole-session Beijing Stock Exchange halts against issuer disclosures."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date, datetime, timedelta
from time import monotonic
from unicodedata import normalize

import requests

from trade_compass_agent.data.announcements import (
    URL as ANNOUNCEMENTS,
    announcement_page,
    document_url,
    read_announcement_pdf,
)
from trade_compass_agent.data.corporate_calendar import CalendarGap, _request
from trade_compass_agent.data.providers import ProviderError
from trade_compass_agent.data.suspensions import _OPEN, _SHANGHAI, SuspensionGap, SuspensionListing, SuspensionNotice, stock_exchange
from trade_compass_agent.ops.trading_calendar import is_trading_day, next_trading_day
from trade_compass_agent.runtime.pdf_evidence import extract_pdf

_SEARCH = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
_REFERENCE = "https://www.cninfo.com.cn/new/commonUrl/pageOfSearch?url=disclosure/list/search"
_LOOKBACK = timedelta(days=180)
_PAGE_SIZE = 30
_MAX_PAGES = 5
_STOP_TITLE = re.compile(r"股票停牌(?:一个交易日|1个交易日|一天|1天)?(?:的)?(?:提示性)?公告$")
_ONE_DAY_TITLE = re.compile(r"停牌(?:一个交易日|1个交易日|一天|1天)")
_RESUME_TITLE = re.compile(r"股票复牌(?:的)?公告$|股票进入退市整理期交易的第一次风险提示公告$")
_REVISION_TITLE = re.compile(r"停复牌|(?:停牌|复牌).*(?:更正|取消|撤回)|(?:更正|取消|撤回).*(?:停牌|复牌)")
_CN_DATE = r"(20[0-9]{2})年([0-9]{1,2})月([0-9]{1,2})日"
_ISSUER = r"经向北京证券交易所申请[,，](?:本)?公司股票自"
_STOP = re.compile(rf"{_ISSUER}{_CN_DATE}(?:\([^)]{{1,8}}\))?(?:开市)?起停牌")
_ONE_DAY_RESUME = re.compile(rf"[,，]并于{_CN_DATE}(?:\([^)]{{1,8}}\))?(?:开市起)?复牌")
_RESUME = re.compile(rf"{_ISSUER}{_CN_DATE}(?:\([^)]{{1,8}}\))?(?:开市)?起复牌")
_DELISTING_TRADING = re.compile(rf"公司股票进入退市整理期交易的起始日为[:：]?{_CN_DATE}")
SOURCE_NAME = "北交所上市公司公告（东方财富转载）"


def _market_candidates(first: date, day: date, deadline: float) -> dict[str, date]:
    candidates, seen = {}, set()
    total = None
    for page in range(1, _MAX_PAGES + 1):
        result = _request(_SEARCH, _REFERENCE, deadline, form={
            "pageNum": page, "pageSize": _PAGE_SIZE, "column": "szse", "plate": "bj", "tabName": "fulltext",
            "searchkey": "股票停牌", "seDate": f"{first.isoformat()}~{day.isoformat()}",
            "sortName": "time", "sortType": "desc", "isHLtitle": "false",
        })
        count = result["totalAnnouncement"]
        rows = result.get("announcements") or []
        if type(count) is not int or count < 0:
            raise SuspensionGap("listing_unverified")
        more = page * _PAGE_SIZE < count
        if (total not in {None, count}
                or not isinstance(rows, list) or len(rows) != min(_PAGE_SIZE, count - (page - 1) * _PAGE_SIZE)
                or result.get("hasMore") is not more):
            raise SuspensionGap("listing_unverified")
        total = count
        for row in rows:
            code, title, key, timestamp = (row[k] for k in ("secCode", "announcementTitle", "announcementId", "announcementTime"))
            if (row["pageColumn"] != "BJS" or stock_exchange(code) != "bj"
                    or not isinstance(key, str) or key in seen or type(timestamp) is not int
                    or not 0 < timestamp < 4102444800000 or not isinstance(title, str)):
                raise SuspensionGap("listing_unverified")
            seen.add(key)
            published = datetime.fromtimestamp(timestamp / 1000, _SHANGHAI).date()
            if not first <= published <= day:
                raise SuspensionGap("listing_unverified")
            if _STOP_TITLE.search(title):
                candidates[code] = min(candidates.get(code, published), published)
        if not more:
            return candidates
    raise SuspensionGap("listing_incomplete")


def _timeline(symbol: str, first: date, day: date, deadline: float):
    seen, rows = set(), []
    total = None
    for page in range(1, _MAX_PAGES + 1):
        result = announcement_page(symbol, size=_PAGE_SIZE, page=page, markets="BJA", first=first, last=day,
                                   timeout=deadline - monotonic())
        count = result["total_hits"]
        items = result["list"]
        if (type(count) is not int or count < 0 or total not in {None, count}
                or result["page_index"] != page or result["page_size"] != _PAGE_SIZE
                or len(items) != min(_PAGE_SIZE, count - (page - 1) * _PAGE_SIZE)):
            raise SuspensionGap("listing_unverified")
        total = count
        for row in items:
            article, title, code_rows = row["art_code"], row["title"], row["codes"]
            filed = datetime.fromisoformat(row["notice_date"]).date()
            if (not first <= filed <= day or article in seen or not document_url(article)
                    or not isinstance(title, str) or not any(
                        item["stock_code"] == symbol and "BJA" in item["ann_type"].split(",") for item in code_rows)):
                raise SuspensionGap("listing_unverified")
            seen.add(article)
            if any(pattern.search(title) for pattern in (_STOP_TITLE, _RESUME_TITLE, _REVISION_TITLE)):
                published = datetime.strptime(row["display_time"], "%Y-%m-%d %H:%M:%S:%f").replace(tzinfo=_SHANGHAI)
                if published.date() != filed:
                    raise SuspensionGap("listing_unverified")
                rows.append((published, article, title))
        if page * _PAGE_SIZE >= count:
            return sorted(rows)
    raise SuspensionGap("listing_incomplete")


def _compact(text):
    return re.sub(r"\s+", "", normalize("NFKC", text))


def _document(symbol, article, title, published, deadline):
    raw = read_announcement_pdf(article, is_cancelled=lambda: monotonic() >= deadline)
    pdf = extract_pdf(raw, max_chars=24000)
    text = _compact("".join(page["text"] for page in pdf["pages"]))
    heading = _compact(title).split(":", 1)[-1]
    signed = re.search(_CN_DATE + "$", text)
    if (re.findall(r"证券代码:([0-9]{6})(?![0-9])", text[:180]) != [symbol] or not signed
            or _date(signed) != published.date() or heading not in text[:430]):
        raise ValueError("unverified issuer document")
    return text


def _date(match):
    return date(*(int(part) for part in match.groups()))


def _opening(day):
    return datetime.combine(day, _OPEN, _SHANGHAI)


def _verify_timeline(symbol, first, day, cutoff, deadline):
    current = None
    for published, article, title in _timeline(symbol, first, day, deadline):
        if published > cutoff:
            continue
        if _STOP_TITLE.search(title):
            text = _document(symbol, article, title, published, deadline)
            start, = _STOP.finditer(text)
            starts = _date(start)
            if starts < published.date() or not is_trading_day(starts):
                raise ValueError("invalid issuer halt date")
            if starts > day:
                continue
            if current is not None and (current.ends_at is None or current.ends_at > _opening(starts)):
                raise ValueError("overlapping issuer halts")
            end = _ONE_DAY_RESUME.match(text, start.end())
            ends = _date(end) if end else None
            if ends is None and _ONE_DAY_TITLE.search(title):
                raise ValueError("single-session halt missing its resume date")
            if ends is not None and ends != next_trading_day(starts):
                raise ValueError("inconsistent single-session halt")
            current = SuspensionNotice("bj", symbol, _opening(starts), _opening(ends) if ends else None,
                                       day, document_url(article), SOURCE_NAME)
        elif current is not None and _RESUME_TITLE.search(title):
            text = _document(symbol, article, title, published, deadline)
            match, = (_DELISTING_TRADING if "退市整理期" in title else _RESUME).finditer(text)
            resumed = _date(match)
            if (resumed < published.date() or not is_trading_day(resumed) or _opening(resumed) <= current.starts_at
                    or (current.ends_at is not None and current.ends_at != _opening(resumed))):
                raise ValueError("invalid issuer resumption")
            current = replace(current, ends_at=_opening(resumed),
                              source_url=document_url(article) if resumed <= day else current.source_url)
        elif current is not None and _REVISION_TITLE.search(title):
            raise ValueError("issuer halt revision requires confirmation")
    if current is not None and (current.ends_at is None or current.ends_at.date() >= day):
        return current
    return None


def read_company_suspensions(day: date, symbol: str | None, deadline: float, *,
                             targets: frozenset[str] | None = None) -> SuspensionListing:
    first = day - _LOOKBACK
    now = datetime.now(_SHANGHAI)
    cutoff = now if now.date() == day else _opening(day)
    try:
        candidates = {symbol: first} if symbol else _market_candidates(first, day, deadline)
    except CalendarGap as exc:
        raise SuspensionGap("source_unavailable") from exc
    notices, unparsed = [], set()
    for code, begin in sorted(candidates.items()):
        if targets is not None and code not in targets:
            continue
        try:
            notice = _verify_timeline(code, begin, day, cutoff, deadline)
            if notice is not None:
                notices.append(notice)
        except (ProviderError, requests.RequestException, ValueError, KeyError, TypeError, OSError):
            if symbol:
                raise
            unparsed.add(code)
    return SuspensionListing("bj", day, ANNOUNCEMENTS, tuple(notices), tuple(sorted(unparsed)))
