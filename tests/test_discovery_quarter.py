"""Quarter-level counterevidence must survive selection, verification and replay."""
from datetime import date
import json
from types import SimpleNamespace

import pytest

from trade_compass_agent.bots import discovery as worker, discovery_review as reader
from trade_compass_agent.evaluation import discovery_outlook as outlook, discovery_quarter as q
from trade_compass_agent.evaluation import discovery_schedule as sc, discovery_shadow as shadow
from trade_compass_agent.evaluation import discovery_survey as survey
from trade_compass_agent.llm.providers import ChatCompletion
import test_discovery_frontier as fx
from test_discovery_outlook import BASE, inputs, prepared, stable
from test_discovery_survey import CODE, DAY, PERIOD, quote, statement


def filing(code=CODE, **updates):
    return statement(code, str(BASE), **dict(dict(NOTICE_DATE="2025-10-20", EITIME="2025-10-19",
                                                  UPDATE_DATE="2025-10-22", PARENT_NETPROFIT=130.5), **updates))


def panel(**changes):
    return stable(inputs()._replace(bases={CODE: filing(**changes)}))


@pytest.mark.parametrize("end,base", [("2025-06-30", "2025-03-31"), ("2025-09-30", "2025-06-30"),
                                      ("2025-12-31", "2025-09-30")])
def test_quarter_is_cumulative_less_immediately_preceding_amount(end, base):
    end = date.fromisoformat(end)
    t = statement(period=base, PARENT_NETPROFIT=45.3)
    part = q.derive(t, CODE, end, DAY, 22.2, 45.3)
    assert (part.low_yuan, part.high_yuan) == (-23.1, 0)
    assert q.derive(dict(t, PARENT_NETPROFIT=-50.1), CODE, end, DAY, -30.5, -30.5).low_yuan == 19.6
    assert not q.derive(t, CODE, date(2026, 3, 31), DAY, 1, 2)
    assert not q.derive(t, CODE, date(2026, 6, 30), DAY, 1, 2)
    with pytest.raises(ValueError):
        q.derive(t, "999999.SH", end, DAY, 1, 2)


@pytest.mark.parametrize("changes", [
    {"UPDATE_DATE": "2026-01-09"}, {"UPDATE_DATE": str(DAY)}, {"EITIME": str(DAY)},
    {"NOTICE_DATE": str(DAY)}, {"EITIME": None}, {"PARENT_NETPROFIT": None},
    {"PARENT_NETPROFIT": False}, {"PARENT_NETPROFIT": float("nan")}, {"NOTICE_DATE": "2025-09-29"},
])
def test_late_or_missing_financial_version_keeps_the_candidate_and_unknown_value(changes):
    result = panel(**changes)
    raw = result.rows[CODE].document(compare=True)
    assert "quarter" not in raw and q.bounds(raw) == [None, None] and raw["high"] == 100
    assert q.summary({CODE: raw}) == [0, 0, 0]


def test_compatibility_roundtrip_and_issuer_period_ownership():
    old = stable(inputs()).model_dump(mode="json")
    assert "quarters" not in old["sources"] and "quarter" not in old["rows"][CODE]
    p = panel()
    assert outlook.Panel.model_validate_json(p.model_dump_json()) == p
    x = p.rows[CODE]
    assert q.bounds(x.model_dump()) == [-50.5, -30.5]
    assert q.summary({CODE: x.model_dump()}) == [1, 1, 0]
    assert outlook.bound(x.document(compare=True), CODE, x.board, DAY) == x
    for change in (dict(subject="another"), dict(baseline="2025-06-30"), dict(reported_yuan=100),
                   dict(high_yuan=99), dict(announced="2025-11-01"), dict(visible=str(DAY))):
        data = x.document(compare=True)
        data["quarter"].update(change)
        with pytest.raises(ValueError):
            outlook.bound(data, CODE, x.board, DAY)
    changed = p.model_dump(mode="json")
    changed["rows"][CODE]["quarter"].update(reported_yuan=10, low_yuan=70, high_yuan=90)
    with pytest.raises(ValueError, match="quarter evidence"):
        outlook.Panel.model_validate(changed)


