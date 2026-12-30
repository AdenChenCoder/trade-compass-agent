"""Adjusted guidance is a separate source and a challenge, never a replacement for net profit."""
from datetime import date
import json
from types import SimpleNamespace

import pytest
import requests

from trade_compass_agent.bots import discovery as worker, discovery_review as reader
from trade_compass_agent.evaluation import discovery_outlook as outlook, discovery_recurring as recurring
from trade_compass_agent.evaluation import discovery_schedule as sc, discovery_survey as survey
from trade_compass_agent.llm.providers import ChatCompletion, LLMExecutionCancelled
import test_discovery_frontier as fx
from test_discovery_outlook import inputs, prepared, raw, stable
from test_discovery_quarter import BASE, CODE, DAY, PERIOD, filing, with_quarters
from test_discovery_survey import quote


def adjusted(**edits):
    return raw(**dict(dict(PREDICT_FINANCE_CODE="005", PREDICT_AMT_LOWER=-80, PREDICT_AMT_UPPER=-60,
                           PREYEAR_SAME_PERIOD=-50), **edits))


def paired(monkeypatch, *records, failure=None, legacy=False):
    def receive(report, fields, where, order, identity):
        assert report == survey.ex.GUIDANCE and 'PREDICT_FINANCE_CODE="005"' in where
        assert f"NOTICE_DATE<'{DAY}'" in where and "PREYEAR_SAME_PERIOD" in fields
        if failure:
            raise failure
        return list(records)

    monkeypatch.setattr(survey, "_rows", receive)
    return stable(inputs()._replace(bases={CODE: filing()}, scan_recurring=not legacy))


def test_independently_derived_ranges_survive_snapshot_and_historical_replay(monkeypatch):
    panel = paired(monkeypatch, adjusted())
    r = panel.rows[CODE]
    assert r.recurring.gap is None and r.recurring.previous == -50 and r.high > 0
    doc = r.document(compare=True)
    assert recurring.direction(doc) == "up_down" and recurring.metrics(doc) == [-60, -20]
    assert outlook.bound(doc, CODE, r.board, DAY) == r
    raw_panel = panel.model_dump(mode="json", exclude_none=True)
    assert outlook.Panel.model_validate(raw_panel) == panel
    raw_panel["rows"][CODE]["recurring"]["low"] = -90
    with pytest.raises(ValueError, match="mismatched adjusted"):
        outlook.Panel.model_validate(raw_panel)
    for edit in (dict(subject="other"), dict(period="2025-09-30"), dict(issued="2026-01-06"),
                 dict(high=-91), dict(low=True), dict(gap="unavailable")):
        with pytest.raises(ValueError):
            outlook.bound(dict(doc, recurring=dict(doc["recurring"], **edit)), CODE, r.board, DAY)
    legacy = paired(monkeypatch, failure=AssertionError(), legacy=True)
    assert "recurring" not in legacy.rows[CODE].document(compare=True)
    assert "recurring" not in legacy.sources


@pytest.mark.parametrize("records,gap", [
    ([], "not_reported"),
    ([adjusted(SECUCODE="000333.SZ")], "not_reported"),
    ([adjusted(PREDICT_AMT_LOWER=None)], "incomplete_range"),
    ([adjusted(PREDICT_AMT_UPPER=-100)], "incomplete_range"),
    ([adjusted(), adjusted()], "execution_failed"),
    ([adjusted(NOTICE_DATE=str(DAY))], "execution_failed"),
    ([adjusted(PREDICT_FINANCE_CODE="004")], "execution_failed"),
    ([adjusted(REPORT_DATE="2026-06-30")], "execution_failed"),
])
def test_invalid_second_source_does_not_erase_the_primary(monkeypatch, records, gap):
    item = paired(monkeypatch, *records).rows[CODE]
    assert item.recurring.gap == gap and item.recurring.low is None and item.quarter
    doc = item.document(compare=False)
    assert recurring.direction(doc) is None and recurring.metrics(doc) == [None, None]


