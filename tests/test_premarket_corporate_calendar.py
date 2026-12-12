from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, time
from time import monotonic
from types import SimpleNamespace

import pandas as pd
import pytest

from report_contract_helpers import report_facts
from trade_compass_agent.config import AppConfig, DataConfig, LLMConfig, Watchlists, load_app_config
from trade_compass_agent.data import corporate_calendar as calendar, issuer_calendar, tushare_provider
from trade_compass_agent.data import premarket_indices
from trade_compass_agent.llm.providers import llm_request_deadline
from trade_compass_agent.ops.job_definition import StepContext, StepOutput
from trade_compass_agent.ops.run_content import extract_analysis_from_artifact
from trade_compass_agent.runtime.premarket_report import PremarketBrief
from trade_compass_agent.runtime.report_contract import EvidenceCatalog
from trade_compass_agent.runtime.report_publication import publish_report
from trade_compass_agent.runtime.tools import builtin_operations as operations
from trade_compass_agent.runtime.workflows.engine import run_workflow_asset_by_id


DAY = date(2026, 12, 2)
PERIOD = "2026-09-30"


def _row(symbol, **fields):
    return {"SECURITY_CODE": symbol[:6], "SECUCODE": symbol, **fields}


def _page(*rows, count=None):
    total = len(rows) if count is None else count
    return {"success": True, "code": 0, "result": {"count": total, "pages": (total + 99) // 100, "data": list(rows)}}


def _clock(hour=8, minute=50):
    return datetime(2026, 12, 2, hour, minute, tzinfo=calendar.SHANGHAI)


@pytest.mark.parametrize("clock,requested,expected", [
    ("2026-12-03T08:50:00+08:00", "2026-12-03", "20261202"),
    ("2026-12-03T04:55:00+08:00", "2026-12-03", "20261201"),
    ("2026-07-09T04:05:00+08:00", "2026-07-09", "20260708"),
    ("2026-11-28T02:30:00+08:00", "2026-11-28", "20261127"),
    ("2026-11-30T08:50:00+08:00", "2026-11-30", "20261127"),
    ("2026-07-04T08:50:00+08:00", "2026-07-04", "20260702"),
    ("2026-12-09T19:30:00+08:00", "2026-12-03", "20261202"),
])
def test_premarket_us_closes_query_exact_completed_session(monkeypatch, clock, requested, expected):
    monkeypatch.setenv("TEST_MARKET_TOKEN", "quote-token")

    def query(api, *, token, timeout, trade_date, fields):
        assert api == "index_global" and token == "quote-token" and 0 < timeout <= 2
        assert trade_date == expected and fields == "ts_code,trade_date,close,pct_chg"
        return pd.DataFrame([
            {"ts_code": "DJI", "trade_date": expected, "close": 50001, "pct_chg": 1.2},
            {"ts_code": "IXIC", "trade_date": expected, "close": 25001, "pct_chg": -0.2},
            {"ts_code": "SPX", "trade_date": expected, "close": 7001, "pct_chg": 0.1},
        ])

    monkeypatch.setattr(premarket_indices, "query_tushare", query)
    config = AppConfig(data_provider="auto", data=DataConfig(tushare_enabled=True, tushare_token_env="TEST_MARKET_TOKEN"))
    with llm_request_deadline(monotonic() + 2):
        closes = premarket_indices.read_us_index_closes(date.fromisoformat(requested), config, now=datetime.fromisoformat(clock))
    assert closes["state"] == "read" and not closes["missing_indices"]
    assert [row["symbol"] for row in closes["rows"]] == ["gb_dji", "gb_ixic", "gb_inx"]
    assert {row["date"] for row in closes["rows"]} == {date.fromisoformat(expected).isoformat()}
    assert {row["price_type"] for row in closes["rows"]} == {"regular_close"}
    assert "quote-token" not in json.dumps(closes)


def test_premarket_us_closes_respects_market_data_permission(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected paid-source request")

    config = DataConfig(tushare_enabled=True, tushare_token_env="TEST_MARKET_TOKEN")
    monkeypatch.setattr(premarket_indices, "query_tushare", unexpected)
    monkeypatch.delenv("TEST_MARKET_TOKEN", raising=False)
    assert premarket_indices.read_us_index_closes(DAY, AppConfig(data_provider="auto", data=config),
                                                now=_clock())["state"] == "missing_credential"
    assert premarket_indices.read_us_index_closes(DAY, AppConfig(data_provider="sina", data=config), now=_clock()) is None
    assert premarket_indices.read_us_index_closes(DAY, AppConfig(data_provider="auto"), now=_clock()) is None
    assert premarket_indices.read_us_index_closes(date(2026, 12, 3), AppConfig(data_provider="auto", data=config),
                                                 now=_clock()) is None


@pytest.mark.parametrize("source_state,expected", [
    ("no_rows", "unconfirmed"), ("nonfinite", "unconfirmed"), ("denied", "permission_denied"), ("offline", "unavailable"),
])
def test_premarket_us_closes_keeps_source_failures_visible(monkeypatch, source_state, expected):
    def query(*args, **kwargs):
        if source_state == "denied":
            raise tushare_provider.TushareAPIError(40203, "missing permission")
        if source_state == "offline":
            raise tushare_provider.ProviderError("source unavailable")
        return pd.DataFrame(
            [("DJI", "20261201", float("inf"), 1)] if source_state == "nonfinite" else [],
            columns=["ts_code", "trade_date", "close", "pct_chg"],
        )

    monkeypatch.setenv("TEST_MARKET_TOKEN", "quote-token")
    monkeypatch.setattr(premarket_indices, "query_tushare", query)
    config = AppConfig(data_provider="auto", data=DataConfig(tushare_enabled=True, tushare_token_env="TEST_MARKET_TOKEN"))
    closes = premarket_indices.read_us_index_closes(DAY, config, now=_clock())
    assert closes["state"] == expected
    assert closes["market_date"] == "2026-12-01" and len(closes["missing_indices"]) == 3
    assert closes["rows"] == []


def _sources(monkeypatch, *, incomplete=False, issuer_rows=None):
    calls = []

    def request(url, source, deadline, *, params=None, form=None):
        del deadline, source
        calls.append((url, params, form))
        day = DAY.isoformat()
        if url.endswith("/hisAnnouncement/query"):
            return issuer_rows(form)
        if url.endswith("/getSelectData"):
            return [{"value0": PERIOD}]
        if url.endswith("/getPrbookInfo"):
            if form["market"] == "shmb":
                return {"totalRows": 2, "totalPages": 1, "hasNextPage": False,
                        "prbookinfos": [
                            {"seccode": "600519", "f001d_0102": PERIOD, "f002d_0102": "2026-12-07", "f003d_0102": day},
                            {"seccode": "600520", "f001d_0102": PERIOD, "f002d_0102": day},
                        ]}
            return {"totalRows": 0, "totalPages": 0, "hasNextPage": False, "prbookinfos": None}
        if url.endswith("/memoQuery"):
            return {"clusterSRTbTrade0112": {"queryDate": day, "message": None, "srTbTrade0112s": [
                {"tradingTipsCode": "076015", "tbTrade0112s": None},
                {"tradingTipsCode": "076016", "tbTrade0112s": [{
                    "obSeccode0110": "002653", "f006v0110": "A股", "obIsvalid0110": "1", "f001v0110": "076016",
                    "f003d0110": int(_clock(0, 0).timestamp() * 1000),
                }]},
                {"tradingTipsCode": "076066", "tbTrade0112s": [{"obSeccode0110": "002003"}]},
            ]}}
        if params["reportName"] == "RPT_LIFT_STAGE":
            if params["pageNumber"] == 1:
                return _page(*(_row(f"{300000 + i}.SZ", FREE_DATE=day) for i in range(100)), count=101)
            if incomplete:
                raise calendar.CalendarGap("unavailable")
            return _page(_row("603062.SH", FREE_DATE=day), count=101)
        if "EQUITY_RECORD_DATE" in params["filter"]:
            if incomplete:
                return {"code": 9201, "success": False, "result": None}
            return _page(_row("600520.SH", EQUITY_RECORD_DATE=day, ASSIGN_PROGRESS="预案"))
        return _page(_row("002653.SZ", EX_DIVIDEND_DATE=day, ASSIGN_PROGRESS="实施分配"))

    monkeypatch.setattr(calendar, "_request", request)
    if issuer_rows is None:
        # Exercise legacy snapshots as they were written, before this receipt existed.
        monkeypatch.setattr(issuer_calendar, "confirm_events", lambda rows, day: None)
    return calls


def _tushare_source(monkeypatch, results):
    calls = []

    def post(url, *, json, timeout, allow_redirects):
        assert url == "https://api.tushare.pro" and not allow_redirects and 0 < timeout <= 5
        assert json["token"] == "calendar-token"
        calls.append((json["api_name"], json["params"], json["fields"]))
        key = next(iter(json["params"]))
        reply = results[key]
        if isinstance(reply, dict):
            return SimpleNamespace(status_code=200, json=lambda: reply)
        fields = json["fields"].split(",")
        return SimpleNamespace(status_code=200, json=lambda: {
            "code": 0, "data": {"fields": fields, "items": [[row.get(field) for field in fields] for row in reply]},
        })

    monkeypatch.setenv("TEST_CALENDAR_TOKEN", "calendar-token")
    monkeypatch.setattr(tushare_provider, "rate_limit_domain", lambda _: None)
    monkeypatch.setattr(tushare_provider.requests, "post", post)
    return calls


def test_tushare_calendar_is_separately_authorized_and_only_reads_today(tmp_path, monkeypatch):
    _sources(monkeypatch)
    calls = _tushare_source(monkeypatch, {})
    path = tmp_path / "config.yaml"
    for configured in ('"false"', 'false', 'true'):
        path.write_text(f"data:\n  tushare_enabled: true\n  tushare_calendar_enabled: {configured}\n")
        config = load_app_config(path)
        assert config.data.tushare_calendar_enabled is (configured == "true")
        if configured != "true":
            snapshot = calendar.read_corporate_calendar(DAY, ["600519"], clock=_clock, data=config.data)
            assert all("Tushare" not in row["scope"] for row in snapshot["coverage"])
    assert calendar.read_corporate_calendar(DAY, ["600519"], clock=_clock, data=config.data, sample=True)["state"] == "sample"
    assert calendar.read_corporate_calendar(date(2026, 12, 1), ["600519"], clock=_clock, data=config.data)["state"] == "historical"
    assert calendar.read_corporate_calendar(date(2026, 12, 6), ["600519"], clock=_clock, data=config.data)["state"] == "market_closed"
    assert not calls


def test_tushare_supplies_market_date_candidates_with_existing_issuer_verification(monkeypatch):
    dividend = _issuer_row("1225687058", "002653", "前三季度权益分派实施公告")
    unlock = _issuer_row("1225692234", "688720", "首次公开发行部分限售股上市流通的公告", pageColumn="SHKCB")

    def listing(params):
        row = dividend if params["searchkey"] == "权益分派实施" else unlock
        return {"totalAnnouncement": 1, "hasMore": False, "announcements": [row]}

    _sources(monkeypatch, issuer_rows=listing)
    documents = {"002653.SZ": "证券代码：002653\n权益分派实施公告\n股权登记日：2026-12-02\n除权除息日：2026-12-02\n每10股派发现金红利5.262260元（含税）",
                 "688720.SH": "证券代码：688720\n限售股上市流通公告\n本次股票上市流通日期为2026-12-02\n本次股票上市流通总数为44,448,617股"}
    monkeypatch.setattr(issuer_calendar, "_read_document", lambda notice, _: {
        "status": "extracted", "sha256": "b" * 64, "pages": [{"page": 1, "text": documents[notice.security]}],
    })
    today = DAY.strftime("%Y%m%d")
    calls = _tushare_source(monkeypatch, {
        "pre_date": [{"ts_code": "920106.BJ", "pre_date": today, "end_date": "20260930", "actual_date": None},
                     {"ts_code": "600519.SH", "pre_date": today, "end_date": "20260930", "actual_date": None}],
        "actual_date": [{"ts_code": "920106.BJ", "actual_date": today, "end_date": "20260930"}],
        "record_date": [{"ts_code": "002653.SZ", "record_date": today, "div_proc": "实施", "cash_div_tax": 9001},
                        {"ts_code": "920106.BJ", "record_date": today, "div_proc": "预案"}],
        "ex_date": [{"ts_code": "002653.SZ", "ex_date": today, "div_proc": "实施"}],
        "start_date": [{"ts_code": "688720.SH", "float_date": today, "float_share": 9001}] * 2,
    })
    config = DataConfig(tushare_calendar_enabled=True, tushare_token_env="TEST_CALENDAR_TOKEN")
    snapshot = calendar.read_corporate_calendar(DAY, ["920106", "002653", "688720", "600519"], clock=_clock, data=config)
    rows = {(row["security"], row["kind"]): row for row in snapshot["events"]}
    assert set(rows) == {("920106.BJ", "report_disclosed"), ("600519.SH", "report_due"), ("688720.SH", "unlock"),
                         ("002653.SZ", "dividend_record"), ("002653.SZ", "dividend_ex")}
    assert rows["920106.BJ", "report_disclosed"]["period"] == "2026-09-30"
    assert rows["600519.SH", "report_due"]["source"] == "巨潮预约披露"
    assert rows["002653.SZ", "dividend_ex"]["source"] == "巨潮深市日历"
    assert rows["688720.SH", "unlock"]["issuer_confirmation"]["amount"]["value"] == "44448617"
    assert rows["002653.SZ", "dividend_record"]["issuer_confirmation"]["amount"]["value"] == "5.262260"
    assert len(calls) == 5 and all(set(params.values()) == {today} for _, params, _ in calls)
    assert not any(code in repr(calls) for code in ("920106", "002653", "688720", "600519"))
    assert "9001" not in json.dumps(snapshot) and "calendar-token" not in json.dumps(snapshot)
    rendered = calendar.render_corporate_calendar(snapshot)
    assert "920106.BJ · 财报已披露（报告期 2026-09-30）（来源所列）" in rendered
    assert "上市流通 44,448,617 股" in rendered and "1225692234.PDF#page=1" in rendered
    assert "北交所免费预约列表" in rendered
    catalog = EvidenceCatalog.build([("premarket_corporate_calendar", json.dumps(snapshot))], run_scope="tushare")
    fact, = (fact for fact in catalog.facts.values() if fact.entity == "920106.BJ")
    assert fact.source == "Tushare Pro" and fact.metric == "calendar_report_disclosed_date"
    assert json.loads(fact.scope)["fiscal_period"] == "2026-09-30"
    fact, = (fact for fact in catalog.facts.values() if fact.metric == "calendar_unlock_date")
    assert fact.source == "发行人公告" and json.loads(fact.scope)["listing_url"].startswith("https://tushare.pro/")


def test_tushare_calendar_keeps_missing_credential_permission_wrong_day_and_cap_distinct(monkeypatch):
    _sources(monkeypatch)
    today = DAY.strftime("%Y%m%d")
    calls = _tushare_source(monkeypatch, {
        "pre_date": [],
        "actual_date": {"code": 40203, "msg": "permission denied for calendar-token"},
        "record_date": [{"ts_code": "002653.SZ", "record_date": today, "div_proc": "实施"}] * 2000,
        "ex_date": [{"ts_code": "688720.SH", "ex_date": "20261203", "div_proc": "实施"}],
        "start_date": {"code": 503, "msg": "temporarily unavailable"},
    })
    config = DataConfig(tushare_calendar_enabled=True, tushare_token_env="TEST_CALENDAR_TOKEN")
    snapshot = calendar.read_corporate_calendar(DAY, ["002653", "688720"], clock=_clock, data=config)
    statuses = {row["category"]: row["state"] for row in snapshot["coverage"] if row["scope"].startswith("Tushare")}
    assert statuses == {"预约披露财报": "unconfirmed", "财报已披露": "permission_denied", "分红股权登记": "partial",
                        "除权除息": "partial", "限售股上市流通": "unavailable"}
    assert {(row["security"], row["kind"]) for row in snapshot["events"]} == {
        ("002653.SZ", "dividend_ex"), ("002653.SZ", "dividend_record"),
    }
    text = calendar.render_corporate_calendar(snapshot)
    assert all(label in text for label in ("接口权限未开通", "空返回，覆盖待核对", "分页或返回记录不完整", "来源暂不可读"))
    assert "calendar-token" not in json.dumps(snapshot)
    monkeypatch.delenv("TEST_CALENDAR_TOKEN")
    missing_token = calendar.read_corporate_calendar(DAY, ["002653"], clock=_clock, data=config)
    assert len(calls) == 5
    assert {row["state"] for row in missing_token["coverage"] if row["scope"].startswith("Tushare")} == {"missing_credential"}
    catalog = EvidenceCatalog.build([("premarket_corporate_calendar", json.dumps(snapshot))], run_scope="tushare-gaps")
    checks = PremarketBrief.from_catalog(catalog).checks
    disclosure_gaps = [check["text"] for check in checks if check["text"].startswith(("预约披露财报", "财报已披露"))]
    assert disclosure_gaps == [
        "预约披露财报（Tushare Pro 按日查询）覆盖不完整，无法确认对应范围的披露安排。",
        "财报已披露（Tushare Pro 按日查询）覆盖不完整，无法确认对应范围有哪些财报已经披露。",
    ]


def test_calendar_preserves_dates_phases_and_selection_without_sending_holdings(monkeypatch):
    calls = _sources(monkeypatch)
    value = calendar.read_corporate_calendar(DAY, ["600519", "sh600519", "603062", "002653", "002003", "510300", "000001.SH"], clock=_clock)
    assert calendar.render_corporate_calendar(value).count("002653.SZ · 除权除息") == 1
    assert not value["late"]
    assert {row["security"]: (row["kind"], row["source"]) for row in value["events"]} == {
        "600519.SH": ("report_due", "巨潮预约披露"),
        "603062.SH": ("unlock", "东方财富"),
        "002653.SZ": ("dividend_ex", "巨潮深市日历"),
    }
    assert value["excluded"] == ["000001.SH", "510300"]
    assert value["events"][1]["period"] == PERIOD
    assert {row["state"] for row in value["coverage"]} == {"read"}
    value["coverage"].append({**next(row for row in value["coverage"] if row["scope"] == "深市主板"),
                              "period": "2026-06-30", "state": "unavailable"})
    report = calendar.render_corporate_calendar(value)
    assert f"财报预约（深市主板 · 报告期 {PERIOD}）" in report
    assert "数据缺口 · 财报预约（深市主板 · 报告期 2026-06-30）" in report
    outgoing = repr(calls)
    assert not any(code in outgoing for code in ["600519", "603062", "002653", "002003"])


def test_source_gap_keeps_other_events_and_before_open_distinct_from_backfill(monkeypatch):
    calls = _sources(monkeypatch, incomplete=True)
    value = calendar.read_corporate_calendar(DAY, ["603062", "002653", "920160"], clock=lambda: _clock(15, 30))
    text = calendar.render_corporate_calendar(value)
    assert "（补验）" in text
    assert "002653.SZ · 除权除息" in text
    assert "603062.SH · 限售股上市流通" not in text
    assert "数据缺口 · 限售股上市流通" in text
    assert "数据缺口 · 分红股权登记" in text
    assert "财报预约（北交所）" in text
    before = len(calls)
    assert calendar.read_corporate_calendar(date(2026, 12, 6), ["002653"], clock=_clock)["state"] == "market_closed"
    assert calendar.read_corporate_calendar(date(2026, 12, 1), ["002653"], clock=_clock)["state"] == "historical"
    assert calendar.read_corporate_calendar(DAY, ["002653"], clock=_clock, sample=True)["state"] == "sample"
    assert len(calls) == before


def test_calendar_catalog_binds_each_security_date_and_basis_to_its_source(monkeypatch):
    _sources(monkeypatch)
    value = calendar.read_corporate_calendar(DAY, ["000858", "600519", "600520", "603062", "002653"], clock=_clock)
    legitimate = next(row for row in value["events"] if row["kind"] == "dividend_ex")
    value["events"].extend([{"kind": "dividend_ex", "security": "000858.SZ", "day": "2026-12-01",
                             "source": legitimate["source"], "source_url": legitimate["source_url"]},
                            {**legitimate, "security": "600519.SH"},
                            {**legitimate, "security": "000858.SZ", "source": "发行人公告"}])
    table = EvidenceCatalog.build([("premarket_corporate_calendar", json.dumps(value))], run_scope="premarket")
    dates = {fact.entity: fact for fact in table.facts.values() if fact.metric.endswith("_date")}
    assert len(dates) == 4 and "000858.SZ" not in dates
    first, second = dates["600519.SH"], dates["600520.SH"]
    assert first.id != second.id and first.value == second.value == DAY.isoformat()
    assert first.reference != second.reference and first.source == "巨潮预约披露"
    assert json.loads(first.scope)["fiscal_period"] == PERIOD
    assert json.loads(dates["603062.SH"].scope)["issuer_confirmation_required"] is True
    assert "待发行人公告核对" in dates["603062.SH"].label
    assert json.loads(dates["002653.SZ"].scope)["issuer_confirmation_required"] is False
    assert {fact.value for fact in table.facts.values() if fact.metric == "calendar_coverage"} == {"已读取列表"}
    for state in ["historical", "sample"]:
        rejected = EvidenceCatalog.build([("premarket_corporate_calendar", json.dumps({**value, "state": state}))], run_scope="old")
        assert rejected.facts == {}


def _issuer_row(article, symbol, title, *, published=date(2026, 11, 25), **change):
    return {"secCode": symbol, "pageColumn": "SHZB" if symbol.startswith("6") else "SZZB",
            "announcementTitle": title, "announcementId": article, "adjunctType": "PDF",
            "adjunctUrl": f"finalpage/{published.isoformat()}/{article}.PDF",
            "announcementTime": int(datetime.combine(published, time(), calendar.SHANGHAI).timestamp() * 1000), **change}


@pytest.mark.parametrize("case", ["yes", "date", "security", "unreadable", "correction", "partial", "wrong_type", "unsafe_url"])
def test_issuer_dates_from_calendar_writer_through_report_and_fact_catalog(monkeypatch, case):
    dividend = _issuer_row("1225687058", "002653", "2026 年前三季度权益分派实施公告")
    notice = _issuer_row("1225692234", "603062", "首次公开发行限售股上市流通公告")
    adviser = _issuer_row("1225692178", "603062", "券商关于部分限售股上市流通的核查意见")
    corrected = _issuer_row("1225749531", "603062", "首次公开发行限售股上市流通公告的更正公告")
    if case == "wrong_type":
        notice["announcementTitle"] = "限制性股票授予登记完成暨上市流通公告"
    if case == "unsafe_url":
        notice["adjunctUrl"] = "https://different.example/candidate.pdf"

    def listing(params):
        if params["searchkey"] == "权益分派实施":
            return {"totalAnnouncement": 1, "hasMore": False, "announcements": [dividend]}
        rows = [notice, adviser, corrected] if case == "correction" else [adviser, notice]
        return {"totalAnnouncement": len(rows) + (31 if case == "partial" else 0),
                "hasMore": case == "partial", "announcements": rows}

    calls = _sources(monkeypatch, issuer_rows=listing)
    reads = []

    def pdf(source, _):
        reads.append(source.id)
        if source.id == dividend["announcementId"]:
            return {"status": "extracted", "sha256": "a" * 64, "pages": [
                {"page": 1, "text": "证券代码：002653\n前三季度权益分派实施公告"},
                {"page": 2, "text": "本次权益分派 A 股股权登记日为 2026 年 12 月 01 日，除权日（除\n息日）为：2026 年 12 月 02 日。\n每 10 股派发现金红利 5.262260 元（含税）"},
            ]}
        if case == "unreadable":
            return None
        code = "600010" if case == "security" else "603062"
        day = 3 if case == "date" else 2
        return {"status": "extracted", "sha256": "b" * 64, "pages": [{"page": 1,
                "text": f"证券代码: {code}\n关于限售股上市流通的公告\n本次股票上市流通日期是：2026/12/{day}\n本次股票上市流通总数为44,448,617 股"}]}

    monkeypatch.setattr(issuer_calendar, "_read_document", pdf)
    snapshot = calendar.read_corporate_calendar(DAY, ["603062", "002653"], clock=_clock)
    text = calendar.render_corporate_calendar(snapshot)
    assert "每 10 股派 5.262260 元（含税）" in text and "1225687058.PDF#page=2" in text
    assert adviser["announcementId"] not in reads
    assert all(symbol not in repr(calls) for symbol in ["603062", "002653"])
    unlock = next(row for row in snapshot["events"] if row["kind"] == "unlock")
    receipt = unlock["issuer_confirmation"]
    table = EvidenceCatalog.build([("premarket_corporate_calendar", json.dumps(snapshot))], run_scope="issuer")
    fact, = (fact for fact in table.facts.values() if fact.metric == "calendar_unlock_date")
    brief = PremarketBrief.from_catalog(table)
    scoped, = brief.review_receipts()
    audited = json.loads(scoped["result"])
    assert not any(key in scoped["result"] for key in ('"quote"', '"header"'))
    assert any("date_evidence" in row.get("issuer_confirmation", {}) for row in snapshot["events"])
    if case == "yes":
        assert receipt["state"] == "confirmed" and receipt["security"] == "603062.SH"
        assert "上市流通 44,448,617 股" in text and "1225692234.PDF#page=1" in text
        assert fact.source == "发行人公告" and fact.pointer.endswith("/issuer_confirmation/day")
        normalized = next(row["issuer_confirmation"] for row in audited["events"] if row["kind"] == "unlock")
        assert normalized["day"] == DAY.isoformat() and normalized["amount"]["value"] == "44448617"
        assert not list(calendar.issuer_coverage_gaps(snapshot))
        tampered = {**unlock, "issuer_confirmation": {**receipt, "security": "600010.SH"}}
        assert issuer_calendar.valid_confirmation(tampered) is None
    else:
        assert receipt["state"] == {"date": "conflict", "security": "unmatched_date", "unreadable": "unreadable",
                                    "correction": "conflict", "partial": "incomplete_listing",
                                    "wrong_type": "not_located", "unsafe_url": "not_located"}[case]
        assert "上市流通 44,448,617 股" not in text and "1225692234.PDF#page=1" not in text
        assert fact.source == "东方财富" and json.loads(fact.scope)["issuer_confirmation_required"] is True
        assert issuer_calendar.GAPS[receipt["state"]] in text
        assert len(list(calendar.issuer_coverage_gaps(snapshot))) == 1


@pytest.mark.parametrize("case", ["recovered", "wrong_window", "missing_observed", "changed_total", "correction", "source_unavailable"])
def test_official_calendar_rechecks_incomplete_market_pages_without_sending_securities(monkeypatch, case):
    title = "前三季度权益分派实施公告"
    dividend = _issuer_row("1225687058", "002653", title)
    other = _issuer_row("1225687059", "002003", title)
    older = _issuer_row("1225678353", "002651", title, published=date(2026, 11, 19))
    extra = _issuer_row("1225678355", "003003", title, published=date(2026, 11, 19))
    correction = _issuer_row("1225678354", "002653", title + "更正公告", published=date(2026, 11, 19))
    monkeypatch.setattr(issuer_calendar, "_PAGE_SIZE", 2)

    def listing(form):
        start, end = form["seDate"].split("~")
        if start == "2026-11-11" and end == DAY.isoformat():
            total = 4 if case == "correction" else 3
            first_page = form["pageNum"] == 1
            rows = [dividend, other] if first_page else [other]
            if not first_page and total == 4:
                rows.append(older)
            return {"totalAnnouncement": total, "hasMore": first_page, "announcements": rows}
        assert form["pageNum"] == 1, form
        if end == DAY.isoformat():
            replacement = _issuer_row("1225687088", "002789", title) if case == "missing_observed" else dividend
            rows = [replacement, other]
        elif case == "source_unavailable":
            raise calendar.CalendarGap("unavailable")
        else:
            rows = [other if case == "wrong_window" else older]
            if case == "correction":
                rows.append(correction)
            if case == "changed_total":
                rows.append(extra)
        return {"totalAnnouncement": len(rows), "hasMore": False, "announcements": rows}

    calls = _sources(monkeypatch, issuer_rows=listing)
    monkeypatch.setattr(issuer_calendar, "_read_document", lambda *_: {
        "status": "extracted", "sha256": "a" * 64, "pages": [{"page": 1, "text":
            f"证券代码：002653\n{title}\n除权除息日：2026-12-02\n每10股派发现金红利5.262260元（含税）"}],
    })
    snapshot = calendar.read_corporate_calendar(DAY, ["002653"], clock=_clock)
    row, = (row for row in snapshot["events"] if row["kind"] == "dividend_ex")
    rendered = calendar.render_corporate_calendar(snapshot)
    requests = [form for url, _, form in calls if url.endswith("/hisAnnouncement/query")]
    assert [request["seDate"] for request in requests] == [
        "2026-11-11~2026-12-02", "2026-11-11~2026-12-02", "2026-11-22~2026-12-02", "2026-11-11~2026-11-21",
    ]
    assert "002653" not in repr(requests)
    expected = {"recovered": "confirmed", "correction": "conflict"}.get(case, "incomplete_listing")
    assert row["issuer_confirmation"]["state"] == expected
    assert ("1225687058.PDF#page=1" in rendered) == (case == "recovered")
    assert ("每 10 股派 5.262260 元" in rendered) == (case == "recovered")
    assert bool(list(calendar.issuer_coverage_gaps(snapshot))) == (case != "recovered")


def test_record_date_cannot_confirm_ex_date():
    notice = issuer_calendar.Notice("1225687058", "002653.SZ", "2026-11-25", "", False)
    document = {"status": "extracted", "sha256": "c" * 64, "pages": [{"page": 1,
                "text": "证券代码：002653\n三季度权益分派实施公告\n股权登记日：2026-12-02\n除权除息日：2026-12-03"}]}
    assert issuer_calendar._details(document, notice, "dividend_record", "2026-12-02")["state"] == "confirmed"
    assert issuer_calendar._details(document, notice, "dividend_ex", "2026-12-02")["state"] == "conflict"


def test_dividend_table_binds_the_a_share_class_and_each_action_to_its_own_column():
    source = issuer_calendar.Notice("1225686991", "601091.SH", "2026-11-25",
                                   "https://static.cninfo.com.cn/finalpage/2026-11-25/1225686991.PDF", False)
    document = {"status": "extracted", "sha256": "a" * 64, "pages": [{
        "page": 1, "text": "证券代码：601091\n年中期权益分派实施公告\nA股每股现金红利0.04元（含税）",
        "tables": [{"index": 1, "rows": [
            ["股份类别", "股权登记日", "现金红利发放日", "除权（息）日"],
            ["Ｂ股", "2026/12/2", "2026/12/2", "2026/12/3"],
            ["Ａ股", "2026/12/1", "2026/12/3", "2026/12/2"],
        ]}],
    }]}
    receipt = issuer_calendar._details(document, source, "dividend_ex", "2026-12-02")
    assert receipt["state"] == "confirmed"
    cell = receipt["date_evidence"]
    assert (cell["row"], cell["column"], cell["label"]) == (2, 3, "除权（息）日")
    assert issuer_calendar.amount_text(receipt) == " · 每股派 0.04 元（含税）"
    row = {"security": source.security, "kind": "dividend_ex", "day": "2026-12-02", "issuer_confirmation": receipt}
    assert issuer_calendar.valid_confirmation(row) == receipt
    assert issuer_calendar._details(document, source, "dividend_record", "2026-12-02")["state"] == "conflict"
    cell["label"] = "现金红利发放日"
    assert issuer_calendar.valid_confirmation(row) is None


def test_only_global_market_snapshot_contributes_quote_facts():
    raw = json.dumps({"data": {"analysis": "道琼斯已经收在131点。", "us_index_snapshot": {"quotes": [
        {"symbol": "gb_dji", "market_date": "2026-12-01", "price": 131,
         "as_of": "2026-12-02T05:00:00+08:00", "price_unit": "index_points", "price_type": "latest_quote"}
    ]}}})
    table = EvidenceCatalog.build([("builtin.check_global_markets", raw)], run_scope="premarket")
    quote, = [fact for fact in table.facts.values() if fact.metric == "price"]
    assert quote.pointer == "/data/us_index_snapshot/quotes/0/price" and quote.unit == "点"
    assert json.loads(quote.scope)["price_type"] == "latest_quote"
    assert not [fact for fact in table.facts.values() if fact.metric == "close"]


@pytest.mark.parametrize("late", [False, True])
def test_premarket_places_audited_focus_and_risk_with_the_selected_observations(monkeypatch, late):
    _sources(monkeypatch, incomplete=True)
    snapshot = calendar.read_corporate_calendar(DAY, ["002653", "603062"],
                                                clock=lambda: _clock(15, 30) if late else _clock())
    receipts = [
        ("premarket_corporate_calendar", json.dumps(snapshot)),
        ("builtin.scan_portfolio_exits", json.dumps({"data": {"positions": [], "position_count": 0}})),
        ("builtin.check_global_markets", json.dumps({"data": {"us_index_snapshot": {"quotes": [{
            "symbol": "gb_dji", "name": "道琼斯", "market_date": "2026-12-01", "price": 131, "change_pct": 1.5,
            "as_of": "2026-12-02T05:00:00+08:00", "price_unit": "index_points", "price_type": "latest_quote",
        }]}}})),
    ]
    focus = "若复权后价差消失，减少对名义价差的关注。"
    risk = "若复权后价格走弱且成交承接也减弱，应继续核对是否有独立于除息的卖压。"
    unsupported = "道琼斯正式收盘上涨。"
    unselected = "若开盘后的成交承接不足，仅在国内量价复核后再扩大跟踪。"
    seen = []

    def model(system, raw):
        payload = json.loads(raw)
        if "schema" in payload:
            if late:
                assert payload["calendar_checked_at"] == _clock(15, 30).isoformat()
                assert "A股当天实际开盘和承接需要本地记录" in system
                assert "回查当日开盘后" in system
                assert "A股高开后回吐涨幅且承接偏弱" not in system
            else:
                assert "calendar_checked_at" not in payload
                assert "A股高开后回吐涨幅且承接偏弱" in system
            facts = report_facts(payload)
            event_ref = next(row["id"] for row in facts if row["metric"] == "calendar_dividend_ex_date")
            quote_ref = next(row["id"] for row in facts if row["metric"] == "change_pct")
            note_schema = payload["schema"]["$defs"]["PremarketConditionalNote"]
            assert {"condition", "judgment"} <= set(note_schema["required"])
            return json.dumps({"priority_refs": [event_ref], "risk_refs": [event_ref], "notes": [
                {"role": "priority", "condition": "复权后价差消失", "judgment": "减少对名义价差的关注", "refs": [event_ref]},
                {"role": "risk", "condition": "复权后价格走弱且成交承接也减弱",
                 "judgment": "应继续核对是否有独立于除息的卖压", "refs": [event_ref]},
                {"role": "risk", "text": unsupported, "refs": [quote_ref]},
                {"role": "priority", "text": unselected, "refs": [quote_ref]},
            ]})
        if "extraction_items" in payload:
            return json.dumps({"rows": [{"id": item["id"], "numbers": []} for item in payload["extraction_items"]]})
        if "audit_items" in payload:
            seen.extend(item["text"] for item in payload["audit_items"])
            quote_ref = next(row["id"] for row in report_facts(payload) if row["metric"] == "change_pct")
            return json.dumps({"reviews": [{"id": item["id"], "claims": [
                {"kind": "observation", "statement": unsupported, "refs": [quote_ref],
                     "verdict": "unsubstantiated", "reason": "隔夜快照无法核对正式收盘。", "numbers": []},
            ] if item["text"] == unsupported else []} for item in payload["audit_items"]]})
        focus_heading = "补验关注事项" if late else "今日关注事项"
        assert focus in payload["report"].split(f"## {focus_heading}", 1)[1].split("## 风险提示", 1)[0]
        assert risk in payload["report"].split("## 风险提示", 1)[1].split("## 市场", 1)[0]
        assert unsupported not in payload["report"] and unselected not in payload["report"]
        return '{"missing":[]}'

    output = publish_report(task="盘前简报", draft="", tool_results=receipts, run_scope="premarket-context",
                            call=model, premarket=True)
    assert set(seen) == {focus, risk, unsupported}
    assert output.verification["data"] == "insufficient"
    assert {item["item_id"] for item in output.verification["rejected_items"]} == {
        "premarket-note-3", "premarket-note-4",
    }
    assert {item["code"] for item in output.verification["findings"]} == {"premarket_calendar_incomplete"}
    assert output.text.count(focus) == output.text.count(risk) == 1
    assert unsupported not in output.text and unselected not in output.text


@pytest.mark.parametrize("coverage_gap,position_count,holding,valid_holding_advice", [
    (False, 0, [], False), (True, 0, [], False),
    (False, 0, [{"symbol": "002653", "account": "short_stock", "quantity": 100}], False),
    (False, 1, [{"symbol": "002653", "account": "short_stock", "quantity": 100,
                 "last_price": 28, "price_source": "market", "price_is_fresh": True}], True),
    (False, 1, [{"symbol": "002653", "account": "short_stock", "quantity": 100,
                 "last_price": 28, "price_source": "market", "price_is_fresh": True}], False),
])
def test_premarket_publication_separates_owned_checks_from_audited_advice(
    monkeypatch, coverage_gap, position_count, holding, valid_holding_advice,
):
    _sources(monkeypatch, incomplete=coverage_gap)
    snapshot = calendar.read_corporate_calendar(DAY, ["002653", "603062"], clock=_clock)
    issuers = next(row for row in snapshot["events"] if row["kind"] == "dividend_ex")
    issuers["issuer_confirmation"] = {
        "state": "confirmed", "security": "002653.SZ", "day": DAY.isoformat(), "kind": "dividend_ex",
        "notice_id": "1225687058", "published_on": "2026-11-25", "sha256": "a" * 64,
        "url": "https://static.cninfo.com.cn/finalpage/2026-11-25/1225687058.PDF",
        "header": "证券代码：002653\n权益分派实施公告", "date_evidence": {"page": 3, "quote": "除权除息日为：2026年12月2日"},
    }
    holdings = {"positions": holding, "position_count": position_count}
    market = json.dumps({"data": {"us_index_snapshot": {"quotes": [
        {"symbol": "gb_dji", "name": "道琼斯", "market_date": "2026-12-01", "price": 131, "change_pct": 1.5,
         "as_of": "2026-12-02T05:00:00+08:00", "price_unit": "index_points", "price_type": "latest_quote"}
    ]}}})
    receipts = [("premarket_corporate_calendar", json.dumps(snapshot)),
                ("builtin.scan_portfolio_exits", json.dumps({"data": holdings})),
                ("builtin.check_global_markets", market)]
    caveat = "评估除权标的的走势前先核对复权口径，避免把名义价差当作资金流出。"
    false = "603062.SH 的解禁已获发行人确认。"
    advice = "等待有效报价后复查持仓的减仓条件。"
    market_note = "留意隔夜情绪对本地开盘承接的影响。"
    invalid_position_advice = "依据日历直接减仓。"
    unbound_note = "结论确定且无需再观察。"
    gap_impact = "无法据此判断解禁标的、规模或潜在供给压力"
    hidden_draft = "跨证券的旧稿不会进入研判候选输入"
    covered = []

    def model(system, raw):
        payload = json.loads(raw)
        if "schema" in payload:
            assert "draft" not in payload and hidden_draft not in raw
            cninfo_ref = next(row["id"] for row in report_facts(payload) if row["metric"] == "calendar_dividend_ex_date")
            notes = [
                {"role": "risk", "text": caveat, "refs": [cninfo_ref]},
                {"role": "risk", "text": false, "refs": [cninfo_ref]},
                {"role": "positions", "text": invalid_position_advice, "refs": [cninfo_ref]},
                {"role": "risk", "text": f"根据（{cninfo_ref}）重新看量价。", "refs": [cninfo_ref]},
                {"role": "risk", "text": unbound_note, "refs": []},
            ]
            if coverage_gap:
                gap_text = next(check["text"] for check in payload["checks"] if gap_impact in check["text"])
                notes.append({"role": "risk", "text": gap_text, "refs": [cninfo_ref]})
            plans = []
            if valid_holding_advice:
                assert "positions" in payload["required_roles"]
                holding_ref = next(row["id"] for row in report_facts(payload) if row["metric"] == "quantity")
                notes.append({"role": "positions", "text": advice, "refs": [holding_ref]})
                index_ref = next(row["id"] for row in report_facts(payload) if row["metric"] == "change_pct")
                notes.append({"role": "risk", "text": market_note, "refs": [index_ref]})
                plans.append({"holding_ref": holding_ref, "action": "observe"})
            return json.dumps({"priority_refs": [cninfo_ref], "risk_refs": [cninfo_ref],
                               "notes": notes, "position_plans": plans})
        if "extraction_items" in payload:
            return json.dumps({"rows": [{"id": item["id"], "numbers": []} for item in payload["extraction_items"]]})
        if "audit_items" in payload:
            assert '"quote"' not in next(row["result"] for row in payload["receipts"] if row["tool"] == "premarket_corporate_calendar")
            assert next(row["result"] for row in payload["receipts"] if row["tool"] == "builtin.check_global_markets") == market
            assert "002653.SZ" in payload["fact_entity_scope"]
            assert ("gb_dji" in payload["fact_entity_scope"]) is valid_holding_advice
            assert ("gb_dji" in payload["other_entities_in_receipts"]) is not valid_holding_advice
            assert any(row["metric"] == "change_pct" for row in report_facts(payload)) is valid_holding_advice
            ref = next(row["id"] for row in report_facts(payload) if row["metric"] == "calendar_dividend_ex_date")
            receipt = next(row["id"] for row in payload["receipts"] if row["tool"] == "premarket_corporate_calendar")
            return json.dumps({"reviews": [
                {"id": item["id"], "claims": [
                    {"kind": "observation", "statement": false,
                     "refs": [ref], "verdict": "supported", "reason": "", "numbers": []},
                    {"kind": "analysis", "statement": "期间可能有流动性冲击。",
                     "refs": [receipt], "verdict": "supported", "reason": "", "numbers": []},
                ] if item["text"] == false else []}
                for item in payload["audit_items"]
            ]})
        assert '"quote"' not in next(row["result"] for row in payload["receipts"] if row["tool"] == "premarket_corporate_calendar")
        covered.append(payload["report"])
        return '{"missing":[]}'

    output = publish_report(task="盘前简报", draft=hidden_draft, tool_results=receipts, run_scope="pm",
                            call=model, premarket=True)
    assert len(covered) == 1
    assert all(label in covered[0] for label in ["今日关注事项", "风险提示", "持仓与自选日历"])
    assert "道琼斯" in output.text and "涨跌幅 1.5%" in output.text
    assert (market_note in output.text) is valid_holding_advice
    assert false not in output.text and caveat in output.text
    rejected_ids = {
        "premarket-note-2", "premarket-note-3", "premarket-note-4", "premarket-note-5",
    }
    if coverage_gap:
        rejected_ids.add("premarket-note-6")
    assert {row["item_id"] for row in output.verification["rejected_items"]} == rejected_ids
    assert "补充研判正文含内部引用编号" in {row["message"] for row in output.verification["rejected_items"]}
    assert "重新看量价" not in output.text
    assert invalid_position_advice not in output.text
    assert unbound_note not in output.text
    assert all(row["code"] != "invalid_structure" for row in output.verification["findings"])
    priorities = [check for check in output.artifact["premarket_checks"] if check.get("selection") == "priority"]
    assert len(priorities) == 1
    assert priorities[0]["text"].startswith("002653.SZ")
    risks = [check for check in output.artifact["premarket_checks"] if check.get("selection") == "risk"]
    assert risks[0]["facts"] == priorities[0]["facts"]
    assert output.artifact["draft"] == hidden_draft
    assert ("当前模拟持仓无需调整" in output.text) == (not holding)
    if coverage_gap:
        assert output.verification["status"] == "incomplete"
        assert output.verification["data"] == "insufficient"
        assert output.text.count(gap_impact) == 1
        assert covered[0].count(gap_impact) == 1
        assert any(check.get("pointer", "").startswith("/coverage/") for check in output.artifact["premarket_checks"])
    if holding and position_count == 0:
        assert output.verification["status"] == "incomplete"
        assert output.verification["data"] == "insufficient"
        assert "当前模拟持仓未能核对" in output.text
    elif holding and not valid_holding_advice:
        assert output.verification["status"] == "incomplete"
        assert output.verification["data"] == "available"
        assert any(row["code"] == "premarket_judgment_missing" for row in output.verification["findings"])
    elif not coverage_gap:
        assert output.verification["status"] == "complete"
    if valid_holding_advice:
        assert advice in output.text


@pytest.mark.parametrize("full,stale_quote,has_change", [
    (False, False, True), (False, True, True), (True, False, True), (True, False, False),
])
def test_premarket_uses_dated_close_and_keeps_unresolved_snapshot_separate(monkeypatch, full, stale_quote, has_change):
    from trade_compass_agent.runtime.tools import search

    _sources(monkeypatch)
    snapshot = calendar.read_corporate_calendar(DAY, ["002653"], clock=_clock)
    today = "20261201"
    rows = [
        {"ts_code": "DJI", "trade_date": today, "close": 51000, "pct_chg": -0.75 if has_change else None},
        {"ts_code": "IXIC", "trade_date": today if full else "20261130", "close": 25000, "pct_chg": 1.25},
        {"ts_code": "SPX", "trade_date": today, "close": 7500, "pct_chg": 1.5},
    ]
    if not full:
        rows.append({**rows[2], "close": 7400})
    monkeypatch.setenv("TEST_MARKET_TOKEN", "quote-token")
    monkeypatch.setattr(premarket_indices, "query_tushare", lambda *_a, **kw: pd.DataFrame(rows))
    real_read = premarket_indices.read_us_index_closes
    monkeypatch.setattr(premarket_indices, "read_us_index_closes", lambda day, config: real_read(day, config, now=_clock()))
    quotes = [{"symbol": code, "date": "2026-12-01", "name": name, "market_date": "2026-12-01",
               "market_time": "2026-12-01T16:12:00-05:00",
               "price_type": "latest_quote", "price_unit": "index_points", "price": 9999, "change_pct": 2}
              for code, name in [("gb_dji", "道琼斯"), ("gb_ixic", "纳斯达克"), ("gb_inx", "标普500")]]
    if stale_quote:
        quotes[2].update(date="2026-11-30", market_date="2026-11-30")
    monkeypatch.setattr(search, "tool_sina_realtime_quote", lambda **_kw: json.dumps({"quotes": quotes}))

    async def review_global(ctx, prompt, _job, **_kwargs):
        assert "美股日线收盘回执" in prompt
        catalog = EvidenceCatalog.build(ctx.report_evidence, run_scope="global")
        assert sorted(fact.value for fact in catalog.facts.values() if fact.metric == "close") == (
            ["25000", "51000", "7500"] if full else ["51000"]
        )
        return StepOutput(message="简要研判")

    monkeypatch.setattr(operations, "run_agent_step", review_global)
    config = AppConfig(data_provider="auto", data=DataConfig(tushare_enabled=True, tushare_token_env="TEST_MARKET_TOKEN"))
    step = asyncio.run(operations.check_global_markets(StepContext(config=config, date=DAY)))
    prompt = operations._premarket_market_prompt(step.data)
    assert "2026-12-01（美东）日线收盘" in prompt and "道琼斯工业指数 收盘 51000 点" in prompt
    assert "source_url" not in prompt and "道琼斯 最新报价" not in prompt
    assert ("纳斯达克 最新报价 9999 点" in prompt) is not full
    assert ("标普500 最新报价" in prompt) == (not full and not stale_quote)
    assert len(step.data["us_index_snapshot"]["quotes"]) == 3
    receipts = [
        ("premarket_corporate_calendar", json.dumps(snapshot)),
        ("builtin.check_global_markets", json.dumps({"data": step.data})),
        ("builtin.scan_portfolio_exits", json.dumps({"data": {"positions": [], "position_count": 0}})),
    ]

    def review_brief(_system, raw):
        data = json.loads(raw)
        if "schema" in data:
            match = next(row["id"] for row in report_facts(data) if row["metric"] == "close")
            return json.dumps({"priority_refs": [match], "risk_refs": [match], "notes": [], "position_plans": []})
        assert "美东交易日" in data["report"]
        return '{"missing":[]}'

    result = publish_report(task="盘前简报", draft="", tool_results=receipts, run_scope="close-brief",
                            call=review_brief, premarket=True)
    assert "[Tushare Pro 日线]" in result.text
    assert "收盘价 51000点" in result.text
    assert ("最新报价快照" in result.text) is not full
    assert ("Tushare Pro 未能核对" in result.text) is not full
    assert result.verification["status"] == ("complete" if full else "incomplete")
    facts = {fact["id"]: fact for fact in result.artifact["facts"]}
    attention = [check for check in result.artifact["premarket_checks"] if check.get("selection") in {"priority", "risk"}]
    assert len(attention) == 2
    for check in attention:
        if not has_change:
            assert "涨跌幅" not in check["text"] and len(check["facts"]) == 1
            continue
        assert "2026-12-01 美东交易日涨跌幅 -0.75%" in check["text"]
        close, change = [facts[ref] for ref in check["facts"]]
        assert (change["entity"], change["metric"], change["value"]) == (close["entity"], "change_pct", "-0.75")
        assert change["receipt_id"] == close["receipt_id"]
    market = [facts[item["ref"]] for item in result.artifact["published_document"]["items"] if item["section"] == "market"]
    assert all(fact["unit"] == "点" and fact["observed_at"] == "2026-12-01" for fact in market if fact["metric"] == "close")
    expected = {
        "gb_dji": "close", "gb_ixic": "close" if full else "change_pct", "gb_inx": "close" if full else "change_pct",
    }
    if stale_quote:
        del expected["gb_inx"]
    assert {fact["entity"]: fact["metric"] for fact in market} == expected


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("missing_analysis", [False, True])
def test_premarket_position_plan_binds_account_quote_and_same_day_event(monkeypatch, late, missing_analysis):
    _sources(monkeypatch)
    snapshot = calendar.read_corporate_calendar(DAY, ["002653", "603062"],
                                                clock=(lambda: _clock(10, 0)) if late else _clock)
    positions = [
        {"symbol": "002653", "account": "short_stock", "quantity": 100,
         "last_price": 20, "price_is_fresh": True, "price_source": "market"},
        {"symbol": "002653.SZ", "account": "mid_term", "quantity": 100,
         "last_price": 717, "price_is_fresh": False, "price_source": "last_trade"},
        {"symbol": "603062", "account": "short_stock", "quantity": 100,
         "last_price": 20, "price_is_fresh": True, "price_source": "market"},
    ]
    receipts = [("premarket_corporate_calendar", json.dumps(snapshot)),
                ("builtin.scan_portfolio_exits", json.dumps({"data": {"positions": positions, "position_count": 3}}))]
    task = "给出关注事项、风险提示和基于本轮资料的持仓建议，允许附条件观察。"

    def model(_system, raw):
        data = json.loads(raw)
        if "schema" not in data:
            assert DAY.isoformat() in data["task"]
            assert "持仓建议" not in data["task"]
            assert "风险" in data["task"]
            assert ("补验" in data["task"]) is late
            if not late:
                assert "002653.SZ · 中线账户 · 暂缓调整" in data["report"]
                assert "603062.SH · 短线股票账户" in data["report"]
            if missing_analysis:
                return json.dumps({"missing": [
                    {"kind": "content", "requirement": "交付风险提示", "reason": "风险提示未说明要关注的风险"},
                ]})
            return '{"missing":[]}'
        assert data["task"] == task
        facts = report_facts(data)
        holdings = {(row["subject"], row["account"]): row["id"] for row in facts if row["metric"] == "quantity"}
        correct = next(row["id"] for row in facts if row["metric"] == "calendar_dividend_ex_date")
        unlock = next(row["id"] for row in facts if row["metric"] == "calendar_unlock_date")
        short = holdings["002653", "short_stock"]
        shares = holdings["603062", "short_stock"]
        offered = data["position_choices"]
        if late:
            assert offered == {}
        else:
            assert offered[short]["has_valuation"] is True
            assert offered[holdings["002653.SZ", "mid_term"]]["has_valuation"] is False
            assert offered[short]["event_refs"] == [correct]
            assert offered[shares]["event_refs"] == [unlock]
        return json.dumps({"priority_refs": [correct], "risk_refs": [unlock], "notes": [], "position_plans": [
            {"holding_ref": short, "action": "review_event", "event_ref": unlock},
            {"holding_ref": short, "action": "review_event", "event_ref": correct},
            {"holding_ref": shares, "action": "review_event", "event_ref": unlock},
        ]})

    output = publish_report(task=task, draft="", tool_results=receipts, run_scope="account-plans",
                            call=model, premarket=True)
    assert output.verification["status"] == ("incomplete" if missing_analysis else "complete")
    assert any(row["code"] == "required_content_missing" for row in output.verification["findings"]) == missing_analysis
    checks = [check for check in output.artifact["premarket_checks"] if check.get("selection") == "position"]
    rejected = {item["item_id"] for item in output.verification["rejected_items"]}
    if late:
        assert not checks
        assert len(rejected) == 3
        assert "## 持仓建议" not in output.text
    else:
        assert len(checks) == 3
        facts = {fact["id"]: fact for fact in output.artifact["facts"]}
        assert "按账户计的持仓记录 3条" in output.text
        by_owner = {(facts[check["holding"]]["entity"], facts[check["holding"]]["account"]): check for check in checks}
        short = by_owner["002653", "short_stock"]
        assert {facts[key]["entity"] for key in short["facts"]} == {"002653", "002653.SZ"}
        mid_term = by_owner["002653.SZ", "mid_term"]
        assert mid_term["facts"] == [mid_term["holding"]]
        assert "当前报价待核对" in mid_term["text"] and "717" not in output.text
        unlocked = by_owner["603062", "short_stock"]
        assert "先核对发行人公告" in unlocked["text"]
        assert rejected == {"premarket-position-1"}


def test_duplicate_position_identity_remains_unavailable_even_when_equivalent_facts_are_collapsed(monkeypatch):
    _sources(monkeypatch)
    snapshot = calendar.read_corporate_calendar(DAY, ["002653"], clock=_clock)
    row = {"symbol": "002653", "account": "short_stock", "quantity": 100}
    receipts = [("premarket_corporate_calendar", json.dumps(snapshot)),
                ("builtin.scan_portfolio_exits", json.dumps({"data": {"positions": [row, row], "position_count": 2}}))]

    def model(_system, raw):
        data = json.loads(raw)
        if "schema" not in data:
            return '{"missing":[]}'
        assert data["position_choices"] == {}
        event = next(row["id"] for row in report_facts(data) if row["metric"] == "calendar_dividend_ex_date")
        return json.dumps({"priority_refs": [event], "risk_refs": [event], "notes": []})

    report = publish_report(task="盘前简报", draft="", tool_results=receipts, run_scope="duplicate-position",
                            call=model, premarket=True)
    assert report.verification["data"] == "insufficient"
    assert "当前模拟持仓未能核对" in report.text
    assert not any(check.get("selection") == "position" for check in report.artifact["premarket_checks"])


def test_premarket_workflow_persists_calendars_as_part_of_the_same_report(tmp_path, monkeypatch):
    calls = _sources(monkeypatch, incomplete=True)
    read = calendar.read_corporate_calendar
    monkeypatch.setattr(calendar, "read_corporate_calendar", lambda day, symbols, **_: read(day, symbols, clock=_clock))
    monkeypatch.setattr(operations, "scan_portfolio_exits", _positions)
    monkeypatch.setattr(operations, "reconcile_portfolio_memory", _other)
    monkeypatch.setattr(operations, "scan_overnight_news", _other)
    monkeypatch.setattr(operations, "check_global_markets", _other)
    monkeypatch.setattr(operations, "run_agent_step", _report)
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="disabled"), watchlists=Watchlists(stocks=["600519"], etfs=[], mid_term=[]))
    first = run_workflow_asset_by_id("premarket_briefing", {"as_of": str(DAY), "run_id": "p3-normal"}, config=config, run_id="p3-normal")
    prior_calls = len(calls)
    second = run_workflow_asset_by_id("premarket_briefing", {"as_of": str(DAY), "run_id": "p3-continued"}, config=config, run_id="p3-continued")
    assert len(calls) == prior_calls * 2
    path = config.data_dir / "workflows" / "premarket_briefing" / f"{DAY}.jsonl"
    stored = [json.loads(line) for line in path.read_text().splitlines()]
    assert [row["run_id"] for row in stored] == [first["run_id"], second["run_id"]]
    for stored_run in stored:
        result = extract_analysis_from_artifact(str(path), run_id=stored_run["run_id"])
        assert result is not None
        assert "600519.SH · 预约披露财报" in result and "002653.SZ · 除权除息" in result
        assert "数据缺口" in result and result.endswith("已核对原盘前分析。")
        assert stored_run["data"]["corporate_calendar"]["securities"] == ["002653.SZ", "600519.SH"]
    assert not (config.data_dir / "paper_trades.jsonl").exists()


async def _positions(_):
    return StepOutput(message="", data={"positions": [{"symbol": "002653"}]})


async def _other(_):
    return StepOutput(message="")


async def _report(ctx, prompt, job_id, **_):
    assert "持仓详情" in prompt and job_id == "premarket" and ctx.run_id
    assert "002653.SZ · 除权除息" in prompt
    assert str(DAY) in prompt and "只读工具补查" in prompt
    assert ctx.report_task and "今日关注事项" in ctx.report_task and "覆盖待核实" not in ctx.report_task
    assert ctx.report_task not in prompt
    assert ctx.premarket_report
    assert any(row["state"] != "read" for row in json.loads(ctx.report_evidence[-1][1])["coverage"])
    catalog = EvidenceCatalog.build(ctx.report_evidence, run_scope=ctx.run_id)
    event, = [fact for fact in catalog.facts.values() if fact.entity == "002653.SZ"]
    assert event.metric == "calendar_dividend_ex_date" and event.value == DAY.isoformat()
    return StepOutput(message="盘前分析", data={"analysis": "已核对原盘前分析。"})
