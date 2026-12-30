"""A dated multiple can test a counterfactual but never supplies a forecast."""
from datetime import date
import json

import pytest

from trade_compass_agent.bots.discovery_review import _market_reading
from trade_compass_agent.evaluation import discovery_baseline as base
from trade_compass_agent.evaluation import discovery_expectations as ex
from trade_compass_agent.evaluation import discovery_online as on
from trade_compass_agent.evaluation.agent_research import _hash

DAY = date(2026, 1, 8)
CODE = "000111.SZ"


def financials():
    return [dict(SECUCODE=CODE, REPORTDATE=end, PARENT_NETPROFIT=v, EITIME=notice,
                 UPDATE_DATE=notice, NOTICE_DATE=notice)
            for end, v, notice in [("2025-09-30", 60, "2026-01-07"), ("2024-12-31", 100, "2025-02-01"),
                                   ("2024-09-30", 30, "2024-10-09")]]


def history():
    return [dict(SECUCODE=CODE, TRADE_DATE=f"2026-01-0{d}", PE_TTM=pe, TOTAL_SHARES=100, CLOSE_PRICE=p, CHANGE_RATE=r)
            for d, pe, p, r in [(8, 37, 11, 0), (7, 70, 11, 10), (6, 10, 10, 0), (5, 6, 10, 0)]]


def test_published_components_and_strictly_pre_release_hurdle(monkeypatch):
    rows = history()
    source = {"本日": rows[0], "公告ID标题入库时间节选": [], "expectations_enabled": True, "price_report_scenarios": True}
    requested = []
    def load(code, d, t):
        assert code == CODE and d == DAY
        requested.append(t)
        return dict(priced_path=rows, issued_reports=financials())[t]
    monkeypatch.setattr(on, "_load", load)
    packet = dict(subject=CODE, day=str(DAY), disclosures={})
    for tool in ("price_path", "financials"):
        receipt = on.fetch(CODE, DAY, tool, source, adaptive=True, comparisons=True)
        assert receipt["status"] == "observed"
        packet["disclosures"][f"{DAY}/{CODE}/online/{tool}"] = dict(available=str(DAY), text=json.dumps(receipt))
    assert requested == ["priced_path", "issued_reports"]
    ex.configure(packet)
    analysis = packet["expectations"]
    s = analysis["report_sensitivity"]
    assert s["before"] == "2026-01-06" and s["observations"] == 2
    assert s["trailing_yuan"] == 130 and s["reported_yuan"] == 60
    assert s["prior_close"] == dict(pe=10, required_trailing_yuan=110, required_cumulative_yuan=40,
                                     reported_minus_required_yuan=20)
    assert s["prior_median"]["pe"] == 8 and s["prior_median"]["reported_minus_required_yuan"] == -7.5
    assert s["sign_changes"] and s["guidance"] is None
    assert s["change"]["window_pct"] == pytest.approx(10) and s["change"]["after_pct"] == 0
    record = dict(expectations=analysis, evidence=analysis["sources"])
    assert _market_reading(source, record, packet["disclosures"])["scenario"] == s
    s["prior_close"]["pe"] += 1
    with pytest.raises(ValueError, match="changed report"):
        _market_reading(source, record, packet["disclosures"])


def test_filter_before_paging_and_fail_if_source_ignores_it(monkeypatch):
    class Response:
        status_code = 200
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass
        def iter_content(self, size):
            yield json.dumps(dict(success=True, result=dict(count=1, data=[row]))).encode()
    row = dict(financials()[0], TOTAL_OPERATE_INCOME=200, BASIC_EPS=None, MGJYXJJE=1, YSTZ=3, SJLTZ=7)
    def get(url, *, params, **kw):
        assert "(NOTICE_DATE<'2026-01-08')" in params["filter"]
        assert not kw["allow_redirects"]
        return Response()
    monkeypatch.setattr(on.requests, "get", get)
    monkeypatch.setattr(on, "rate_limit_domain", lambda _: None)
    assert on._load(CODE, DAY, "issued_reports") == [row]
    row["NOTICE_DATE"] = str(DAY)
    with pytest.raises(ValueError, match="misdated"):
        on._load(CODE, DAY, "issued_reports")


def test_unknown_latest_version_missing_or_substituted_period_cannot_silently_roll():
    rows = financials()
    assert base.rolling(rows[:-1], CODE, DAY)["missing"] == "2024-09-30"
    assert base.rolling(rows[1:], CODE, DAY)["trailing_yuan"] == 100
    rows[0]["EITIME"] = str(DAY)
    assert base.rolling(rows, CODE, DAY)["gap"] == "latest_report_version_unavailable"
    with pytest.raises(ValueError):
        base.rolling(rows+rows, CODE, DAY)
    with pytest.raises(ValueError):
        base.rolling(rows, "123456.SZ", DAY)


