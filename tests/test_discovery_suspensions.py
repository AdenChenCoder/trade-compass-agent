"""The daily valuation table may carry a non-trading close across a full-day halt."""
from copy import deepcopy
from datetime import date
import json
import requests

import pytest

from test_discovery_inventory import feed
from trade_compass_agent.evaluation import discovery_native as native, discovery_market as market
from trade_compass_agent.evaluation import discovery_followup as follow, discovery_suspensions as halts
from trade_compass_agent.evaluation import discovery_sources as sources

DAY = date(2026, 1, 8)
A, B, C, D, E = (f"{i:06}.SZ" for i in range(1, 6))


def event(code, first="2026-01-06 09:30:00", last="2026-01-08 15:00:00"):
    return dict(SECUCODE=code, SECURITY_CODE=code[:6], SUSPEND_START_DATE=first[:10]+" 00:00:00",
                SUSPEND_START_TIME=first, SUSPEND_END_TIME=last)


def test_directory_checks_identity_and_frozen_day_without_carrying_future_dates(monkeypatch):
    def load(url, *, params, **kwargs):
        assert "SUSPEND_START_DATE<='2026-01-08'" in params['filter']
        assert A not in str(params) and "PREDICT_RESUME_DATE" not in str(params)
        return requests_response(items)
    monkeypatch.setattr(halts, "rate_limit_domain", lambda *_: None)
    monkeypatch.setattr(halts.requests, "get", load)
    quotes = {code: dict(CHANGE_RATE=0) for code in [A, B, C, D, E, "920100.BJ", "600111.SH"]}
    items = [event("920100.BJ"), event(A, last="2026-04-09 15:00:00"), event("200016.SZ"),
             event(B, first="2026-01-08 10:01:00", last="2026-01-08 10:11:00"),
             event(C, last="2026-01-08 09:30:00"), event(D, first="2026-01-12 09:30:00"),
             event("600111.SH"), event(E, last=None)]
    summary = halts.check(DAY, quotes)
    assert summary == dict(day=str(DAY), status="observed", suspended=3, unconfirmed=1)
    assert all(quotes[k]["price_gap"] == "suspended" for k in (A, "920100.BJ", "600111.SH"))
    assert quotes[E]["price_gap"] == "unconfirmed"
    assert all(quotes[k] == dict(CHANGE_RATE=0) for k in (B, C, D))
    assert "2026-04" not in str((summary, quotes)) and "2026-01-12" not in str((summary, quotes))


def requests_response(rows, count=None):
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(dict(result=dict(count=len(rows) if count is None else count, data=rows))).encode()
    return response


@pytest.mark.parametrize("mode", ["broken", "duplicate", "empty", "wrong_code", "date", "exchange", "incomplete", "timeout"])
def test_bad_coverage_cannot_turn_a_flat_quote_into_a_confirmed_return(monkeypatch, mode):
    def load(*a, **kw):
        if mode == "timeout":
            raise requests.Timeout("do not retain")
        row = event(A)
        if mode == "wrong_code":
            row["SECURITY_CODE"] = "000002"
        if mode == "exchange":
            row["SECUCODE"] = A[:6]+".SH"
        if mode == "date":
            row["SUSPEND_START_DATE"] = "invalid"
        if mode == "broken":
            row.pop("SUSPEND_END_TIME")
        if mode == "empty":
            return requests_response([])
        return requests_response([row]*2 if mode == "duplicate" else [row], count=2 if mode=="incomplete" else None)
    monkeypatch.setattr(halts, "rate_limit_domain", lambda *_: None)
    monkeypatch.setattr(halts.requests, "get", load)
    quotes = {A: dict(CHANGE_RATE=0), B: dict(CHANGE_RATE=2)}
    s = halts.check(DAY, quotes)
    assert s["status"] == ("observed" if mode == "empty" else "execution_failed" if mode == "timeout" else "unavailable")
    assert "do not retain" not in str(s)
    assert quotes[A].get("price_gap") == (None if mode=="empty" else "unconfirmed")
    assert "price_gap" not in quotes[B]


