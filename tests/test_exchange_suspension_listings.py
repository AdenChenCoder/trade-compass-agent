from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
import requests

from trade_compass_agent.data import suspensions
from trade_compass_agent.data.suspensions import (
    SuspensionGap, read_market_suspensions, read_suspension_listing, suspension_notice_at,
)


DAY = date(2026, 12, 2)
SHANGHAI = ZoneInfo("Asia/Shanghai")


def sh_row(symbol, first="20261201", last="", kind="LXTP", window="", control="TR"):
    return {"productCode": symbol, "type": kind, "controlType": control,
            "startStopDate": first, "endStopDate": last, "stopTime": window}


def sh_page(*rows, page=1, size=25, total=None):
    total = len(rows) if total is None else total
    return {"sqlId": "GW_PL_JYTS_TFPXX", "actionErrors": [], "pageHelp": {
        "pageNo": page, "pageSize": size, "total": total, "pageCount": (total + size - 1) // size,
    }, "result": list(rows)}


def bulletin(number, code="601091", day=DAY):
    return {"id": f"{number:032X}", "title": f"关于样本（{code}）盘中临时停牌的公告", "publishDate": day.isoformat()}


def bulletin_page(*rows, page=1, size=50, total=None):
    return {**sh_page(*rows, page=page, size=size, total=total), "sqlId": "SSE_PZLSTP_LBYCX"}


def bulletin_body(row, start, end, *, code="601091", board=1):
    body = f"本所决定，自2026年12月02日{start}开始暂停样本 （{code}）交易，自2026年12月02日{end}起恢复交易。"
    detail = {**row, "content": body, "tpType": board}
    return {**sh_page(detail, size=50), "sqlId": "SSE_PZLSTP_ZW"}


def sz_page(*rows):
    return [{"metadata": {"catalogid": "1798", "tabkey": "tab1", "pageno": 1, "pagesize": 10,
                          "pagecount": int(bool(rows)), "recordcount": len(rows)}, "data": list(rows)}]


def sz_bulletin(number, start, end, *, code="001381", name="N样本", day=DAY):
    return {"id": str(number), "chnlcode": "tempsuspension_news", "doctype": "html",
            "docpubtime": int(at(10, day=day).timestamp() * 1000), "doctitle": f"关于“{name}”盘中临时停牌的公告",
            "docpuburl": f"http://www.szse.cn/disclosure/notice/temp/t{day:%Y%m%d}_{number}.html",
            "doccontent": f" “{name}”（{code}）发生价格异动，本所自今日{start}起对该证券实施临时停牌，于{end}复牌。"}


def sz_bulletin_page(*rows, page=1, size=20, total=None):
    return {"data": list(rows), "currentPage": page if rows else 0, "pageSize": size,
            "totalSize": len(rows) if total is None else total}


