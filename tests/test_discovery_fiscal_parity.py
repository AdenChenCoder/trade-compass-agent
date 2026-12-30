"""A fiscal-year EPS comparison is a scenario, not rolling growth or a trade signal."""
from datetime import date, timedelta
import json
from types import SimpleNamespace

import pytest

from test_discovery_portfolio import write_ledger
from test_discovery_settings import at, change, client, cycle, daily, mock_research, setup, worker
from trade_compass_agent.bots.discovery_forecasts import fiscal_parity
from trade_compass_agent.bots.runtime import BotSupervisor
from trade_compass_agent.evaluation import discovery_marginal, discovery_sources
from trade_compass_agent.evaluation.agent_research import _hash

A, B = "000001.SZ", "000003.SZ"
DAY = date(2026, 1, 6)


def quote(code, price=10):
    return dict(SECUCODE=code, CLOSE_PRICE=price, TRADE_DATE=str(DAY)+" 00:00:00")


def forecast(row, sample):
    code = row["SECUCODE"]
    # Out of order, with unrelated current-year values.
    rows = [dict(stockCode=code[:6], market="SHENZHEN", orgCode=str(org),
                 infoCode=f"AP{code[:6]}{i}", predictNextYearEps=eps, predictThisYearEps=300,
                 publishDate=str(DAY-timedelta(days=i+1)))
            for i, (org, eps) in enumerate(sample)]
    result = discovery_marginal.compare(dict(currentYear=DAY.year, hits=len(rows), data=rows),
                                        code, DAY, DAY.replace(day=1), {"本日": row, "expectations_enabled": True})
    return dict(subject=code, tool="analyst_eps", status="observed", as_of=str(DAY),
                result=result, digest=_hash(result))