def test_suspended_prices_do_not_wake_or_reprice_but_date_and_announcement_review_continue(tmp_path, monkeypatch):
    monkeypatch.setattr(halts, "_listing", lambda day: [event(A), event(C)])
    frames, digests = [], []
    for d in [date(2026, 1, 7), DAY]:
        item = feed(7)(d, date(2025, 9, 30))
        item["market"][A]["CHANGE_RATE"] = item["market"][B]["CHANGE_RATE"] = 0
        if d == DAY:
            item["suspension_check"] = halts.check(d, item["market"])
        digests.append(native._hash(item))
        (tmp_path / f"{d}.json").write_text(json.dumps(dict(data=item, digest=digests[-1])))
        frames.append(item)
    packet = dict(day=str(DAY), market=dict(before="2026-01-07", current_inventory=True, receipts=digests),
                  summaries=["行业"])
    meta = {}
    data = native.snapshot(tmp_path, packet, dict(receipts=digests), metadata=meta)
    assert meta["suspension_check"]["unconfirmed"] == 1
    assert data[A]["today"]["price_gap"] == "suspended"
    assert all(data[A]["today"][k] is None for k in ("CHANGE_RATE", "CLOSE_PRICE", "PE_TTM", "PB_MRQ"))
    assert data[B]["today"]["CHANGE_RATE"] == 0
    assert data[C]["today"]["price_gap"] == "unconfirmed"  # non-zero quote conflicts with full suspension
    assert data[A]["previous"]["CLOSE_PRICE"] == 10 and frames[1]["market"][A]["CLOSE_PRICE"] == 10
    for tool in ("price_path", "valuation"):
        assert sources.fetch(A+"/"+tool, data, str(DAY), []) == dict(status="unavailable", gap="suspended")
    assert market.groups(*frames)["行业"][A][1:4] == [None, None, None]
    assert market.overview(market.groups(*frames), {})["行业"][7] == 5
    original = deepcopy(data)
    notes = [dict(subject=code, day="2026-01-07", above=9, below=None, revisit=str(DAY), action="watch")
             for code in [A, B]]
    rows = follow.context({"2026-01-07": dict(decisions=notes)}, data, str(DAY))
    assert rows[0]["close"] is None and rows[0]["due"] == ["date"]
    assert rows[1]["due"] == ["date", "above"]
    assert data == original
    notice = "AN202601080000123456"
    data[A]["notices"] = [[notice, "经营情况", str(DAY)]]
    baseline = {A: dict(original[A], notices=[])}
    rows = follow.context({"2026-01-07": dict(decisions=notes, review_inputs=baseline)}, data, str(DAY))
    assert rows[0]["close"] is None and rows[0]["due"] == ["announcement", "date"]
    assert rows[0]["changes"] == {A: {"notices": [notice]}}


@pytest.mark.parametrize("next_year", [None, 1.3])
def test_forecasts_remain_available_when_the_close_cannot_be_used(next_year):
    from trade_compass_agent.evaluation import discovery_marginal as pricing

    row = dict(stockCode=A[:6], market="SHENZHEN", orgCode="15", infoCode="AP100",
               predictThisYearEps=1.1, predictNextYearEps=next_year, publishDate="2026-01-02")
    quote = dict(SECUCODE=A, CLOSE_PRICE=None, price_gap="suspended")
    result = pricing.compare(dict(hits=1, currentYear=2026, data=[row]), A, DAY, date(2026, 1, 1),
                             {"本日": quote, "expectations_enabled": True})
    assert result["current"]["median_eps"] == 1.1 and result["current"]["price_to_median_eps"] is None
    if next_year:
        assert result["median_eps"] == 1.3 and result["price_to_median_eps"] is None
    else:
        assert result["next_year_gap"] == "no_next_year_eps"


def test_entire_group_unpriced_remains_researchable_and_reproducible(tmp_path, monkeypatch):
    from test_discovery_inventory import study, replay
    from trade_compass_agent.evaluation.discovery_gap import contrast

    def suspended(day, period, **kw):
        frame = feed(6)(day, period, **kw)
        for row in frame["market"].values():
            row.update(CHANGE_RATE=0, price_gap="suspended")
        frame["suspension_check"] = dict(status="observed", day=str(day), suspended=6, unconfirmed=0)
        return frame

    report, visible, root = study(tmp_path, monkeypatch, suspended)
    assert report["suspension_check"]["suspended"] == 6
    assert len(visible) == 4 and all(v["today"]["CLOSE_PRICE"] is None for v in visible.values())
    assert len(replay(root, report)) == 6
    assert contrast({A: [None, 0, 1, 1, 3, 4], B: [1, None, 2, 2, 3, 4]}) == [0, 0, 0]


def test_managed_first_and_gap_baselines_check_once_and_never_rewrite_legacy_receipts(tmp_path, monkeypatch):
    from test_discovery_notice_window import FRI, MON, TUE, data
    from test_discovery_settings import BotSupervisor, at, change, cycle, daily, mock_research, setup
    from trade_compass_agent.evaluation import discovery_shadow as shadow

    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, FRI)
    daily.configure(svc, cfg, args.bot_id, change())
    capture = shadow.capture
    mock_research(monkeypatch)
    monkeypatch.setattr(shadow, "capture", capture)
    now = [FRI]
    data(monkeypatch, now)
    report = shadow._report
    calls = []

    def quoted(key, day, **kwargs):
        result = report(key, day, **kwargs)
        if key == shadow.MARKET:
            result[A]["CHANGE_RATE"] = 0
        return result

    def listing(day):
        calls.append(day)
        return [event(A, last="2026-01-12 15:00:00")]

    monkeypatch.setattr(shadow, "_report", quoted)
    monkeypatch.setattr(halts, "_listing", listing)
    for day in (FRI, FRI, TUE, TUE):
        now[0] = day
        at(monkeypatch, day)
        sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            cycle(sup)
        finally:
            sup.stop()
    assert calls == [DAY, FRI, MON, TUE]
    folder = svc.data_dir / "discovery" / args.bot_id
    for day in (DAY, FRI, MON, TUE):
        frame = json.loads((folder / f"{day}.json").read_text())["data"]
        assert frame["market"][A].get("price_gap") == (None if day == TUE else "suspended")
    legacy = tmp_path / "legacy"
    period = date(2025, 9, 30)
    first = shadow.freeze(legacy, DAY, period)
    assert "suspension_check" not in first and "price_gap" not in first["market"][A]
    assert shadow.freeze(legacy, DAY, period, daily_baseline=True) == first
    assert calls == [DAY, FRI, MON, TUE]
