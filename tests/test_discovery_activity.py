"""Closed-session turnover, dated routing and the local comparison boundary."""
from datetime import date, timedelta

import pytest
import requests

from test_free_data_sources import response
from trade_compass_agent.data.tencent_provider import TencentProvider
from trade_compass_agent.evaluation import discovery_followup as follow, discovery_sources as sources
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.ops.trading_calendar import prev_trading_day

DAY = date(2026, 10, 28)
CODE = "000001.SZ"


def dates(day=DAY):
    days = [day]
    for _ in range(19):
        days.append(prev_trading_day(days[-1]))
    return days[::-1]


def raw(day=DAY):
    return [[str(d), "10", "10", "10.5", "9.5", str(i*100), {}, "1.1", str(i*10)]
            for i, d in enumerate(dates(day), 1)]


def read(monkeypatch, tool="trading_activity", code=CODE, **quote):
    monkeypatch.setattr(sources, "latest_close", lambda: DAY)
    row = dict(CLOSE_PRICE=10, TRADE_DATE=str(DAY)) | quote
    return sources.fetch(code+"/"+tool, {code: dict(today=row, financials=None, notices=[])}, str(DAY), [])


@pytest.mark.parametrize("code, venue", [(CODE, "sz000001"), ("601988.SH", "sh601988"), ("920002.BJ", "bj920002")])
def test_activity_honours_asof_units_and_market_and_cannot_alone_trigger_an_alert(monkeypatch, code, venue):
    prior = prev_trading_day(DAY)
    requests_seen = []

    def get(url, params, **kwargs):
        value = params["param"]
        end = date.fromisoformat(value.split(",")[3])
        assert value == f"{venue},day,,{end},20,"
        requests_seen.append(end)
        return response(dict(code=0, data={venue: dict(day=raw(end))}))

    monkeypatch.setattr(requests, "get", get)
    assert "trading_activity" in sources.catalog()
    for tool, through in [("trading_activity", DAY), ("trading_activity/"+str(prior), prior)]:
        receipt = read(monkeypatch, tool, code)
        assert receipt["status"] == "observed" and receipt["subject"] == code
        result = receipt["result"]
        assert result["through"] == str(through) and result["start"] == str(dates(through)[0])
        assert result["median_amount_yuan"] == 1_050_000
        assert result["sessions"][-1][1:] == [10, 2_000_000]
        assert receipt["digest"] == _hash(result)
        key = code+"/"+tool
        action = dict(tool="research_data", key=key, receipt=receipt, status="observed")
        assert not follow.source_receipts(dict(subject=code, source=key), str(DAY), [action])
    assert requests_seen == [DAY, prior]


def test_invalid_dates_current_alias_and_missing_quote_do_not_issue_requests(monkeypatch):
    def network(*args, **kwargs):
        raise AssertionError("request outside the observation")

    monkeypatch.setattr(requests, "get", network)
    for invalid in ("2026-12-31", "2026-10-04", "2026-10-00", "20261009", str(DAY), "bad/query", ""):
        assert read(monkeypatch, "trading_activity/"+invalid)["status"] == "unavailable"
    assert read(monkeypatch, price_gap="suspended")["status"] == "unavailable"
    with pytest.raises(ValueError):
        TencentProvider().get_bars("000001", through=DAY)
    with pytest.raises(ValueError):
        TencentProvider().get_bars("000001", "5m", adjusted=False, through=DAY)


@pytest.mark.parametrize("problem", ["unbound", "stale", "partial", "future", "unit", "zero", "partial_money",
                                     "adjusted", "transport", "different_close", "missing_trade"])
def test_bad_activity_cannot_count_as_liquidity(monkeypatch, problem):
    rows = raw()
    if problem == "future":
        rows[-1][0] = str(DAY + timedelta(days=1))
    if problem == "partial":
        rows.pop(3)
    if problem == "stale":
        rows = raw(prev_trading_day(DAY))
    if problem == "unit":
        rows[0][-1] = "100000"
    if problem == "zero":
        rows[1][-1] = 0
    if problem == "partial_money":
        rows[0].pop()
    if problem == "missing_trade":
        rows[0][5] = 0
    if problem == "different_close":
        rows[-1][2] = "10.01"

    def get(*args, **kwargs):
        if problem == "transport":
            raise requests.Timeout("upstream")
        name = "sz000002" if problem == "unbound" else "sz000001"
        field = "qfqday" if problem == "adjusted" else "day"
        return response(dict(code=0, data={name: {field: rows}}))
    monkeypatch.setattr(requests, "get", get)
    r = read(monkeypatch)
    assert r["status"] == ("execution_failed" if problem == "transport" else "unavailable")
    assert "median_amount_yuan" not in str(r)


@pytest.mark.parametrize("case", ["old", "changed", "source", "corrupt", "quote", "asof", "duplicate", "gap", "intact"])
def test_private_view_rechecks_activity_against_the_same_close_and_days(monkeypatch, case):
    from trade_compass_agent.evaluation import discovery_activity

    end = prev_trading_day(DAY) if case == "old" else DAY
    tool = "trading_activity/"+str(end) if case == "old" else "trading_activity"
    monkeypatch.setattr(requests, "get", lambda *a, **kw: response(dict(code=0, data={"sz000001": dict(day=raw(end))})))
    r = read(monkeypatch, tool)
    assert r["status"] == "observed"
    quote = dict(SECUCODE=CODE, TRADE_DATE=str(DAY), CLOSE_PRICE=10)
    if case == "changed":
        r["result"]["sessions"][0][0] = str(prev_trading_day(date.fromisoformat(r["result"]["start"])))
        r["digest"] = _hash(r["result"])
    elif case == "corrupt":
        r["result"]["median_amount_yuan"] = 1e9
    elif case == "quote":
        quote["CLOSE_PRICE"] += .01
    elif case == "asof":
        r["as_of"] = str(prev_trading_day(DAY))
    elif case == "gap":
        quote["price_gap"] = "unconfirmed"
    elif case == "source":
        r["source"] = "sample"
    a = dict(tool="research_data", key=CODE+"/"+tool, status="observed", receipt=r)
    report = dict(day=str(DAY), actions=[a, a] if case == "duplicate" else [a])
    view = discovery_activity.current(report, CODE, quote)
    if case == "intact":
        assert view["median_amount_yuan"] == 1_050_000
    else:
        assert view["status"] == ("not_requested" if case == "old" else "unverified")
        assert "median_amount_yuan" not in view


def test_request_cooldown_is_an_execution_failure(monkeypatch):
    import time
    monkeypatch.setattr(TencentProvider, "_cooldown_until", time.monotonic()+30)
    assert read(monkeypatch)["status"] == "execution_failed"
