"""Point-in-time selection from a broad, possibly incomplete public scan."""
from datetime import date
import json

import pytest
import requests

from trade_compass_agent.evaluation import discovery_contrast as contrast
from trade_compass_agent.evaluation import discovery_repricing as rp
from trade_compass_agent.evaluation import discovery_survey as su
from trade_compass_agent.evaluation import discovery_value as value
from trade_compass_agent.llm.providers import LLMExecutionCancelled

CODE = "000107.SZ"
DAY = date(2026, 1, 8)
DATES = [date(2026, 1, i) for i in (8, 7, 6)]
PERIOD = "2025-12-31"


def quote(day, code=CODE):
    recent = day == DAY
    return dict(SECUCODE=code, TRADE_DATE=str(day), CLOSE_PRICE=11 if recent else 10, CHANGE_RATE=10 if recent else 0,
                PE_TTM=8 if recent else 10, TOTAL_SHARES=1000, BOARD_NAME="保险")


def statement(code=CODE, period=PERIOD, **extra):
    return dict(dict(SECUCODE=code, REPORTDATE=period, NOTICE_DATE="2026-01-07", UPDATE_DATE="2026-01-07",
                     EITIME="2026-01-07", PARENT_NETPROFIT=120), **extra)


def guidance(period=PERIOD, **extra):
    return dict(dict(SECUCODE=CODE, REPORT_DATE=str(period), PREDICT_FINANCE_CODE="004", NOTICE_DATE="2026-01-05",
                     PREDICT_AMT_LOWER=80, PREDICT_AMT_UPPER=100), **extra)


def captured(monkeypatch, reports, ranges):
    monkeypatch.setattr(su, "statements", lambda *args: reports)
    monkeypatch.setattr(su, "ranges", ranges)
    return su.capture(DAY, {CODE}, 3)


def test_same_fiscal_period_last_visible_version_and_missing_are_distinct(monkeypatch):
    rows = [statement(), statement("000007.SZ"), statement(period="2025-09-30")]
    def older_failed(period, day):
        if str(period) < PERIOD:
            raise requests.Timeout("never log the private request")
        return [guidance(), guidance(NOTICE_DATE="2026-01-07", PREDICT_AMT_UPPER=200)]
    scan = captured(monkeypatch, rows, older_failed)
    assert scan.status == "partial" and scan.gaps == {"2025-09-30": "Timeout"}
    assert list(scan.matched) == [CODE] and scan.reports == 2
    r = scan.matched[CODE].model_dump(mode="json")
    assert r["high"] == 100 and su.deviation(r) == 20
    assert su.deviation(dict(r, low=0, high=0)) is None
    assert su.deviation(dict(r, actual=85)) == 0
    assert su.deviation(dict(r, low=-100, high=-50, actual=-110)) == -10
    assert su.summary({CODE: r, "b": dict(r, low=100), "c": dict(r, actual=32)}) == [3, 2, 1, 1, 0]
    assert su.by_board(scan, {"a": {CODE: {}}}, ["a"], {CODE}) == {"a": []}
    assert not captured(monkeypatch, [statement(UPDATE_DATE=str(DAY))], older_failed).matched
    assert not captured(monkeypatch, [statement(EITIME=None)], older_failed).matched
    missing = [guidance(), guidance(NOTICE_DATE="2026-01-06", PREDICT_AMT_UPPER=None)]
    assert not captured(monkeypatch, [statement()], lambda *a: missing).matched
    assert captured(monkeypatch, [], older_failed).status == "observed"
    assert captured(monkeypatch, [statement(), statement()], older_failed).status == "execution_failed"
    def unavailable(*args):
        raise su.Unavailable("not confirmed")
    monkeypatch.setattr(su, "statements", unavailable)
    assert su.capture(DAY, {CODE}, 3).status == "unavailable"