def test_frozen_financial_source_is_reused_only_in_new_plan(monkeypatch):
    calls = []
    class Page:
        def raise_for_status(self):
            pass
        def json(self):
            if calls[-1]["reportName"] == shadow.MARKET:
                row = quote(DAY)
            else:
                row = filing()
                if "EITIME" not in calls[-1]["columns"]:
                    del row["PARENT_NETPROFIT"], row["EITIME"]
            return dict(result=dict(count=1, data=[row]))
    def get(url, *, params, **kwargs):
        calls.append(params)
        return Page()
    monkeypatch.setattr(shadow.requests, "get", get)
    monkeypatch.setattr(shadow, "_notices", lambda d: {})
    monkeypatch.setattr(shadow, "rate_limit_domain", lambda d: None)
    monkeypatch.setattr(survey.repricing, "capture", lambda *a, **kw: SimpleNamespace(model_dump=lambda **k: {}))
    def capture(day, market, sessions, *, inputs):
        if inputs.bases is not None:
            assert inputs.bases[CODE]["PARENT_NETPROFIT"] == 130.5
        return SimpleNamespace(model_dump=lambda **k: {"quarters": inputs.bases is not None})
    monkeypatch.setattr(survey, "capture", capture)
    for flag in [False, True]:
        calls.clear()
        data = shadow.capture(DAY, BASE, survey_sessions=2, scan_guidance=True, split_quarters=flag)
        assert [x["reportName"] for x in calls] == [shadow.MARKET, shadow.FINANCE]
        assert ("PARENT_NETPROFIT" in calls[1]["columns"]) == flag
        assert "PARENT_NETPROFIT" not in data["finance"][CODE] and "EITIME" not in data["finance"][CODE]
        assert data["release_survey"] == {"quarters": flag}


def with_quarters(data, pending):
    for code, amount in ((fx.CODE, 140), ("000006.SZ", -170)):
        r = pending["rows"][code]
        if amount < 0:
            r.update(low=-150, high=-110)
        t = filing(code, PARENT_NETPROFIT=amount)
        data["finance"][code] = {k: v for k, v in t.items() if k not in ("PARENT_NETPROFIT", "EITIME")}
        part = q.derive(t, code, date.fromisoformat(PERIOD), fx.DAYS[1], r["low"], r["high"])
        r["quarter"] = part.model_dump(mode="json")
    pending["sources"]["quarters"] = sc._hash({k: r["quarter"] for k, r in pending["rows"].items()})


def test_opposite_quarters_across_industries_reach_decision_and_user_after_restart(tmp_path):
    lane = prepared(tmp_path, with_quarters, worker.PublicQuarterPlan)
    assert fx.advance(lane, 1)
    proposal = dict(group="quarter_floor", bins=2, where={"quarter_ceiling": "negative"},
                    match={"guidance_floor_change": "positive"})
    pick = sc.QuarterAgenda(reason="核对反例", selection=dict(subject="A", question="累计变化是否持续", test=proposal))
    packet = fx.step(lane, pick)
    assert packet["release_survey"]["outlook"]["quarters"] == {"A": [1, 1, 0], "B": [1, 0, 1]}
    with pytest.raises(ValueError):
        sc.OutlookAgenda.model_validate(pick.model_dump())
    def mock(messages, tools):
        assert not tools and "quarter_floor" in messages[0].content and "quarter_ceiling" in messages[0].content
        return ChatCompletion(provider="codex", model="test", content=pick.model_dump_json())
    cfg = SimpleNamespace(llm=SimpleNamespace(provider="codex", model="test"))
    assert sc.review_packet(cfg, packet, {}, lambda _: SimpleNamespace(complete=mock)) == pick
    lane = fx.BotDiscovery(lane.service, lane.bot_id, lane.plan)
    members = fx.step(lane, sc.QuarterMembers(reason="确认经营约束", selection=dict(subject=fx.CODE, question="现金")))
    calc, = members["calculations"]
    assert calc["eligible"] == 1 and calc["unknown_filter"] == 5
    assert members["release_survey"]["outlook"]["quarter_ranges"] == {fx.CODE: [-40, -10]}
    packet = fx.step(lane, sc.RelativeStudy(**fx.peer_final(fx.CODE).model_dump(), peer_comparison="unused"))
    assert "quarter_comparison" not in packet["release_survey"]
    lane = fx.BotDiscovery(lane.service, lane.bot_id, lane.plan)
    study, = reader.inbox(lane.service, lane.bot_id)["items"]
    assert not study["review"] and "quarter_comparison" not in study["market"]
    assert study["market"]["outlook"]["quarter"]["high_yuan"] == -10
    forecast, = lane.snapshot()["frontier"]["forecasts"]
    assert forecast["entry"]["implied_quarter"] == "negative"
    assert not forecast["qualified"]