def test_dispersion_and_conflict_and_no_assumed_constant_share_count():
    reports = base.rolling(financials(), CODE, DAY)
    rows = history()
    data = ex.price_path(rows, CODE, DAY, rows[0])
    base.add_multiples(data, rows, rows[0])
    guidance = dict(period="2025-09-30", issued="2026-01-07", actual=60, low=40, high=55, guidance="2025-10-01")
    x = base.sensitivity(reports, data, [guidance], DAY)
    assert x["prior_close"]["required_vs_guidance"] == "inside"
    assert x["prior_median"]["required_vs_guidance"] == "above"
    assert base.sensitivity(reports, data, [dict(guidance, actual=58)], DAY)["gap"] == "conflicting_rolling_statement"
    data["closes"][-1][-1] *= 2
    assert base.sensitivity(reports, data, [], DAY)["observations"] == 1
    data["closes"][-2][-1] *= 2
    assert base.sensitivity(reports, data, [], DAY)["gap"] == "share_base_changed"
    changed = ex.price_path(rows, CODE, DAY, rows[0])
    base.add_multiples(changed, rows, dict(rows[0], PE_TTM=10))
    assert base.sensitivity(reports, changed, [], DAY)["gap"] == "quote_version_mismatch"
    assert _hash(rows) != _hash(changed)


def test_late_revision_does_not_enter_prior_close_financials():
    rows = financials()
    rows[0]["UPDATE_DATE"] = str(DAY)
    legacy = on.summarize(rows, CODE, DAY, "financials", {})
    assert legacy["rows"][0] == rows[0]
    dated = on.summarize(rows, CODE, DAY, "financials", {}, before_close=True)
    assert dated["missing"] == ["2025-09-30"] and rows[0] not in dated["rows"]
    assert base.rolling(rows, CODE, DAY)["gap"] == "latest_report_version_unavailable"


@pytest.mark.parametrize("first", ["price_path", "valuation"])
@pytest.mark.parametrize("kind", ["available", "short", "failed", "corrupted"])
def test_two_quote_views_share_one_attempt_across_restart(tmp_path, monkeypatch, first, kind):
    from datetime import timedelta
    from test_discovery_frontier import CODE as subject, DAYS, advance, lane_at, marginal_study, peer_final, pick, sc, step
    from trade_compass_agent.bots.discovery_review import inbox
    from trade_compass_agent.bots.store import BotError, BotService
    from trade_compass_agent.evaluation.discovery_bot import BotDiscovery

    lane = lane_at(tmp_path, sc.PagedPlan)
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(selection=dict(subject=subject, question="历史门槛"), reason="估值变化"))
    d = DAYS[1]
    called = []

    def read(code, day, request):
        assert code == subject and day == d and request == "priced_path" and not called
        called.append(code)
        if kind == "failed":
            raise TimeoutError("private")
        return [dict(TRADE_DATE=str(d-timedelta(days=i)), SECUCODE=code, PE_TTM=8+i/10, CLOSE_PRICE=10,
                     CHANGE_RATE=2, TOTAL_SHARES=100) for i in range(4 if kind == "short" else 22)]

    monkeypatch.setattr(on, "_load", read)
    second, = base.QUOTE_TOOLS - {first}
    start = f"{d}/{subject}"
    ids = []
    for tool in [first, second]:
        field = "dated_pe" if tool == "valuation" else "price_response"
        fields = marginal_study(action="fetch", tool=tool, evidence=[start, *ids],
                                needs={tool: dict(field=field, decision="核实跌价依据")}).model_dump()
        step(lane, sc.GapStudy(**fields))
        assert on.fulfill(lane)
        ids.append(start+"/online/"+tool)
        lane = BotDiscovery(BotService(lane.service.data_dir, lane.service.memory_dir), lane.bot_id, lane.plan)
    assert called == [subject]
    state = lane.snapshot()
    a, b = [json.loads(state["docs"][key]["text"]) for key in ids]
    assert a["quote_basis"] == dict(b["quote_basis"], reused=False) and b["quote_basis"]["reused"]
    assert all("quote_window" not in rec for rec in [a, b])
    status = {r["tool"]: r["status"] for r in (a, b)}
    if kind == "failed":
        assert set(status.values()) == {"execution_failed"} and a["result"] == b["result"] == {"cause": "TimeoutError"}
    else:
        assert status == dict(price_path="observed", valuation="unavailable" if kind == "short" else "observed")
        if kind == "available" and first == "price_path":
            assert state["topics"]["new/"+subject]["evidence_log"][-1]["change"] == "duplicate"
    step(lane, sc.GapStudy(**dict(peer_final(subject).model_dump(), evidence=ids)))
    item, = inbox(lane.service, lane.bot_id)["items"]
    assert [ref["reused"] for ref in item["evidence"]] == [False, True]
    if kind == "corrupted":
        with lane.service.connect(write=True) as db:
            with lane._book(db)._transaction() as state:
                state["quote_windows"][start]["rows"][0]["PE_TTM"] = 50
        with pytest.raises(BotError, match="核对"):
            inbox(lane.service, lane.bot_id)