def test_guidance_binding_versions_reject_backfill_and_never_grant_review(monkeypatch):
    scan = captured(monkeypatch, [statement()], lambda *args: [guidance()])
    raw = scan.model_dump(mode="json")
    data = {"本日": quote(DAY), "口径": "", "财务": statement(period="2025-09-30")}
    su.attach(data, dict(release_survey=raw), CODE, DAY)
    assert value.period(data) == date.fromisoformat(PERIOD)
    assert data["财务"]["REPORTDATE"] == "2025-09-30"
    for change in (dict(subject="000005.SZ"), dict(visible=str(DAY)), dict(period="2025-09-27")):
        with pytest.raises(ValueError):
            su.bound_release(dict(raw["matched"][CODE], **change), CODE, DAY)
    base = dict(text=json.dumps(data), id=f"{DAY}/{CODE}", subject=CODE, available=str(DAY))
    receipts = {"a": dict(status="observed", tool="financials", result=dict(rows=[statement()])),
                "b": dict(status="observed", tool="profit_guidance", result=dict(gaps=[],
                           ranges=[[PERIOD, "2026-01-05", 80, 100]])),
                "c": dict(status="unavailable", tool="price_path", result={})}
    result = dict(assessment=dict(signal="opportunity", attention="silent"), evidence=["a"])
    su.settle(base, result, receipts)
    assert not result["screen"]["conflicts"] and result["assessment"]["attention"] == "silent"
    result["assessment"]["attention"] = "review"
    su.settle(base, result, receipts)
    assert result["assessment"]["attention"] == "review"
    receipts["b"]["result"]["ranges"][0][3] = 130
    su.settle(base, result, receipts)
    assert result["screen"]["conflicts"] == ["b"] and result["assessment"]["attention"] == "silent"
    receipts["a"]["result"]["rows"][0]["PARENT_NETPROFIT"] = 130
    su.settle(base, result, receipts)
    assert result["screen"]["conflicts"] == ["a", "b"]


def test_history_freezes_once_binds_terminal_quote_and_rejects_damage(tmp_path, monkeypatch):
    fetched = []
    def load(d):
        fetched.append(d)
        return {CODE: quote(d)}
    monkeypatch.setattr(rp, "_load", load)
    first = rp.capture(DAY, {CODE: quote(DAY)}, 2, tmp_path)
    assert fetched == DATES and first.rows[CODE].values() == [10, -20, 37.5]
    assert first == rp.Window.model_validate_json(first.model_dump_json())
    assert rp.capture(DAY, {CODE: quote(DAY)}, 2, tmp_path) == first and fetched == DATES
    with pytest.raises(ValueError):
        rp.Window.model_validate(dict(first.model_dump(), sources={}))
    damaged = tmp_path/"2026-01-07.json"
    saved = json.loads(damaged.read_text())
    saved["data"][CODE]["TOTAL_SHARES"] *= 3
    damaged.write_text(json.dumps(saved))
    bad = rp.capture(DAY, {CODE: quote(DAY)}, 2, tmp_path)
    assert bad.status == "execution_failed" and not bad.rows and bad.failed == DATES[1] and fetched == DATES


@pytest.mark.parametrize("key,v,reason", [
    ("PE_TTM", -1, "nonpositive_or_missing_multiple"), ("CLOSE_PRICE", 6., "price_basis_changed"),
    ("TOTAL_SHARES", 500, "share_base_changed"), ("BOARD_NAME", "农业", "classification"),
    ("CHANGE_RATE", None, "price_basis_changed"), ("TOTAL_SHARES", 0, "missing_quote_or_shares"),
])
def test_no_false_price_comparison(key, v, reason):
    history = [quote(d) for d in DATES]
    history[1][key] = v
    assert rp.movement(quote(DAY), history) == reason
    assert rp.movement(quote(DAY), [history[0], None]) == "missing_session"
    assert rp.movement(dict(quote(DAY), PE_TTM=9), history) == "quote_version_mismatch"


def test_missing_vs_cancelled_vs_bad_identity(tmp_path, monkeypatch):
    def reject(d):
        raise rp.Unavailable("unconfirmed")
    monkeypatch.setattr(rp, "_load", reject)
    assert rp.capture(DAY, {CODE: quote(DAY)}, 2, tmp_path).status == "unavailable"
    monkeypatch.setattr(rp, "_load", lambda d: {CODE: quote(d, "000123.SZ")})
    assert rp.capture(DAY, {CODE: quote(DAY)}, 2, tmp_path).status == "execution_failed"
    assert not list(tmp_path.iterdir())
    def cancel(d):
        raise LLMExecutionCancelled()
    monkeypatch.setattr(rp, "_load", cancel)
    with pytest.raises(LLMExecutionCancelled):
        rp.capture(DAY, {CODE: quote(DAY)}, 2, tmp_path)


def test_unknown_is_not_a_non_hit_and_old_plans_have_no_new_fields():
    test = dict(group="window_return", bins=2, where={"implied_change": "positive"},
                match={"pe_change": "negative", "guidance_gap": "positive"})
    rows = {k: [1., 2., 15, 2., 10, 20, 0] for k in "abc"}
    extra = {"a": [3, -1, 4, 2], "b": [0, -1, 1, None], "c": [None]*4}
    with pytest.raises(ValueError):
        contrast.Contrast(**test)
    result = contrast.calculate(rows, contrast.SurveyTest(**test), extra)
    assert result["eligible"] == 2 and result["unknown_filter"] == 1
    assert result["groups"][0]["unknown_match"] == 1
    assert result["groups"][1]["codes"] == ["a"]
    with pytest.raises(ValueError):
        contrast.calculate(rows, contrast.SurveyTest(**test), {"a": extra["a"]})