def observed_statements(amount=130.5):
    return dict(rows=[filing(PARENT_NETPROFIT=amount)], issued_through=str(BASE), rolling=dict(
        period=str(BASE), components=[
            dict(period=str(BASE), amount=amount, sign=1, issued="2025-10-20", visible="2025-10-22"),
            dict(period="2024-12-31", amount=-20, sign=1, issued="2025-03-03", visible="2025-03-04"),
            dict(period="2024-09-30", amount=-60, sign=-1, issued="2024-10-20", visible="2025-10-20")]))


def compare_preview(observed, *, cited=True, signal="opportunity"):
    candidate = panel().rows[CODE].document(compare=True)
    doc = {"本日": quote(DAY), "待核预告": candidate}
    base = dict(text=json.dumps(doc), id=f"{DAY}/{CODE}", subject=CODE, available=str(DAY))
    key = base["id"]+"/online/financials"
    receipt = dict(subject=CODE, as_of=str(DAY), tool="financials", result=observed,
                   digest=sc._hash(observed), status="observed")
    refs = {key: dict(base, id=key, text=json.dumps(receipt))}
    result = dict(assessment=dict(signal=signal, attention="review"), peer_comparison="unused",
                  evidence=[base["id"], key] if cited else [base["id"]])
    survey.settle(base, result, {key: receipt})
    return doc, result, refs


def test_only_same_day_cited_forecast_and_fiscal_inputs_produce_yoy_and_consumer_verifies():
    doc, outcome, refs = compare_preview(observed_statements())
    assert not outcome["screen"]["conflicts"]
    public = reader._market_reading(doc, outcome, refs)
    prior = public["quarter_comparison"]
    assert prior == dict(baseline="2024-09-30", reported_yuan=-60, visible="2025-10-20", previous_yuan=40,
                         low_change_yuan=-90.5, high_change_yuan=-70.5)
    assert public["outlook"]["previous"] == -20 and public["outlook"]["low"] > 0
    assert outcome["assessment"]["attention"] == "review"
    key, = refs
    for invalid in (dict(subject="another"), dict(available="2026-01-07"), dict(id="stale")):
        with pytest.raises(ValueError, match="quarterly receipt"):
            reader._market_reading(doc, outcome, {key: dict(refs[key], **invalid)})
    outcome["screen"]["quarter_comparison"]["low_change_yuan"] = 100
    with pytest.raises(ValueError, match="changed quarterly"):
        reader._market_reading(doc, outcome, refs)


@pytest.mark.parametrize("cited", [True, False])
def test_uncited_and_missing_are_not_zero_and_inconsistent_version_blocks_opportunity_only(cited):
    for raw in (dict(rows=[]), dict(rows=[filing()], rolling=dict(gap="missing_rolling_component"))):
        doc, result, refs = compare_preview(raw, cited=cited)
        visible = reader._market_reading(doc, result, refs)
        assert not visible["conflict"] and "quarter_comparison" not in visible
    for signal, attention in [("opportunity", "silent"), ("risk", "review")]:
        doc, result, refs = compare_preview(observed_statements(130.51), cited=cited, signal=signal)
        visible = reader._market_reading(doc, result, refs)
        assert visible["conflict"] and "quarter_comparison" not in visible
        assert result["assessment"]["attention"] == attention
    if not cited:
        assert "quarter_comparison" not in reader._market_reading(*compare_preview(observed_statements(), cited=False))


@pytest.mark.parametrize("edits", [dict(visible="2026-01-08"), dict(sign=1), dict(period="2024-06-30")])
def test_prior_term_cannot_be_late_reversed_or_a_different_period(edits):
    raw = observed_statements()
    raw["rolling"]["components"][-1].update(edits)
    with pytest.raises(ValueError):
        compare_preview(raw)