def bse_source(monkeypatch, *windows):
    from trade_compass_agent.data import bse_company_suspensions, bse_suspensions
    from trade_compass_agent.data.suspensions import SuspensionListing

    code = "920229"
    title = f"关于N样本({code})盘中临时停牌的公告"
    titles = [title] + [title + str(index) for index in range(2, len(windows) + 1)]
    headings = "".join(f'<tr class ="head"><td>({code}) 样本：{heading}</td></tr>' for heading in titles)
    day = DAY.isoformat()
    listing = f'<input name="tradedate" value="{day}"><table class="list_div"><tr><td><span style="color:red">停牌</span>{headings}</table>'

    def entry(published, identifier, heading):
        return (f"{published}&nbsp;<a target='_blank' "
                f"href='/corp/view/vCB_AllBulletinDetail.php?stockid={code}&id={identifier}'>{heading}</a><br>")

    older = entry("2026-12-01", 100, "日常公告")
    entries = [entry(day, index, heading) for index, heading in enumerate(titles, 1)]
    pages = {1: f'<div class="datelist"><ul>{entries[-1]}</ul>第1页&nbsp;下一页</div>',
             2: f'<div class="datelist"><ul>{"".join(reversed(entries[:-1]))}{older}</ul>第2页&nbsp;</div>'}
    docs = {}
    for index, (start, end) in enumerate(windows, 1):
        docs[f"{bse_suspensions._DOCUMENT}2026/2026-12/{day}/{index}.HTML"] = (
            f'<div class="top_title">{title}</div><span class="date_span">{day}</span><div class="in_main clearfix" >'
            f"<p>今日N样本({code})竞价交易出现《北京证券交易所交易规则》规定的临时停牌情形，"
            f"本所自2026年12月02日{start}起对N样本({code})实施临时停牌，于2026年12月02日{end}复牌。</p>"
            "<p>北京证券交易所</p></div>"
        )

    def fetch(url, _deadline, *, params=None, encoding="gb18030"):
        if url == bse_suspensions._DAILY:
            assert params == {"tradedate": day}
            return listing
        if url == bse_suspensions._ARCHIVE:
            assert params["stockid"] == code
            return pages[params["Page"]]
        assert encoding == "utf-8"
        return docs[url]

    monkeypatch.setattr(bse_suspensions, "_html", fetch)
    monkeypatch.setattr(bse_company_suspensions, "read_company_suspensions", lambda day, *_a, **_kw:
                        SuspensionListing("bj", day, bse_company_suspensions.ANNOUNCEMENTS, (), ()))
    return pages, docs


def at(hour, minute=0, *, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=SHANGHAI)


