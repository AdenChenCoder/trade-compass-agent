"""Verify corporate calendar dates against the issuer's public disclosure."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from time import monotonic
from unicodedata import normalize
from zoneinfo import ZoneInfo

import requests

from trade_compass_agent.data.announcements import MAX_PDF_BYTES
from trade_compass_agent.data.network import rate_limit_domain
from trade_compass_agent.llm.providers import LLMExecutionCancelled, _remaining_request_time, check_execution_active, llm_request_deadline
from trade_compass_agent.runtime.pdf_evidence import extract_pdf

KINDS = {"dividend_record": "dividend", "dividend_ex": "dividend", "unlock": "unlock"}
GAPS = {
    "not_located": "查询范围内未找到可核对的原公告", "incomplete_listing": "原公告列表未读全",
    "unreadable": "公告正文暂不可读", "unmatched_date": "公告正文未确认所列日期",
    "conflict": "公告日期有冲突或存在更正", "budget": "本次未完成原公告核对",
}
_SEARCH = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
_SEARCH_PAGE = "https://www.cninfo.com.cn/new/commonUrl/pageOfSearch?url=disclosure/list/search"
_PDF_HOST = "https://static.cninfo.com.cn/"
_TERMS = {"dividend": "权益分派实施", "unlock": "上市流通"}
_TITLES = {"dividend": re.compile(r"(?:权益分派|分红派息)实施"),
           "unlock": re.compile(r"(?:限售股|限售股份|限制性股票).{0,24}(?:上市流通|解除限售)")}
_ADVISER = re.compile(r"核查意见|法律意见|保荐工作报告|独立财务顾问报告")
_CORRECTION = re.compile(r"更正|补充公告|取消|变更|延期|终止实施|撤回")
_HEADER = re.compile(r"(?:证券|股票)代码[:：]?([0-9]{6})(?![0-9])")
_DATE = r"(?P<year>20\d{2})[年/.-](?P<month>\d{1,2})[月/.-](?P<day>\d{1,2})(?:日|(?!\d))"
_DATE_CELL = re.compile(_DATE)
_NONCURRENT_DATE = re.compile(r"(?:原|调整前|原定|原计划|变更前|取消的|[BH]股|境外上市外资股)$")
_DATE_LABELS = {
    "dividend_record": r"股权登记日",
    "dividend_ex": r"除权日\(除息日\)|除权除息日|除权\(息\)日|除息日|除权日",
    "unlock": r"(?:本次)?(?:股票|限售股(?:份)?)?上市流通(?:的)?(?:日期|时间)",
}
_DATES = {kind: re.compile(rf"(?:{label})(?:为|是)?[:：]?{_DATE}") for kind, label in _DATE_LABELS.items()}
_AMOUNTS = {
    "unlock": re.compile(r"本次(?:股票|限售股(?:份)?)?上市流通(?:股份)?(?:总数|总数量|数量)[:为]?(?P<value>[0-9,]+)股"),
    "dividend": re.compile(r"每(?P<unit>10)?股(?:派发)?(?:人民币)?现金(?:红利|股利)(?:人民币)?(?P<value>[0-9]+(?:\.[0-9]+)?)元\(含税"),
}
_PAGE_SIZE = 30
_MAX_PAGES = 6
_LOOKBACK = timedelta(days=21)
_DOCS_PER_COMPANY = 3


@dataclass(frozen=True)
class Notice:
    id: str
    security: str
    day: str
    url: str
    correction: bool


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", normalize("NFKC", text))


def _notice(row, kind, targets, published):
    code, column, title = (row.get(key) for key in ("secCode", "pageColumn", "announcementTitle"))
    if not all(isinstance(value, str) for value in (code, column, title)):
        return None
    exchange = {"SHZB": "SH", "SHKCB": "SH", "SZZB": "SZ", "SZCY": "SZ", "BJS": "BJ"}.get(column)
    security = f"{code}.{exchange}"
    if security not in targets or _ADVISER.search(title) or not _TITLES[kind].search(title):
        return None
    # An award/registration announcement may mention the listing of newly
    # awarded shares. Its date is not the release of an existing restriction.
    if kind == "unlock" and re.search(r"授予(?:结果|登记|完成|股份)|新增(?:股份|股票)上市", title):
        return None
    article, path = (row.get(key) for key in ("announcementId", "adjunctUrl"))
    if (not isinstance(article, str) or not re.fullmatch(r"[0-9]{10}", article)
            or not isinstance(path, str)):
        return None
    expected = f"finalpage/{published.isoformat()}/{article}.PDF"
    if row.get("adjunctType") != "PDF" or path != expected:
        return None
    return Notice(article, security, published.isoformat(), _PDF_HOST + expected, bool(_CORRECTION.search(title)))


def _read_notice_pages(kind, targets, first, last, deadline):
    from trade_compass_agent.data.corporate_calendar import CalendarGap, _request

    notices = set()
    seen = set()
    count = None
    for page in range(1, _MAX_PAGES + 1):
        try:
            result = _request(_SEARCH, _SEARCH_PAGE, deadline, form={
                "pageNum": page, "pageSize": _PAGE_SIZE, "column": "szse", "tabName": "fulltext",
                "searchkey": _TERMS[kind], "seDate": f"{first.isoformat()}~{last.isoformat()}",
                "sortName": "time", "sortType": "desc", "isHLtitle": "false",
            })
        except CalendarGap:
            return notices, seen, count, False
        total = result.get("totalAnnouncement") if isinstance(result, dict) else None
        if type(total) is not int or total < 0 or (count is not None and count != total):
            return notices, seen, count, False
        count = total
        rows = result.get("announcements")
        more = page * _PAGE_SIZE < total
        if rows is None and total == 0:
            rows = []
        if not isinstance(rows, list) or len(rows) != min(_PAGE_SIZE, total - (page - 1) * _PAGE_SIZE) or result.get("hasMore") is not more:
            return notices, seen, count, False
        for row in rows:
            if not isinstance(row, dict):
                return notices, seen, count, False
            article, stamp = row.get("announcementId"), row.get("announcementTime")
            if not isinstance(article, str) or article in seen or type(stamp) is not int or not 0 < stamp < 4102444800000:
                return notices, seen, count, False
            published = datetime.fromtimestamp(stamp / 1000, ZoneInfo("Asia/Shanghai")).date()
            if not first <= published <= last:
                return notices, seen, count, False
            seen.add(article)
            if notice := _notice(row, kind, targets, published):
                notices.add(notice)
        if not more:
            return notices, seen, count, True
    return notices, seen, count, False


def _list_notices(kind, targets, first, last, deadline):
    notices, seen, expected, complete = _read_notice_pages(kind, targets, first, last, deadline)
    if complete or not seen or first == last or monotonic() >= deadline:
        return notices, seen, complete
    # A shifting market-wide page can repeat a disclosure and drop another at
    # the boundary. Read disjoint dates under the same deadline and verify that
    # they still account for what was observed before pagination broke.
    middle = first + timedelta(days=(last - first).days // 2)
    newer, newer_ids, new_complete = _list_notices(kind, targets, middle + timedelta(days=1), last, deadline)
    older, older_ids, old_complete = _list_notices(kind, targets, first, middle, deadline)
    recovered = newer | older
    recovered_ids = newer_ids | older_ids
    complete = (new_complete and old_complete and not (newer_ids & older_ids)
                and len(recovered_ids) == expected and seen <= recovered_ids and notices <= recovered)
    return notices | recovered, seen | recovered_ids, complete


def _read_document(notice, deadline):
    try:
        with llm_request_deadline(deadline):
            rate_limit_domain(notice.url)
            timeout = min(5, _remaining_request_time() or 5)
            with requests.get(notice.url, timeout=timeout, stream=True, allow_redirects=False,
                              headers={"Accept-Encoding": "identity"}) as response:
                if response.status_code != 200:
                    return None
                body = bytearray()
                for chunk in response.iter_content(32768):
                    check_execution_active()
                    body.extend(chunk)
                    if len(body) > MAX_PDF_BYTES:
                        return None
            return extract_pdf(bytes(body), max_chars=24000) if body.startswith(b"%PDF-") else None
    except (requests.RequestException, TimeoutError, LLMExecutionCancelled):
        # Respect an enclosing workflow's deadline and cancellation. Only a
        # failure inside this bounded verification is a source gap.
        check_execution_active()
        return None


def _passages(document, pattern):
    for page in document.get("pages", []):
        lines = (page.get("text") or "").splitlines()
        for index, line in enumerate(lines):
            quote = "\n".join(lines[index:index + 2])
            current = _compact(line)
            for match in pattern.finditer(_compact(quote)):
                if match.start() < len(current) and len(quote) <= 350:
                    yield match, {"page": page["page"], "quote": quote}


def _matched_date(match):
    try:
        return date(*(int(match[name]) for name in ("year", "month", "day"))).isoformat()
    except ValueError:
        return ""


def _text_dates(text, kind):
    for match in _DATES[kind].finditer(_compact(text)):
        if not _NONCURRENT_DATE.search(match.string[:match.start()]):
            yield _matched_date(match)


def _date_cell(label, cell, kind):
    if not isinstance(label, str) or not isinstance(cell, str) or not re.fullmatch(_DATE_LABELS[kind], _compact(label)):
        return ""
    match = _DATE_CELL.fullmatch(_compact(cell))
    return _matched_date(match) if match else ""


def _table_dates(document, kind):
    for page in document.get("pages", []):
        for table in page.get("tables", []):
            rows = table.get("rows") or []
            if len(rows) < 2:
                continue
            # The label and date must share a real column. A class column, if
            # present, binds the event to A shares before extracting the date.
            labels = [_compact(cell or "") for cell in rows[0]]
            classes = [index for index, label in enumerate(labels) if label in {"股份类别", "证券类别", "股票类别"}]
            if len(classes) > 1 or (not classes and len(rows) != 2):
                continue
            for row_index, cells in enumerate(rows[1:], start=1):
                if len(cells) != len(labels) or (classes and _compact(cells[classes[0]] or "") != "A股"):
                    continue
                for column, (header, value) in enumerate(zip(rows[0], cells)):
                    if day := _date_cell(header, value, kind):
                        yield day, {"page": page["page"], "table": table["index"], "row": row_index,
                                    "column": column, "label": header, "cell": value}


def _body_dates(document, kind):
    dates = {}
    for match, passage in _passages(document, _DATES[kind]):
        if not _NONCURRENT_DATE.search(match.string[:match.start()]) and (value := _matched_date(match)):
            dates.setdefault(value, passage)
    for value, evidence in _table_dates(document, kind):
        dates.setdefault(value, evidence)
    return dates


def _amount_value(match, family):
    value = match["value"]
    if family == "unlock" and not re.fullmatch(r"[1-9]\d{0,11}|[1-9]\d{0,2}(?:,\d{3}){1,3}", value):
        return None
    if family == "dividend" and (len(value) > 16 or not 0 < float(value) < 10000):
        return None
    units = int(match["unit"] or "1") if family == "dividend" else 0
    return value.replace(",", ""), units


def _amount(document, family):
    amounts = {value: passage for match, passage in _passages(document, _AMOUNTS[family])
               if (value := _amount_value(match, family)) is not None}
    if len(amounts) == 1:
        (value, units), evidence = next(iter(amounts.items()))
        return {"value": value, "per_shares": units, **evidence}


def _issuer_header(page, security, family):
    header = "\n".join((page.get("text") or "").splitlines()[:5])
    if (len(header) <= 500 and set(_HEADER.findall(_compact(header))) == {security[:6]}
            and _TITLES[family].search(_compact(header))):
        return header


def dividend_terms(document, security):
    """Extract a complete set of terms from an already parsed implementation notice."""
    if document.get("status") != "extracted" or document.get("limitations"):
        return
    pages = document.get("pages")
    if not pages or pages[0].get("page") != 1 or not _issuer_header(pages[0], security, "dividend"):
        return
    record = _body_dates(document, "dividend_record")
    ex = _body_dates(document, "dividend_ex")
    amount = _amount(document, "dividend")
    if len(record) != 1 or len(ex) != 1 or not amount:
        return
    r, e = next(iter(record)), next(iter(ex))
    if r < e:
        return dict(record=r, ex=e, amount=amount["value"], per_shares=amount["per_shares"],
                    record_page=record[r]["page"], ex_page=ex[e]["page"], amount_page=amount["page"])


def _details(document, notice, kind, event_day):
    if not document or document.get("status") not in {"extracted", "partial"}:
        return {"state": "unreadable"}
    pages = document.get("pages", [])
    if not pages or pages[0].get("page") != 1:
        return {"state": "unreadable"}
    family = KINDS[kind]
    header = _issuer_header(pages[0], notice.security, family)
    if not header:
        return {"state": "unmatched_date"}
    dates = _body_dates(document, kind)
    if len(dates) > 1 or (dates and event_day not in dates):
        return {"state": "conflict"}
    if not dates:
        return {"state": "unmatched_date"}
    receipt = {"state": "confirmed", "security": notice.security, "kind": kind, "day": event_day,
               "notice_id": notice.id, "published_on": notice.day, "url": notice.url, "sha256": document["sha256"],
               "header": header, "date_evidence": dates[event_day]}
    if amount := _amount(document, family):
        receipt["amount"] = amount
    return receipt


def confirm_events(events, day, *, seconds=19):
    """Attach provenance only to applicable rows from the current owned snapshot."""
    staged = [row for row in events if row["kind"] in KINDS]
    deadline = monotonic() + seconds
    notices = {}
    coverage = {}
    for family in _TERMS:
        targets = {row["security"] for row in staged if KINDS[row["kind"]] == family}
        if targets:
            found, _, coverage[family] = _list_notices(family, targets, day - _LOOKBACK, day, deadline)
            for notice in sorted(found, key=lambda notice: (notice.day, notice.id, notice.correction), reverse=True):
                notices.setdefault((family, notice.security), []).append(notice)
    documents = {}
    for row in staged:
        kind, event_day = row["kind"], row["day"]
        family = KINDS[kind]
        matching = notices.get((family, row["security"]), [])
        state = "not_located" if coverage[family] else "incomplete_listing"
        if any(notice.correction for notice in matching) or len(matching) > _DOCS_PER_COMPANY:
            row["issuer_confirmation"] = {"state": "conflict"}
            continue
        results = []
        for notice in matching:
            if monotonic() >= deadline:
                state = "budget"
                break
            if notice.url not in documents:
                documents[notice.url] = _read_document(notice, deadline)
            results.append(_details(documents[notice.url], notice, kind, event_day))
        else:
            valid = [result for result in results if result["state"] == "confirmed"]
            if coverage[family] and len(valid) == len(results) == 1:
                row["issuer_confirmation"] = valid[0]
                continue
            for failure in ("conflict", "unreadable", "unmatched_date"):
                if any(result["state"] == failure for result in results) or (failure == "conflict" and len(valid) > 1):
                    state = failure
                    break
        row["issuer_confirmation"] = {"state": state}
    check_execution_active()


def valid_confirmation(row):
    confirmation = row.get("issuer_confirmation")
    if not isinstance(confirmation, dict) or confirmation.get("state") != "confirmed" or row.get("kind") not in KINDS:
        return None
    if any(confirmation.get(key) != row.get(key) for key in ("security", "kind", "day")):
        return None
    article, published, url = (confirmation.get(key) for key in ("notice_id", "published_on", "url"))
    if (not isinstance(article, str) or not re.fullmatch(r"[0-9]{10}", article)
            or not isinstance(published, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", published)
            or url != f"{_PDF_HOST}finalpage/{published}/{article}.PDF"
            or not re.fullmatch(r"[a-f0-9]{64}", str(confirmation.get("sha256", "")))):
        return None
    try:
        event_day = date.fromisoformat(row["day"])
        if not event_day - _LOOKBACK <= date.fromisoformat(published) <= event_day:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    header, evidence = confirmation.get("header"), confirmation.get("date_evidence")
    if (not isinstance(header, str) or not isinstance(evidence, dict) or not isinstance(row.get("security"), str)
            or set(_HEADER.findall(_compact(header))) != {row["security"][:6]}
            or not _TITLES[KINDS[row["kind"]]].search(_compact(header))
            or type(evidence.get("page")) is not int or not 1 <= evidence["page"] <= 20):
        return None
    if isinstance(evidence.get("quote"), str):
        dates = set(_text_dates(evidence["quote"], row["kind"]))
    elif (all(type(evidence.get(key)) is int for key in ("table", "row", "column"))
          and evidence["table"] >= 1 and evidence["row"] >= 1 and evidence["column"] >= 0):
        dates = {_date_cell(evidence.get("label"), evidence.get("cell"), row["kind"])}
    else:
        return None
    return confirmation if dates == {row["day"]} else None


def amount_text(confirmation):
    family = KINDS[confirmation["kind"]]
    amount = confirmation.get("amount")
    if not isinstance(amount, dict) or not isinstance(amount.get("quote"), str):
        return ""
    values = {_amount_value(match, family) for match in _AMOUNTS[family].finditer(_compact(amount["quote"]))}
    value, units = amount.get("value"), amount.get("per_shares")
    if (not isinstance(value, str) or type(units) is not int or values != {(value, units)}
            or type(amount.get("page")) is not int or not 1 <= amount["page"] <= 20):
        return ""
    if family == "unlock":
        return f" · 上市流通 {int(value):,} 股"
    shares = "每股" if units == 1 else "每 10 股"
    return f" · {shares}派 {value} 元（含税）"


def document_link(confirmation):
    return f"{confirmation['url']}#page={confirmation['date_evidence']['page']}"
