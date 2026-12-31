"""The public Eastmoney company announcement listing."""

from __future__ import annotations

import re
from datetime import date, datetime
from dataclasses import dataclass, replace

from trade_compass_agent.data.network import rate_limit_domain, run_with_timeout
from trade_compass_agent.data.providers import ProviderError, split_symbol

SOURCE = "东方财富公告"
URL = "https://np-anotice-stock.eastmoney.com/api/security/ann"
_ARTICLE = re.compile(r"AN[0-9]{18}")
_COLUMN = re.compile(r"[0-9]{9,18}")
MAX_PDF_BYTES = 1_000_000


def equity_issuers(codes) -> dict[str, dict]:
    """The feed mixes issuer, fund and index associations, sometimes with the same six digits."""
    issuers = {}
    if not isinstance(codes, list):
        return issuers
    for entry in codes:
        if not isinstance(entry, dict):
            continue
        symbol = entry.get("stock_code")
        if not isinstance(symbol, str) or not re.fullmatch("[0-9]{6}", symbol):
            continue
        # Old receipts sometimes supply only stock_code. Preserve those in the absence of conflicting metadata.
        exchange, _ = split_symbol(symbol)
        if "market_code" in entry and str(entry["market_code"]) != ("1" if exchange == "sh" else "0"):
            continue
        if "ann_type" in entry:
            kinds = {part.strip().upper() for part in str(entry["ann_type"]).split(",")}
            if not ({"A", "INV"} & kinds) or "INDEX" in kinds:
                continue
            if any(tag in kinds and exchange != venue for tag, venue in (
                    ("SHA", "sh"), ("KCB", "sh"), ("SZA", "sz"), ("CYB", "sz"), ("ZXB", "sz"), ("BJA", "bj"))):
                continue
        issuers.setdefault(symbol, entry)
    return issuers


def document_url(article_id: str) -> str | None:
    if _ARTICLE.fullmatch(article_id):
        return f"https://pdf.dfcfw.com/pdf/H2_{article_id}_1.pdf"
    return None


def announcement_page(symbol: str, *, size: int, page: int, markets: str = "SHA,SZA",
                      first: date | None = None, last: date | None = None, timeout: float = 6) -> dict:
    import requests

    from time import monotonic

    deadline = monotonic() + timeout
    rate_limit_domain(URL)
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("announcement request expired")
    dates = {}
    if first is not None:
        dates["begin_time"] = first.isoformat()
    if last is not None:
        dates["end_time"] = last.isoformat()
    response = requests.get(
        URL,
        params={
            "sr": "-1", "page_size": str(size), "page_index": str(page), "ann_type": markets,
            "client_source": "web", "f_node": "0", "s_node": "0", "stock_list": symbol, **dates,
        },
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.eastmoney.com"},
        timeout=remaining, allow_redirects=False,
    )
    response.raise_for_status()
    value = response.json()
    data = value.get("data") if isinstance(value, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("list"), list) or value.get("success", 1) != 1:
        raise ProviderError("公告列表响应无效")
    return data


@dataclass(frozen=True)
class Announcement:
    article_id: str
    published_on: date
    title: str
    category_codes: tuple[str, ...] = ()

    @property
    def url(self) -> str:
        return document_url(self.article_id) or ""