@pytest.fixture
def exchange(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(suspensions, "rate_limit_domain", lambda url: None)
    calls = []

    def setup(*responses):
        pages = iter(responses)

        def get(url, **kwargs):
            calls.append((url, kwargs))
            value = next(pages)
            if isinstance(value, Exception):
                raise value
            return SimpleNamespace(status_code=200, json=lambda: value)

        monkeypatch.setattr(suspensions.requests, "get", get)
        monkeypatch.setattr(suspensions.requests, "post", get)
        return calls

    return setup


@pytest.mark.parametrize("symbol", [None, "920229"])
def test_north_exchange_checks_both_halting_windows_and_exact_boundaries(monkeypatch, symbol):
    _, docs = bse_source(monkeypatch, ("10时06分10秒", "10时16分10秒"), ("10时17分33秒", "10时27分33秒"))
    listing = read_market_suspensions("bj", DAY, symbol=symbol)
    for minute, sec, state, index in ((6, 9, "scheduled", 0), (6, 10, "in_effect", 0),
                                      (16, 10, "ended", 0), (17, 33, "in_effect", 1), (27, 33, "ended", 1)):
        actual, notice = suspension_notice_at(listing, "920229", at(10, minute).replace(second=sec))
        assert actual == state and notice.source_url == list(docs)[index]
    assert suspension_notice_at(listing, "920079", at(10, 7)) == ("not_listed", None)


@pytest.mark.parametrize("invalid", ["missing_announcement", "other_security", "other_publication_day"])
def test_north_exchange_preserves_gap_when_a_window_cannot_be_verified(monkeypatch, invalid):
    pages, docs = bse_source(monkeypatch, ("10时06分10秒", "10时16分10秒"), ("10时17分33秒", "10时27分33秒"))
    first = next(iter(docs))
    if invalid == "missing_announcement":
        pages[2] = pages[2][pages[2].index("2026-12-01"):]
        pages[2] = '<div class="datelist"><ul>' + pages[2]
    elif invalid == "other_security":
        docs[first] = docs[first].replace("今日N样本(920229)", "今日N样本(920079)")
    else:
        docs[first] = docs[first].replace('<span class="date_span">2026-12-02', '<span class="date_span">2026-12-01')
    listing = read_market_suspensions("bj", DAY)
    assert suspension_notice_at(listing, "920229", at(10, 7)) == ("unconfirmed", None)


def test_shenzhen_intraday_search_matches_seconds_and_original_links_across_pages(exchange):
    first = sz_bulletin(623683, "10时33分39秒", "10时43分40秒")
    second = sz_bulletin(623684, "10时45分52秒", "10时55分53秒")
    bond = sz_bulletin(623685, "10时45分52秒", "10时55分53秒", code="127118", name="样本转债")
    calls = exchange(sz_page({"zqdm": "001381", "tpkssj": "2026-12-02 10:33:39", "fpkssj": "2026-12-02 10:43:40"}),
                     sz_bulletin_page(bond, second, size=2, total=3),
                     sz_bulletin_page(first, page=2, size=2, total=3))
    listing = read_market_suspensions("sz", DAY)
    assert listing.coverage_gap is None and len(listing.intraday.notices) == 2
    for minute, second_value, expected, identifier in ((33, 38, "scheduled", 623683), (33, 39, "in_effect", 623683),
                                                       (43, 39, "in_effect", 623683), (43, 40, "ended", 623683),
                                                       (45, 52, "in_effect", 623684), (55, 53, "ended", 623684)):
        state, notice = suspension_notice_at(listing, "001381", at(10, minute).replace(second=second_value))
        assert state == expected and notice.source_url.endswith(f"_{identifier}.html")
    assert suspension_notice_at(listing, "127118", at(10, 46)) == ("not_listed", None)
    forms = [options["data"] for _url, options in calls[1:]]
    assert [form["currentPage"] for form in forms] == [1, 2]
    assert all(form["time"] == int(at(0).timestamp() * 1000) and not options["allow_redirects"]
               for form, (_url, options) in zip(forms, calls[1:], strict=True))


def test_shenzhen_invalid_page_identity_is_coverage_gap(exchange):
    row = sz_bulletin(623683, "10时33分39秒", "10时43分40秒", day=date(2026, 12, 1))
    exchange(sz_page(), sz_bulletin_page(row))
    listing = read_market_suspensions("sz", DAY)
    assert listing.coverage_gap == "listing_unverified" and listing.intraday is None
    assert suspension_notice_at(listing, "001381", at(10, 40)) == ("not_listed", None)


def test_shenzhen_missing_source_and_empty_index_stay_distinct(exchange):
    valid = sz_bulletin(623683, "14时54分58秒", "14时57分00秒")
    exchange(requests.Timeout(), sz_bulletin_page(valid), sz_page(), sz_bulletin_page())
    listing = read_market_suspensions("sz", DAY, symbol="001381")
    assert listing.coverage_gap == "source_unavailable"
    assert suspension_notice_at(listing, "001381", at(14, 56))[0] == "in_effect"
    assert suspension_notice_at(listing, "001381", at(14, 57))[0] == "ended"
    blank = read_market_suspensions("sz", DAY)
    assert blank.coverage_gap is None and suspension_notice_at(blank, "001381", at(14, 56)) == ("not_listed", None)


@pytest.mark.parametrize("change", [{"doctitle": "关于“N另一证券”盘中临时停牌的公告"},
                                     {"docpuburl": "https://example.test/notices/t20261202_623683.html"},
                                     {"doccontent": " “N样本”（001381）本所自今日10时起对该证券实施临时停牌。"}])
def test_shenzhen_unverifiable_intraday_bulletin_never_replaces_regular_halt(exchange, change):
    row = {**sz_bulletin(623683, "10时33分39秒", "10时43分40秒"), **change}
    exchange(sz_page({"zqdm": "001381", "tpkssj": "2026-12-02 开市", "fpkssj": "2026-12-03 开市"}),
             sz_bulletin_page(row), sz_page(), sz_bulletin_page(row))
    active = read_market_suspensions("sz", DAY)
    assert suspension_notice_at(active, "001381", at(10, 40))[1].source_url.endswith("/memo/index.html")
    unconfirmed = read_market_suspensions("sz", DAY)
    assert suspension_notice_at(unconfirmed, "001381", at(10, 40)) == ("unconfirmed", None)


def test_shanghai_intersecting_day_and_session_times(exchange):
    calls = exchange(sh_page(
        sh_row("603030"), sh_row("688121", first="20261029", last="20261202"),
        sh_row("601555", first="20261202", last="20261202", kind="LSTP", window="930"),
        sh_row("600381", first="20261202", last="20261202", kind="LSTP", window="unknown"),
        sh_row("603213", first="20261204"),
        sh_row("360003"), sh_row("689009"), sh_row("110081", control="GB"),
    ))
    listing = read_suspension_listing("sh", DAY)
    assert calls[0][1]["params"]["startStopDate"] == calls[0][1]["params"]["endStopDate"] == "20261202"
    assert calls[0][1]["allow_redirects"] is False
    cases = {notice.symbol: notice for notice in listing.notices}
    assert set(cases) == {"603030", "688121", "601555"}
    assert cases["603030"].state_at(at(10)) == "in_effect"
    assert cases["603030"].state_at(at(10, day=date(2026, 12, 3))) == "unconfirmed"
    assert cases["688121"].state_at(at(14, 59)) == "in_effect"
    assert cases["688121"].state_at(at(15)) == "ended"
    assert cases["601555"].state_at(at(9, 29)) == "scheduled"
    assert cases["601555"].state_at(at(10, 29)) == "in_effect"
    assert cases["601555"].state_at(at(10, 30)) == "ended"
    assert listing.unparsed_symbols == ("600381", "603213")


def test_shenzhen_retains_resume_time_and_uncertain_ongoing_record(exchange):
    calls = exchange(sz_page(
        {"zqdm": "000698", "tpkssj": "2026-12-02 开市", "fpkssj": "2026-12-03 开市"},
        {"zqdm": "002512", "tpkssj": "2026-12-01 开市", "fpkssj": "2026-12-02 10:30:00"},
        {"zqdm": "002717", "tpkssj": "2026-10-13 开市", "fpkssj": ""},
        {"zqdm": "159501", "tpkssj": "2026-12-02 开市", "fpkssj": "2026-12-02 10:30:00"},
    ))
    listing = read_suspension_listing("sz", DAY, since=date(2026, 10, 1))
    assert calls[0][1]["params"]["txtKsrq"] == "2026-10-01"
    cases = {notice.symbol: notice for notice in listing.notices}
    assert set(cases) == {"000698", "002512", "002717"}
    assert cases["000698"].starts_at == at(9, 30)
    assert cases["000698"].ends_at == at(9, 30, day=date(2026, 12, 3))
    assert cases["000698"].state_at(at(9, 30)) == "in_effect"
    assert cases["002512"].state_at(at(10, 30)) == "ended"
    assert cases["002717"].state_at(at(10)) == "unconfirmed"


def test_checks_every_page_and_keeps_empty_distinct_from_failure(exchange):
    calls = exchange(sh_page(sh_row("603030"), size=1, total=2),
                     sh_page(sh_row("688059"), page=2, size=1, total=2), sz_page())
    assert [item.symbol for item in read_suspension_listing("sh", DAY).notices] == ["603030", "688059"]
    assert calls[1][1]["params"]["pageHelp.pageNo"] == 2
    assert read_suspension_listing("sz", DAY).notices == ()


def test_stock_filter_requires_exact_identity_in_source_response(exchange):
    calls = exchange(sh_page(sh_row("603030")), sh_page(sh_row("688059")))
    assert read_suspension_listing("sh", DAY, symbol="603030").notices[0].symbol == "603030"
    with pytest.raises(SuspensionGap, match="listing_unverified"):
        read_suspension_listing("sh", DAY, symbol="603030")
    assert [item[1]["params"]["productCode"] for item in calls] == ["603030", "603030"]
    with pytest.raises(ValueError, match="stock exchange"):
        read_suspension_listing("sz", DAY, symbol="603030")


def test_intraday_bulletins_add_independent_intervals_and_exact_document_links(exchange):
    first, second, unrelated = bulletin(1), bulletin(2), bulletin(3, "688837")
    calls = exchange(sh_page(), bulletin_page(second, unrelated, size=2, total=3),
                     bulletin_page(first, page=2, size=2, total=3),
                     bulletin_body(second, "13时03分10秒", "13时13分10秒"),
                     bulletin_body(first, "10时06分", "10时16分"))
    listing = read_market_suspensions("sh", DAY, symbol="601091")
    assert listing.coverage_gap is None and listing.notices == ()
    assert suspension_notice_at(listing, "601091", at(10, 5))[0] == "scheduled"
    morning = suspension_notice_at(listing, "601091", at(10, 6))
    assert morning[0] == "in_effect" and morning[1].source_url.endswith(first["id"])
    assert suspension_notice_at(listing, "601091", at(10, 16))[0] == "ended"
    assert suspension_notice_at(listing, "601091", at(13, 3))[0] == "ended"
    second_state = suspension_notice_at(listing, "601091", at(13, 3).replace(second=10))
    assert second_state[0] == "in_effect" and second_state[1].source_url.endswith(second["id"])
    assert suspension_notice_at(listing, "601091", at(13, 13).replace(second=10))[0] == "ended"
    assert [value[1]["params"].get("id") for value in calls[3:]] == [second["id"], first["id"]]
    assert all(not kwargs["allow_redirects"] for _url, kwargs in calls)


def test_intraday_stock_identity_and_failure_stay_uncertain_without_displacing_valid_ordinary_halt(exchange):
    bulletin_st = bulletin(1, "688837")
    exchange(sh_page(sh_row("603030")), bulletin_page(bulletin_st),
             bulletin_body(bulletin_st, "10时06分", "10时16分", code="688143", board=2))
    listing = read_market_suspensions("sh", DAY)
    assert suspension_notice_at(listing, "688837", at(10, 7)) == ("unconfirmed", None)
    assert suspension_notice_at(listing, "603030", at(10, 7))[0] == "in_effect"
    assert suspension_notice_at(listing, "688143", at(10, 7)) == ("not_listed", None)


def test_intraday_positive_survives_regular_source_failure_and_bonds_are_ignored(exchange):
    stock, bond = bulletin(1, "688837"), bulletin(2, "110081")
    calls = exchange(requests.Timeout(), bulletin_page(bond, stock),
                     bulletin_body(stock, "13时30分", "13时40分", code="688837", board=2))
    listing = read_market_suspensions("sh", DAY)
    assert listing.coverage_gap == "source_unavailable"
    assert suspension_notice_at(listing, "688837", at(13, 32))[0] == "in_effect"
    assert suspension_notice_at(listing, "110081", at(13, 32)) == ("not_listed", None)
    assert len(calls) == 3


def test_reordered_intraday_query_preserves_gap_and_verified_regular_result(exchange):
    earlier = bulletin(1, day=date(2026, 12, 1))
    exchange(sh_page(sh_row("603030")), bulletin_page(earlier, bulletin(2)))
    listing = read_market_suspensions("sh", DAY)
    assert listing.coverage_gap == "listing_unverified"
    assert suspension_notice_at(listing, "601091", at(10)) == ("not_listed", None)
    assert suspension_notice_at(listing, "603030", at(10))[0] == "in_effect"


@pytest.mark.parametrize(("responses", "reason"), [
    ((requests.Timeout(),), "source_unavailable"),
    ((sh_page(sh_row("603030"), size=1, total=5),), "listing_incomplete"),
    ((sh_page(sh_row("603030"), size=1, total=2), sh_page(sh_row("688059"), page=1, size=1, total=2)), "listing_unverified"),
    ((sh_page(sh_row("603030"), size=1, total=2), sh_page(sh_row("603030"), page=2, size=1, total=2)), "listing_unverified"),
])
def test_rejects_failed_repeated_and_incomplete_pages(exchange, responses, reason):
    exchange(*responses)
    with pytest.raises(SuspensionGap, match=reason):
        read_suspension_listing("sh", DAY)
