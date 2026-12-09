from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from trade_compass_agent.data import bse_company_suspensions as company, bse_suspensions as intraday
from trade_compass_agent.data.suspensions import (
    SuspensionGap, SuspensionListing, SuspensionNotice, read_market_suspensions, suspension_notice_at,
)

ZONE = ZoneInfo("Asia/Shanghai")
CODE = "920685"
FIRST = "AN202607151826989966"
RESUME = "AN202607291827459022"


def at(day, hour=9, minute=30):
    return datetime(2026, 7, day, hour, minute, tzinfo=ZONE)


@pytest.fixture
def company_source(monkeypatch):
    def row(article, filed, title, hour):
        return {"art_code": article, "notice_date": f"2026-07-{filed} 00:00:00",
                "title": f"样本:{title}", "display_time": f"2026-07-{filed} {hour}:30:00:120",
                "codes": [{"stock_code": CODE, "ann_type": "A,BJA"}]}

    docs = {
        FIRST: "经向北京证券交易所申请，本公司股票自2026年7月16日起停牌，预计将于2026年7月30日前复牌。董事会2026年7月15日",
        RESUME: "经向北京证券交易所申请，本公司股票自2026年7月30日起复牌。董事会2026年7月29日",
    }
    rows = [row(RESUME, 29, "股票复牌公告", 18), row(FIRST, 15, "股票停牌公告", 16)]
    calls = []

    def page(symbol, *, size, page, markets, first, last, timeout):
        assert symbol == CODE and markets == "BJA" and page == 1 and timeout > 0
        calls.append((first, last))
        available = [entry for entry in rows if first <= date.fromisoformat(entry["notice_date"][:10]) <= last]
        return {"page_index": page, "page_size": size, "total_hits": len(available), "list": available}

    def discover(_url, _referer, _deadline, *, form):
        assert form["plate"] == "bj" and "stock" not in form and form["searchkey"] == "股票停牌"
        notices = [{"secCode": CODE, "pageColumn": "BJS", "announcementId": "100",
                    "announcementTitle": "股票停牌公告", "announcementTime": int(at(15).timestamp() * 1000)}]
        return {"totalAnnouncement": 1, "hasMore": False, "announcements": notices}

    def pdf(raw, **_kwargs):
        article = raw.decode()
        title = next(row["title"].split(":")[1] for row in rows if row["art_code"] == article)
        return {"pages": [{"text": f"证券代码：{CODE} 隔离样本\n{title}\n{docs[article]}"}]}

    monkeypatch.setattr(company, "_request", discover)
    monkeypatch.setattr(company, "announcement_page", page)
    monkeypatch.setattr(company, "read_announcement_pdf", lambda article, **_kwargs: article.encode())
    monkeypatch.setattr(company, "extract_pdf", pdf)
    monkeypatch.setattr(intraday, "read_bse_suspensions", lambda day, *_a, **_kw: SuspensionListing("bj", day, "", (), ()))
    return rows, docs, calls


@pytest.mark.parametrize("symbol", [CODE, None])
def test_continuing_halt_uses_published_resume_only_at_the_next_open(company_source, symbol):
    for day in (16, 20, 29):
        window = read_market_suspensions("bj", at(day).date(), symbol=symbol)
        state, notice = suspension_notice_at(window, CODE, at(day, 10))
        assert state == "in_effect" and notice.starts_at == at(16) and notice.ends_at is None
        assert notice.source_url == company.document_url(FIRST)
    reopened = read_market_suspensions("bj", at(30).date(), symbol=symbol)
    state, notice = suspension_notice_at(reopened, CODE, at(30))
    assert state == "ended" and notice.ends_at == at(30)
    assert notice.source_url == company.document_url(RESUME)
    assert suspension_notice_at(reopened, "920106", at(30)) == ("not_listed", None)


def test_a_confirmed_one_day_halt_keeps_the_announced_next_trading_open(company_source):
    rows, docs, _ = company_source
    rows[:] = rows[1:]
    rows[0]["title"] = "样本:股票停牌一个交易日公告"
    docs[FIRST] = docs[FIRST].replace("，预计将于2026年7月30日前复牌", "，并于2026年7月17日复牌")
    listing = read_market_suspensions("bj", at(16).date(), symbol=CODE)
    state, notice = suspension_notice_at(listing, CODE, at(16, 15, 0))
    assert state == "in_effect" and notice.ends_at == at(17)
    docs[FIRST] = docs[FIRST].replace("，并于2026年7月17日复牌", "")
    listing = read_market_suspensions("bj", at(16).date(), symbol=CODE)
    assert listing.coverage_gap == "listing_unverified"
    assert suspension_notice_at(listing, CODE, at(16, 10)) == ("not_listed", None)


def test_resume_and_intraday_halt_on_the_same_day_keep_their_own_effect(monkeypatch, company_source):
    day = at(30).date()
    halt = SuspensionNotice("bj", CODE, at(30, 9, 32), at(30, 9, 42), day, "https://example.test/notice")
    monkeypatch.setattr(intraday, "read_bse_suspensions", lambda *_a, **_kw: SuspensionListing("bj", day, "", (halt,), ()))
    window = read_market_suspensions("bj", day, symbol=CODE)
    state, resume = suspension_notice_at(window, CODE, at(30, 9, 31))
    assert state == "ended" and resume.source_url == company.document_url(RESUME)
    assert suspension_notice_at(window, CODE, at(30, 9, 32)) == ("in_effect", halt)
    assert suspension_notice_at(window, CODE, at(30, 9, 42)) == ("ended", halt)


def test_regular_halt_can_be_verified_when_the_intraday_index_fails(monkeypatch, company_source):
    def unreachable(*_a, **_kw):
        raise SuspensionGap("source_unavailable")

    monkeypatch.setattr(intraday, "read_bse_suspensions", unreachable)
    listing = read_market_suspensions("bj", at(20).date(), symbol=CODE)
    assert listing.coverage_gap == "source_unavailable"
    assert suspension_notice_at(listing, CODE, at(20))[0] == "in_effect"