class AnnouncementGap(ProviderError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def read_announcement_pdf(article_id: str, *, is_cancelled=None, for_bounded_parser=False,
                          public_filing=False) -> bytes:
    """Read one provider-owned document. The address derives only from its article ID."""
    import httpx

    if public_filing is True and for_bounded_parser is not True:
        raise ValueError("Public filings require bounded parsing")
    limit = MAX_PDF_BYTES
    if for_bounded_parser is True:
        from trade_compass_agent.runtime.pdf_evidence import MAX_PDF_INPUT_BYTES, PUBLIC_FILING_BYTES
        limit = PUBLIC_FILING_BYTES if public_filing is True else MAX_PDF_INPUT_BYTES
    url = document_url(article_id)
    if url is None:
        raise AnnouncementGap("invalid_document_id")

    def fetch():
        rate_limit_domain(url)
        if is_cancelled and is_cancelled():
            raise AnnouncementGap("document_cancelled")
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=6) as client:
            with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
                if response.status_code != 200:
                    if for_bounded_parser is True and response.status_code not in {404, 410}:
                        raise AnnouncementGap("document_request_failed")
                    raise AnnouncementGap("document_unavailable")
                chunks = bytearray()
                for chunk in response.iter_bytes(32768):
                    if is_cancelled and is_cancelled():
                        raise AnnouncementGap("document_cancelled")
                    chunks.extend(chunk)
                    if len(chunks) > limit:
                        raise AnnouncementGap("document_too_large")
                if not chunks.startswith(b"%PDF-"):
                    raise AnnouncementGap("invalid_document")
                return bytes(chunks)

    try:
        return run_with_timeout(fetch, 12, "announcement PDF", is_cancelled=is_cancelled)
    except (httpx.HTTPError, OSError) as exc:
        if for_bounded_parser is True:
            if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                raise TimeoutError("announcement PDF") from exc
            raise AnnouncementGap("document_request_failed") from exc
        raise AnnouncementGap("document_unavailable") from exc


def recent_announcements(symbol: str, *, since: date | None, today: date) -> list[Announcement]:
    """Read all rows back through the cursor date or fail without moving it.

    On the first successful check, cover the listing's newest date, including
    all rows with that date. The upstream date has day precision.
    """
    collected: dict[str, Announcement] = {}
    floor = since
    previous_date = today
    last_total = None
    size = 30
    for index in range(1, 4):
        data = announcement_page(symbol, size=size, page=index, markets="SHA,SZA,BJA")
        rows = data["list"]
        total = data.get("total_hits")
        if (data.get("page_index") != index or data.get("page_size") != size or type(total) is not int
                or total < 0 or len(rows) != min(size, max(total - (index - 1) * size, 0))
                or last_total is not None and total != last_total):
            raise AnnouncementGap("announcement_unverified")
        if total == 0:
            # The listing returns the same empty page for an unknown code.
            raise AnnouncementGap("announcement_coverage_unconfirmed")
        last_total = total
        for row in rows:
            if not isinstance(row, dict):
                raise AnnouncementGap("announcement_unverified")
            article_id, title, date_value = row.get("art_code"), row.get("title"), row.get("notice_date")
            codes = row.get("codes")
            if not (
                isinstance(article_id, str) and document_url(article_id)
                and isinstance(title, str) and title.strip() and len(title) <= 2000
                and isinstance(date_value, str)
                and symbol in equity_issuers(codes)
            ):
                raise AnnouncementGap("announcement_unverified")
            try:
                stamp = datetime.fromisoformat(date_value).date()
            except ValueError as exc:
                raise AnnouncementGap("announcement_unverified") from exc
            if stamp > previous_date:
                raise AnnouncementGap("announcement_unverified")
            previous_date = stamp
            floor = floor or stamp
            if stamp < floor:
                return list(collected.values())
            columns = row.get("columns")
            codes = tuple(sorted({col["column_code"] for col in columns
                                  if isinstance(col, dict) and isinstance(col.get("column_code"), str)
                                  and _COLUMN.fullmatch(col["column_code"])})) if isinstance(columns, list) else ()
            # Incomplete classifications cannot rule out a material disclosure.
            if isinstance(columns, list) and any(
                not isinstance(col, dict) or col.get("column_code") not in codes for col in columns
            ):
                codes = ()
            item = Announcement(article_id, stamp, title.strip(), codes)
            if previous := collected.get(article_id):
                if (previous.published_on, previous.title) != (item.published_on, item.title):
                    raise AnnouncementGap("announcement_unverified")
                if previous.category_codes != item.category_codes:
                    item = replace(item, category_codes=())
            collected[article_id] = item
        if index * size >= total:
            return list(collected.values())
    raise AnnouncementGap("announcement_window_exceeded")
