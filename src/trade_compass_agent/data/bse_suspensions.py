"""Read North Exchange intraday notices reproduced in Sina's public archive."""

from __future__ import annotations

import re
from datetime import date, datetime
from html import unescape
from time import monotonic

import requests

from trade_compass_agent.data.network import rate_limit_domain
from trade_compass_agent.data.suspensions import (
    _CLOSE,
    _OPEN,
    _SHANGHAI,
    SuspensionGap,
    SuspensionListing,
    SuspensionNotice,
    stock_exchange,
)

_DAILY = "https://vip.stock.finance.sina.com.cn/q/go.php/vInvestConsult/kind/jyts/index.phtml"
_ARCHIVE = "https://money.finance.sina.com.cn/corp/view/vCB_AllBulletin.php"
_DOCUMENT = "https://file.finance.sina.com.cn/211.154.219.97%3A9494/MRGG/CNSEBJ_STOCK/"
_MAX_BYTES = 2_000_000
_MAX_PAGES = 3
_TITLE = re.compile(r"关于(?P<name>[^()<>&]{1,24})[(（](?P<code>[0-9]{6})[)）]盘中临时停牌的公告(?:[2-9])?")
_TIME = r"[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日[0-9]{1,2}时[0-9]{1,2}分[0-9]{1,2}秒"
_WINDOW = re.compile(
    rf"今日(?P<name>[^()<>&]{{1,24}})[(（](?P<code>[0-9]{{6}})[)）]竞价交易出现"
    rf"《北京证券交易所交易规则》规定的临时停牌情形[，,]本所自(?P<start>{_TIME})起对"
    rf"(?P=name)[(（](?P=code)[)）]实施临时停牌[，,]于(?P<end>{_TIME})复牌。"
)
_ARCHIVE_ROWS = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2})&nbsp;\s*<a\b[^>]*?href=['\"]"
    r"/corp/view/vCB_AllBulletinDetail\.php\?stockid=([0-9]{6})&(?:amp;)?id=([0-9]{1,12})['\"][^>]*>([^<]+)</a>"
)


def _html(url, deadline, *, params=None, encoding="gb18030"):
    rate_limit_domain(url)
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise SuspensionGap("source_unavailable")
    with requests.get(url, params=params, timeout=remaining, allow_redirects=False, stream=True) as response:
        if response.status_code != 200:
            raise SuspensionGap("source_unavailable")
        body = bytearray()
        for chunk in response.iter_content(32768):
            if monotonic() >= deadline:
                raise SuspensionGap("source_unavailable")
            body.extend(chunk)
            if len(body) > _MAX_BYTES:
                raise SuspensionGap("listing_incomplete")
    return body.decode(encoding)


def _plain(html):
    return "".join(unescape(re.sub(r"<[^>]*>", "", html)).split())


def _daily_codes(day, deadline):
    html = _html(_DAILY, deadline, params={"tradedate": day.isoformat()})
    requested = re.findall(r'<input\b[^>]*name="tradedate"[^>]*value="([^"<>]+)"', html)
    sections = re.findall(r'<table class="list_div">\s*<tr><td><span[^>]+>停牌</span>.*?(?=<tr><td><span|</table>)', html, re.S)
    if requested != [day.isoformat()] or len(sections) != 1:
        raise SuspensionGap("listing_unverified")
    rows = re.findall(r'<tr class\s*=\s*"head"><td[^>]*>(.*?)</td></tr>', sections[0], re.S)
    titles = {}
    for row in rows:
        text = _plain(row)
        match = re.fullmatch(r"\(([0-9]{6})\)[^：:]+[：:](.+)", text)
        if match and stock_exchange(match[1]) == "bj":
            heading = _TITLE.fullmatch(match[2])
            if heading and heading["code"] == match[1]:
                titles.setdefault(match[1], set()).add(match[2])
            elif "盘中停牌" in match[2] or "盘中临时停牌" in match[2]:
                titles.setdefault(match[1], set())
    return titles


def _archive_notices(code, day, deadline):
    selected, seen = [], set()
    last = date.max
    for page in range(1, _MAX_PAGES + 1):
        html = _html(_ARCHIVE, deadline, params={"stockid": code, "Page": page})
        sections = re.findall(r'<div class="datelist"><ul>(.*?)</ul>', html, re.S)
        pages = re.findall(r"第([0-9]+)页(?:&nbsp;)+", html)
        if len(sections) != 1 or pages != [str(page)]:
            raise SuspensionGap("listing_unverified")
        entries = _ARCHIVE_ROWS.findall(sections[0])
        if not entries or len(entries) != sections[0].count("/corp/view/vCB_AllBulletinDetail.php"):
            raise SuspensionGap("listing_unverified")
        for published, symbol, identifier, title in entries:
            stamp = date.fromisoformat(published)
            if symbol != code or stamp > last or identifier in seen:
                raise SuspensionGap("listing_unverified")
            last = stamp
            seen.add(identifier)
            title = _plain(title)
            match = _TITLE.fullmatch(title)
            if stamp == day and match and match["code"] == code:
                selected.append((identifier, title, match["name"]))
        if last < day or "下一页" not in html:
            return selected
    raise SuspensionGap("listing_incomplete")


def _document_notice(code, day, identifier, name, deadline):
    url = f"{_DOCUMENT}{day.year}/{day.year}-{day.month}/{day.isoformat()}/{identifier}.HTML"
    html = _html(url, deadline, encoding="utf-8")
    title, = re.findall(r'<div class="top_title">([^<]+)</div>', html)
    published, = re.findall(r'<span class="date_span">([^<]+)</span>', html)
    body, = re.findall(r'<div class="in_main clearfix"\s*>(.*?)</div>', html, re.S)
    body = _plain(re.sub(r"<style[^>]*>.*?</style>", "", body, flags=re.S))
    headline = _TITLE.fullmatch(_plain(title))
    match, = _WINDOW.finditer(body)
    if (not headline or headline["name"] != name or headline["code"] != code or published.strip() != day.isoformat()
            or match["name"] != name or match["code"] != code or "北京证券交易所" not in body[match.end():]):
        raise ValueError("unmatched North Exchange document")
    start, end = (datetime.strptime(value, "%Y年%m月%d日%H时%M分%S秒").replace(tzinfo=_SHANGHAI)
                  for value in (match["start"], match["end"]))
    if start.date() != day or end.date() != day or not _OPEN <= start.time() < end.time() <= _CLOSE:
        raise ValueError("invalid North Exchange suspension interval")
    return SuspensionNotice("bj", code, start, end, day, url)


def read_bse_suspensions(day: date, symbol: str | None, deadline: float, *,
                         targets: frozenset[str] | None = None) -> SuspensionListing:
    candidates = {symbol: set()} if symbol else _daily_codes(day, deadline)
    notices, unparsed = [], set()
    for code, titles in sorted(candidates.items()):
        if targets is not None and code not in targets:
            continue
        try:
            rows = _archive_notices(code, day, deadline)
            if titles - {row[1] for row in rows}:
                raise SuspensionGap("listing_incomplete")
            notices.extend([_document_notice(code, day, identifier, name, deadline) for identifier, _, name in rows])
        except (SuspensionGap, requests.RequestException, OSError, ValueError):
            if symbol is not None:
                raise
            unparsed.add(code)
    return SuspensionListing("bj", day, _DAILY, tuple(notices), tuple(sorted(unparsed)))