def test_do_not_replace_newer_disclosure_with_earlier_range(monkeypatch):
    data = inputs()._replace(bases={CODE: filing()}, scan_recurring=True)
    monkeypatch.setattr(survey, "_rows", lambda *_: [adjusted(NOTICE_DATE="2026-01-06"), adjusted()])
    r = stable(data, raw(NOTICE_DATE="2026-01-06")).rows[CODE]
    assert r.issued == date(2026, 1, 6) and r.recurring.gap == "different_version"
    r = paired(monkeypatch, adjusted(PREYEAR_SAME_PERIOD=0)).rows[CODE].document(compare=True)
    assert recurring.direction(r) == "up_down" and recurring.metrics(r) == [None, None]
    assert recurring.direction(paired(monkeypatch, adjusted(PREYEAR_SAME_PERIOD=None))
                               .rows[CODE].document(compare=True)) == "unknown"


def test_second_source_failure_empty_and_cancellation_are_distinct(monkeypatch):
    for failure, gap in [(survey.Unavailable(), "unavailable"), (requests.Timeout(), "execution_failed")]:
        r = paired(monkeypatch, failure=failure)
        assert r.status == "observed" and r.rows[CODE].recurring.gap == gap
    with pytest.raises(LLMExecutionCancelled):
        paired(monkeypatch, failure=LLMExecutionCancelled("cancel"))
    sources = {}
    monkeypatch.setattr(survey, "_rows", lambda *_: pytest.fail("no pending issuer"))
    recurring.attach({}, DAY, sources)
    assert sources == {"recurring": sc._hash({})}


def paired_frame(data, pending):
    with_quarters(data, pending)
    for k, r in pending["rows"].items():
        low = -20 if k == fx.CODE else 110
        r["recurring"] = dict(subject=k, period=PERIOD, issued=r["issued"], low=low, high=low+10, previous=100)
    pending["sources"]["recurring"] = recurring.digest(
        {k: outlook.Signal.model_validate(r) for k, r in pending["rows"].items()})


@pytest.mark.parametrize("plan", [worker.PublicRecurringPlan, worker.PublicPressurePlan])
def test_issuer_and_other_directions_compete_with_contradictory_signs(tmp_path, plan):
    lane = prepared(tmp_path, paired_frame, plan)
    assert fx.advance(lane, 1)
    test = dict(group="recurring_floor_change", bins=2, where={"guidance_floor_change": "positive"},
                match={"recurring_ceiling_change": "negative"})
    agenda = sc.RecurringAgenda(reason="按利润来源比较", selection=dict(subject="A", question="扣非是否反向", test=test))
    p = fx.step(lane, agenda)
    assert p["release_survey"]["outlook"]["recurring"] == {"A": [1, 0, 1, 0, 0], "B": [1, 0, 0, 1, 0]}
    with pytest.raises(ValueError):
        sc.QuarterAgenda.model_validate(agenda.model_dump())

    def run(messages, tools):
        assert not tools and "recurring_ceiling_change" in messages[0].content and "quality_yoy" in messages[0].content
        return ChatCompletion(provider="codex", model="test", content=agenda.model_dump_json())

    cfg = SimpleNamespace(llm=SimpleNamespace(provider="codex", model="test"))
    assert sc.review_packet(cfg, p, {}, lambda _: SimpleNamespace(complete=run)) == agenda
    members = fx.step(lane, sc.RecurringMembers(reason="核查扣非", selection=dict(subject=fx.CODE, question="核对现金流")))
    calc, = members["calculations"]
    assert calc["eligible"] == 1 and calc["unknown_filter"] == 5
    assert members["release_survey"]["outlook"]["recurring_ranges"] == {fx.CODE: [-120, -110, None]}
    lane = fx.BotDiscovery(lane.service, lane.bot_id, lane.plan)
    fx.step(lane, sc.RelativeStudy(**fx.peer_final(fx.CODE).model_dump(), peer_comparison="unused"))
    study, = reader.inbox(lane.service, lane.bot_id)["items"]
    assert not study["review"] and study["market"]["recurring_change"] == "up_down"
    assert study["market"]["peer_response"]["use"] == "unused"
    assert "recurring_quarter" not in study["market"]
    forecast, = lane.snapshot()["frontier"]["forecasts"]
    assert forecast["entry"]["recurring_change"] == "up_down" and not forecast["qualified"]


def quality(**edits):
    return dict(rows=[
        dict(dict(SECUCODE=CODE, REPORT_DATE=str(BASE), NOTICE_DATE="2025-10-20", UPDATE_DATE="2025-10-22",
                  KCFJCXSYJLR=-90.5, PARENTNETPROFIT=130.5), **edits),
        dict(SECUCODE=CODE, REPORT_DATE="2024-09-30", NOTICE_DATE="2024-10-20", UPDATE_DATE="2025-10-20",
             KCFJCXSYJLR=-40.5, PARENTNETPROFIT=-60)])