def test_public_comparison_in_the_desktop_api_keeps_forecast_and_cost_assumptions_separate(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    write_ledger(cfg.data_dir, "000001")
    at(monkeypatch, DAY)
    web = client(monkeypatch, cfg)
    path = f"/bots/{args.bot_id}/discovery/comparisons"
    request = dict(day=str(DAY), expected_revision=1)

    def fetch(key, data, day, records):
        code, tool = key.split("/")
        if tool == "analyst_eps":
            return forecast(dict(data[code]["today"], SECUCODE=code), [(2, 4), (1, 2), (9, 8)] if code == A else [(1, 2), (2, 8), (8, 1)])
        result = dict(revenue=123)
        return dict(subject=code, tool=tool, status="observed", as_of=day, result=result, digest=_hash(result))

    def compare(execute):
        def use(name, **kw):
            return json.loads(execute(SimpleNamespace(name=name, arguments=json.dumps(kw))))
        note = dict(benchmark=A, candidate=B, mechanism="存货周转", judgment="缺乏同口径增长依据",
                    invalidate="需求反转", benchmark_key=A+"/quality", candidate_key=B+"/financials")
        for key in (B+"/analyst_eps", note["benchmark_key"], A+"/analyst_eps", note["candidate_key"]):
            assert use("research_data", key=key)["status"] == "observed"
        assert use("record_comparison", note=json.dumps(note))["status"] == "staged"

    monkeypatch.setattr(discovery_sources, "fetch", fetch)
    calls = mock_research(monkeypatch, compare)
    ledger = daily.accounts(svc, args.bot_id)["ledger"]
    daily.configure(svc, cfg, args.bot_id, change(account_id="scope1", share_position_symbols=True, ledger=ledger))
    supervisor = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        cycle(supervisor)
    finally:
        supervisor.stop()
    original = worker.history(svc, args.bot_id)
    for cost in [None, 0, 25.5]:
        response = web.post(path, json=dict(request, cost_bps=cost))
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert "scope1" not in response.text and "quantity" not in response.text
        pair, = response.json()["comparisons"]
        assert pair["research_stress"]["status"] == "missing_assumption"
        view = pair["fiscal_parity"]
        local = worker.portfolio_history(svc, args.bot_id, "scope1", cost_bps=cost)
        assert local["advantage"] == "unverified" and local["native_comparisons"][0]["fiscal_parity"] == view
        assert view["status"] == "observed" and view["fiscal_year"] == DAY.year+1
        assert view["cost_bps"] == cost and view["overlap"] == 2
        assert view["held"]["close"] == view["peer"]["close"] == 10
        assert view["held"]["sample"][0]["id"] == "AP0000011"
        assert view["peer"]["sample"][0]["id"] == "AP0000030"
        retained = 1-(cost or 0)/10000
        for name, held, peer in (("separate", 4, 2), ("common", 3, 5)):
            scenario = view[name]
            assert (scenario["held_eps"], scenario["peer_eps"]) == (held, peer)
            multiple = scenario["required_exit_pe_ratio"]
            assert retained * peer * multiple == pytest.approx(held)
    assert worker.history(svc, args.bot_id) == original and len(calls) == 1
    write_ledger(cfg.data_dir, "000001", "000002")
    assert web.post(path, json=request).status_code == 403 and len(calls) == 1


def actions(left=((1, 2), (2, 4)), right=((2, 6), (3, 9))):
    quotes = [quote(A, 35), quote(B, 70)]
    receipts = [forecast(row, sample) for row, sample in zip(quotes, [left, right], strict=True)]
    records = [dict(tool="research_data", key=r["subject"]+"/analyst_eps", status="observed",
                    receipt=r) for r in receipts]
    return dict(day=str(DAY), actions=records), quotes


def test_same_forecast_year_swapping_both_sides_and_no_overlap():
    report, quotes = actions(right=[(11, 3), (13, 9)])
    view = fiscal_parity(report, (A, B), quotes, None)
    assert view["separate"]["required_exit_pe_ratio"] == 1
    assert view["common"] is None and not view["overlap"]
    report, quotes = actions()
    report["actions"].reverse()
    original = fiscal_parity(report, (A, B), quotes, 0)
    reverse = fiscal_parity(report, (B, A), quotes[::-1], 0)
    for k in ("separate", "common"):
        assert original[k]["required_exit_pe_ratio"] * reverse[k]["required_exit_pe_ratio"] == pytest.approx(1)
    assert original["overlap"] == 1 and original["common"]["required_exit_pe_ratio"] == pytest.approx(4/3)
    assert original["separate"]["required_exit_pe_ratio"] == pytest.approx(.8)


def test_same_day_overlapping_and_partial_samples_cannot_hide_a_negative_median():
    report, quotes = actions(left=[(2, -5), (9, 1), (7, 2)])
    first = report["actions"][0]["receipt"]
    first["result"]["partial"] = True
    first["digest"] = _hash(first["result"])
    view = fiscal_parity(report, (A, B), quotes, 0)
    assert view["held"]["partial"] and not view["peer"]["partial"]
    assert view["separate"]["required_exit_pe_ratio"] > 0 and view["common"]["status"] == "nonpositive"
    assert "required_exit_pe_ratio" not in view["common"]


@pytest.mark.parametrize("problem", ["stale", "foreign", "mismatch", "hash", "duplicate", "as_of", "wrong_window",
                                     "quote", "conflict", "same_publication", "year", "summary", "boolean",
                                     "reused", "price", "bad_date", "extra", "missing_partial", "unsafe_id"])
def test_unverifiable_sources_never_give_a_new_hurdle(problem):
    report, quotes = actions()
    first, other = report["actions"]
    receipt = first["receipt"]
    sample = receipt["result"]["sample"]
    if problem == "stale":
        receipt["as_of"] = "2026-01-05"
    elif problem == "foreign":
        receipt["subject"] = B
    elif problem == "mismatch":
        receipt["tool"] = "financials"
    elif problem == "duplicate":
        sample[1][0] = sample[0][0]
    elif problem == "as_of":
        sample[0][1] = str(DAY)
    elif problem == "wrong_window":
        sample[0][1] = "2025-12-31"
    elif problem == "bad_date":
        sample[0][1] = "2026-01-00"
    elif problem == "quote":
        quotes[0]["TRADE_DATE"] = "2026-01-07"
    elif problem == "conflict":
        report["actions"].append(first)
    elif problem == "same_publication":
        sample[1][2] = other["receipt"]["result"]["sample"][0][2]
    elif problem == "year":
        receipt["result"]["fiscal_year"] -= 1
    elif problem == "summary":
        receipt["result"]["median_eps"] = 2
    elif problem == "boolean":
        sample[0][3] = True
    elif problem == "reused":
        receipt["origin"] = "2026-01-05"
    elif problem == "price":
        quotes[0]["CLOSE_PRICE"] *= 2
    elif problem == "extra":
        sample[0].append(5)
    elif problem == "missing_partial":
        del receipt["result"]["partial"]
    elif problem == "unsafe_id":
        sample[0][2] = "AP1?unverified"
    receipt["digest"] = "x" if problem == "hash" else _hash(receipt["result"])
    view = fiscal_parity(report, (A, B), quotes, None)
    assert view["status"] in ("incomplete", "unverified")
    assert "required_exit_pe_ratio" not in str(view) and "sample" not in str(view)


def test_missing_quote_failed_and_missing_forecasts_are_distinct():
    report, quotes = actions()
    report["actions"][0]["status"] = "execution_failed"
    report["actions"][1]["status"] = "unavailable"
    assert fiscal_parity(report, (A, B), quotes, 0) == dict(
        status="incomplete", held="execution_failed", peer="unavailable")
    report["actions"].pop()
    assert fiscal_parity(report, (A, B), quotes, 0)["peer"] == "not_requested"
    report["actions"].clear()
    assert fiscal_parity(report, (A, B), quotes, 0) is None
    report, quotes = actions()
    quotes[1]["price_gap"] = "suspended"
    assert fiscal_parity(report, (A, B), quotes, 0)["peer"] == "unavailable_quote"
