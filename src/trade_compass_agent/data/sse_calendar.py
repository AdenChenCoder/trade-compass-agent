"""Read the SSE's annual A-share closing notice. Never infer dates from the public holiday calendar."""
from __future__ import annotations

from datetime import date, timedelta
from hashlib import sha256
from html.parser import HTMLParser
import re
import unicodedata

import httpx

from trade_compass_agent.data.network import rate_limit_domain

HOST = "https://www.sse.com.cn"
INDEX = HOST + "/disclosure/dealinstruc/closed/list/"
_TITLE = "关于上海证券交易所{}年{}休市安排的通知"
_ARTICLE = re.compile(r"/disclosure/announcement/general/c/c_([0-9]{8})_[0-9]+\.shtml")
_NAMES = {"元旦", "春节", "清明节", "劳动节", "端午节", "中秋节", "国庆节"}
_WEEK = "一二三四五六日"
_NUMBERS = "一二三四五六七"
_DAY = timedelta(days=1)


def _compact(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split())


class _Page(HTMLParser):
    def __init__(self, raw: bytes):
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self.paragraphs: list[str] = []
        self.titles: list[str] = []
        self.datelines: list[str] = []
        self._tag = ""
        self._text: list[str] = []
        self.feed(raw.decode("utf-8"))
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            a = dict(attrs)
            self.links.append((_compact(a.get("title") or ""), a.get("href") or ""))
        if tag in {"p", "title", "i"}:
            self._tag, self._text = tag, []

    def handle_data(self, data):
        if self._tag:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == self._tag:
            line = _compact("".join(self._text))
            if line:
                {"p": self.paragraphs, "title": self.titles, "i": self.datelines}[tag].append(line)
            self._tag = ""


def published(path: str, year: int) -> date:
    match = _ARTICLE.fullmatch(path)
    if not match:
        raise ValueError("invalid SSE notice path")
    stamp = date.fromisoformat(match[1])
    if stamp.year not in (year - 1, year):
        raise ValueError("wrong publication year")
    return stamp


def _titles(year: int) -> set[str]:
    return {_TITLE.format(year, scope) for scope in ("部分节假日", "全年")}


def notice_path(index: bytes, year: int) -> str | None:
    paths = {path for title, path in _Page(index).links if title in _titles(year)}
    if not paths:
        return None
    if len(paths) != 1:
        raise ValueError("ambiguous annual SSE notice")
    path, = paths
    published(path, year)
    return path


def _date(year: int, value: str) -> date:
    match = re.fullmatch(r"(?:([0-9]{4})年)?([0-9]{1,2})月([0-9]{1,2})日\((?:星期|周)([一二三四五六日天])\)", value)
    if not match:
        raise ValueError("invalid calendar date")
    day = date(int(match[1] or year), int(match[2]), int(match[3]))
    if _WEEK[day.weekday()] != match[4].replace("天", "日"):
        raise ValueError("weekday mismatch")
    return day


def holidays(year: int, periods: list[list[str]]) -> frozenset[date]:
    """Validate the whole year again on cache reads, including merged festivals."""
    seen: set[str] = set()
    closed: set[date] = set()
    earliest = date(year, 1, 1)
    for label, start, end, resumes in periods:
        names = label.split("、")
        first, last, reopen = map(date.fromisoformat, (start, end, resumes))
        # An annual notice may include the preceding weekend in the New Year break.
        # Never silently discard or change a weekday in another year.
        if names == ["元旦"]:
            while first < date(year, 1, 1) and first.weekday() >= 5:
                first += _DAY
        if (len(set(names)) != len(names) or not set(names) <= _NAMES or seen.intersection(names)
                or not earliest <= first <= last < reopen or reopen.year != year
                or (last - first).days > 14):
            raise ValueError("invalid annual holiday interval")
        if len(names) > 1 and set(names) != {"中秋节", "国庆节"}:
            raise ValueError("unexpected combined holiday")
        if "元旦" in names and first != date(year, 1, 1):
            raise ValueError("wrong New Year interval")
        if "劳动节" in names and not first <= date(year, 5, 1) <= last:
            raise ValueError("wrong Labour Day interval")
        if "国庆节" in names and not first <= date(year, 10, 1) <= last:
            raise ValueError("wrong National Day interval")
        expected = last + _DAY
        while expected.weekday() >= 5:
            expected += _DAY
        if reopen != expected:
            raise ValueError("inconsistent reopening date")
        seen.update(names)
        earliest = reopen + _DAY
        while first <= last:
            if first.weekday() < 5:
                closed.add(first)
            first += _DAY
    if seen != _NAMES:
        raise ValueError("incomplete annual holiday notice")
    return frozenset(closed)


def parse_notice(raw: bytes, path: str, year: int) -> dict:
    page = _Page(raw)
    stamp = published(path, year)
    if not page.titles or page.titles[0].split("|")[0] not in _titles(year):
        raise ValueError("wrong annual notice")
    lines = page.paragraphs
    headers = [i for i, s in enumerate(lines) if s.rstrip(":") == "一、休市安排"]
    if (len(headers) != 1 or not headers[0] or not any(
            f"{year}年{scope}休市安排" in lines[headers[0] - 1] for scope in ("部分节假日", "全年"))
            or str(stamp) not in page.datelines or "上海证券交易所" not in lines[headers[0]:]):
        raise ValueError("unverified holiday notice")
    periods = []
    for i, line in enumerate(lines[headers[0] + 1:]):
        if line.startswith("二、"):
            break
        if i >= len(_NUMBERS) or not line.startswith(f"({_NUMBERS[i]})"):
            raise ValueError("unexpected holiday clause")
        rule, sep, extra = line[3:].partition("。另外,")
        label, dates = rule.removesuffix("。").split(":")
        interval, resume = dates.split("休市,")
        if not resume.endswith("起照常开市"):
            raise ValueError("missing reopening date")
        first, split, last = interval.partition("至")
        if split and not last:
            raise ValueError("incomplete holiday interval")
        values = [_date(year, v) for v in (first, last or first, resume.removesuffix("起照常开市"))]
        if sep:
            if not extra.endswith("为周末休市。") or any(
                (d := _date(year, v)).year != year or d.weekday() < 5
                for v in extra.removesuffix("为周末休市。").split("、")
            ):
                raise ValueError("unexpected additional holiday")
        periods.append([label, *map(str, values)])
    else:
        raise ValueError("truncated holiday notice")
    holidays(year, periods)
    return dict(year=year, source=HOST + path, sha256=sha256(raw).hexdigest(), periods=periods)


def _read(url: str) -> bytes:
    rate_limit_domain(url)
    with httpx.stream("GET", url, follow_redirects=False, trust_env=False, timeout=5) as response:
        if response.status_code != 200 or response.headers.get("content-type", "").split(";")[0].strip() != "text/html":
            raise ValueError("unexpected SSE response")
        body = bytearray()
        for chunk in response.iter_bytes():
            if len(body) + len(chunk) > 1_000_000:
                raise ValueError("oversized SSE notice")
            body.extend(chunk)
        return bytes(body)


def fetch(year: int, today: date) -> dict | None:
    path = notice_path(_read(INDEX), year)
    if path is None:
        return None
    if published(path, year) > today:
        raise ValueError("future SSE notice")
    return parse_notice(_read(HOST + path), path, year)