def preview(monkeypatch, details, *, cited=True, signal="opportunity", prior=-50):
    row = paired(monkeypatch, adjusted(PREYEAR_SAME_PERIOD=prior)).rows[CODE].document(compare=True)
    doc = {"本日": quote(DAY), "待核预告": row}
    base = dict(text=json.dumps(doc), id=f"{DAY}/{CODE}", subject=CODE, available=str(DAY))
    key = base["id"]+"/online/quality_yoy"
    receipt = dict(subject=CODE, as_of=str(DAY), tool="quality_yoy", result=details, digest=sc._hash(details), status="observed")
    refs = {key: dict(base, id=key, text=json.dumps(receipt))}
    result = dict(assessment=dict(signal=signal, attention="review"), peer_comparison="unused",
                  evidence=[base["id"], key] if cited else [base["id"]])
    survey.settle(base, result, {key: receipt})
    return doc, result, refs


def test_peer_return_citation_is_distinct_from_pricing_and_quality_receipts(monkeypatch):
    doc, result, refs = preview(monkeypatch, quality())
    result["expectations"] = dict(sources=[])
    relative = doc["待核预告"]["relative"]
    result["peer_comparison"] = relative
    reading = reader._market_reading(doc, result, refs, test_price_basis=True)
    assert reading["peer_response"] == dict(relative, use="cited")
    assert reading["recurring_quarter"] == result["screen"]["recurring_quarter"]
    result["peer_comparison"] = dict(relative, excess_pp=relative["excess_pp"]+1)
    with pytest.raises(ValueError, match="peer comparison"):
        reader._market_reading(doc, result, refs, test_price_basis=True)


def test_only_cited_same_issuer_quality_discloses_single_quarter_and_comparison(monkeypatch):
    doc, result, refs = preview(monkeypatch, quality())
    key, = refs
    market = reader._market_reading(doc, result, refs)
    expected = dict(baseline=str(BASE), reported_yuan=-90.5, low_yuan=10.5, high_yuan=30.5, prior="2024-09-30",
                    prior_reported_yuan=-40.5, previous_yuan=-9.5, low_change_yuan=20, high_change_yuan=40)
    assert market["recurring_change"] == "up_down" and market["recurring_quarter"] == expected
    packet = dict(online={}, day=str(DAY), subject=CODE, disclosures={**refs, f"{DAY}/{CODE}": {"text": json.dumps(doc)}},
                  expectations=dict(sources=[]))
    survey.context(dict(frontier=dict(survey={}, movement={}, matched={}, moves={})), packet)
    assert packet["release_survey"]["recurring_quarter"] == expected
    result["screen"]["recurring_quarter"]["low_yuan"] = -999
    with pytest.raises(ValueError, match="changed adjusted"):
        reader._market_reading(doc, result, refs)
    result["screen"]["recurring_quarter"] = expected
    with pytest.raises(ValueError, match="quarterly receipt"):
        reader._market_reading(doc, result, {key: dict(refs[key], subject="another")})
    assert "recurring_quarter" not in reader._market_reading(*preview(monkeypatch, quality(), cited=False))
    unknown = reader._market_reading(*preview(monkeypatch, quality(), prior=None))
    assert "previous_yuan" not in unknown["recurring_quarter"] and unknown["recurring_change"] == "unknown"


@pytest.mark.parametrize("cited", [True, False])
def test_issuer_conflict_is_never_used_to_publish_an_opportunity(monkeypatch, cited):
    for signal, expected in [("opportunity", "silent"), ("risk", "review")]:
        args = preview(monkeypatch, quality(PARENTNETPROFIT=130.51), cited=cited, signal=signal)
        public = reader._market_reading(*args)
        assert public["conflict"] and "recurring_quarter" not in public and "recurring_change" not in public
        assert args[1]["assessment"]["attention"] == expected
    for fields in [dict(SECUCODE="000100.SZ"), dict(UPDATE_DATE=str(DAY)), dict(REPORT_DATE="2024-09-30")]:
        with pytest.raises(ValueError, match="invalid adjusted statement"):
            preview(monkeypatch, quality(**fields))
