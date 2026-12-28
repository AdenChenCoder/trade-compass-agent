"""Issuer/date binding, point-in-time comparisons and missingness."""
from datetime import date
import json

import pytest

from trade_compass_agent.evaluation import discovery_expectations as ex
from trade_compass_agent.evaluation import discovery_marginal as am
from trade_compass_agent.evaluation import discovery_online as on
from trade_compass_agent.evaluation import discovery_value as value

CODE = "000001.SZ"
DAY = date(2026, 1, 8)
QUOTE = dict(SECUCODE=CODE, TRADE_DATE=str(DAY), CLOSE_PRICE=11, CHANGE_RATE=0)


def report(org, n, eps, day="2026-01-06"):
    return dict(stockCode=CODE[:6], market="SHENZHEN", orgCode=org, infoCode="AP"+str(n),
                predictThisYearEps=eps, predictNextYearEps=1.3, publishDate=day)


def panel():
    rows = [report("1", 1, 1, "2026-01-05"), report("1", 2, 1.2), report("2", 3, 2)]
    return am.compare(dict(currentYear=2026, hits=3, data=rows), CODE, DAY, date(2026, 1, 1),
                      {"本日": QUOTE, "revisions_enabled": True, "expectations_enabled": True})


def closes():
    rows = [dict(SECUCODE=CODE, TRADE_DATE=f"2026-01-{i:02d}", CLOSE_PRICE=10 if i == 5 else 11,
                 CHANGE_RATE=10 if i == 6 else 0, TOTAL_SHARES=1200) for i in range(8, 4, -1)]
    return ex.price_path(rows, CODE, DAY, QUOTE)["closes"]


def guide(issued, lo, hi, code=CODE, metric="004"):
    return dict(SECUCODE=code, REPORT_DATE="2025-12-31", NOTICE_DATE=issued, PREDICT_AMT_LOWER=lo,
                PREDICT_AMT_UPPER=hi, PREDICT_FINANCE_CODE=metric)


def receipt(tool, data):
    return dict(subject=CODE, as_of=str(DAY), status="observed", tool=tool, result=data, digest=ex._hash(data))


def test_same_institution_fiscal_period_and_market_reaction():
    sample = panel()
    assert sample["current"]["median_eps"] == 1.6
    assert sample["median_eps"] == 1.3
    packet = dict(day=str(DAY), subject=CODE, disclosures={})
    for r in [receipt("analyst_eps", sample), receipt("price_path", {"closes": closes()})]:
        key = f"{DAY}/{CODE}/online/{r['tool']}"
        packet["disclosures"][key] = dict(available=str(DAY), text=json.dumps(r))
    ex.configure(packet)
    comp = packet["expectations"]
    row, later = comp["fiscal_revisions"]
    assert row["paired"] == row["up"] == 1 and later["up"] == 0
    case = row["positive_pair_scenario"]
    assert case["old_eps"] == 1 and case["new_eps"] == 1.2
    assert case["eps_change_pct"] == pytest.approx(20)
    assert case["multiple_change_pct"] == pytest.approx(100*(11/12-1))
    assert comp["price_windows"]["2026-01-06"]["after_pct"] == 0
    assert comp["price_windows"]["2026-01-06"]["window_pct"] == pytest.approx(10)
    packet["disclosures"][key]["text"] = json.dumps(dict(r, subject="000009.SZ"))
    with pytest.raises(ValueError, match="mismatched"):
        ex.configure(packet)
    packet["disclosures"][key]["text"] = json.dumps(dict(r, digest="bad"))
    with pytest.raises(ValueError, match="mismatched"):
        ex.configure(packet)


def test_conflicting_estimates_not_averaged_or_used_for_revision():
    rows = [report("1", 1, 1), report("1", 2, 2), report("1", 3, 4, "2026-01-05")]
    x = ex.fiscal_sample(rows, 2026, 12)
    assert x["conflicts"] == ["1"] and not x["sample"] and not x["revisions"]["pairs"]
    assert not x["price_to_median_eps"]
    with pytest.raises(ValueError):
        ex.fiscal_sample([report("1", 1, "Infinity")], 2026, 10)
    assert ex.fiscal_sample([report("1", 1, -1)], 2026, 10)["price_to_median_eps"] is None


@pytest.mark.parametrize("reason", ["price_basis_changed", "missing_session", "share_base_changed", "insufficient_price_history"])
def test_response_rejects_incomparable_history(reason):
    series = closes()
    if reason == "price_basis_changed":
        series[-2][2] = -2
    elif reason == "missing_session":
        series.pop(1)
    elif reason == "share_base_changed":
        series[1][3] = 1800
    else:
        series.pop()
    assert ex.response(series, "2026-01-06", DAY) == {"gap": reason}


@pytest.mark.parametrize("actual,distance", [(110, 0), (98, -2), (150, 30)])
def test_earlier_comparable_guidance_and_no_latest_flag_lookahead(actual, distance):
    rows = [guide("2026-01-05", 100, 120), guide("2026-01-04", 10, 11), guide("2026-01-07", 3, 5),
            guide("2026-01-06", 2, 4, metric="005"), guide("2026-01-08", 1, 2)]
    data = ex.guidance(rows, CODE, DAY, True)
    assert data["partial"] and len(data["ranges"]) == 3
    report = dict(REPORTDATE="2025-12-31", NOTICE_DATE="2026-01-07", EITIME="2026-01-06",
                  UPDATE_DATE="2026-01-07", PARENT_NETPROFIT=actual)
    tools = {"a": receipt("profit_guidance", data), "b": receipt("financials", dict(rows=[report]))}
    comp = ex.bridge(tools, DAY)
    result, = comp["guidance_vs_report"]
    assert result["outside_range_yuan"] == distance and result["guidance"] == "2026-01-05"
    assert value.facts(tools["a"])["guidance/2025-12-31/2026-01-05"] == [100, 120]
    tools["a"] = receipt("profit_guidance", ex.guidance(rows+[guide("2026-01-06", 100, None)], CODE, DAY, True))
    assert ex.bridge(tools, DAY)["guidance_vs_report"][0]["gap"] == "ambiguous_later_guidance"
    report["REPORTDATE"] = "2025-09-30"
    assert ex.bridge(tools, DAY)["guidance_vs_report"] == []
    with pytest.raises(ValueError, match="unbound"):
        ex.guidance([guide("2026-01-04", 100, 110, "000002.SZ")], CODE, DAY, False)


def test_issuer_report_index_bound_and_late_data_excluded(monkeypatch):
    row = dict(art_code="AN"+"1"*18, codes=[dict(stock_code="000001")], eiTime="2026-01-05",
               notice_date="2026-01-06", title="年度业绩预告", columns=[dict(column_code="001002004001")])
    other = dict(row, art_code="AN"+"2"*18, eiTime="2026-01-09")
    monkeypatch.setattr(ex, "announcement_page", lambda *a, **kw: dict(total_hits=2, list=[row, other]))
    data = {"本日": QUOTE, "公告ID标题入库时间节选": [], "expectations_enabled": True}
    assert "report_index" not in on.offers(data)
    result = on.fetch(CODE, DAY, "report_index", data, comparisons=True)
    assert result["result"]["partial"] and result["result"]["articles"] == [[row["art_code"], row["title"], row["eiTime"]]]
    row["codes"] = [dict(stock_code="000003")]
    assert on.fetch(CODE, DAY, "report_index", data, comparisons=True)["status"] == "execution_failed"
    with pytest.raises(ValueError):
        on.fetch(CODE, DAY, "price_path", dict(data, expectations_enabled=False), comparisons=True)


def test_cash_spending_keeps_investments_separate_and_never_fills_missing(monkeypatch):
    from types import SimpleNamespace as NS
    from trade_compass_agent.evaluation import discovery_methods as methods

    def row(year, net, paid, acquisition):
        return dict(SECUCODE=CODE, REPORT_DATE=f"{year}-09-30", NOTICE_DATE=f"{year}-10-20",
                    UPDATE_DATE=f"{year}-10-22", NETCASH_OPERATE=net, CONSTRUCT_LONG_ASSET=paid,
                    NETCASH_INVEST=-52, OBTAIN_SUBSIDIARY_OTHER=acquisition)

    rows = [row(2025, 121.03, 19.4, 80), row(2024, 32.31, 7.02, None)]
    data = {"本日": QUOTE, "公告ID标题入库时间节选": [], "expectations_enabled": True}
    assert "cash_yoy" not in on.offers(data, comparisons=True)
    data["财务"] = dict(SECUCODE=CODE, REPORTDATE="2025-09-30")
    assert "cash_yoy" not in on.offers(dict(data, expectations_enabled=False), comparisons=True)
    assert "cash_yoy" in on.offers(data, comparisons=True)
    calls = []
    monkeypatch.setattr(on, "_load", lambda *args: calls.append(args) or rows)
    r = on.fetch(CODE, DAY, "cash_yoy", data, comparisons=True)
    assert calls == [(CODE, date(2025, 9, 30), "cash_yoy")]
    assert r["status"] == "observed" and r["source"] == "RPT_F10_FINANCE_GCASHFLOW"
    assert r["result"]["operating_less_purchases_yuan"] == dict(current=101.63, prior=25.29, change=76.34)
    assert "OBTAIN_SUBSIDIARY_OTHER" in r["result"]["missing"]
    assert "OBTAIN_SUBSIDIARY_OTHER" not in r["result"]["changes"]
    assert value.facts(r)["2025-09-30/NETCASH_OPERATE_PK"] == 121.03
    assert value.keys("cash_yoy", "NETCASH_INVEST", date(2025, 9, 30)) == value.keys(
        "quality_yoy", "NETCASH_INVEST_PK", date(2025, 9, 30))
    fact = NS(period="2025-09-30", field="CONSTRUCT_LONG_ASSET", value=19.4)
    assert methods.supports(NS(fact=fact), r)
    fact.value = 101.63
    assert not methods.supports(NS(fact=fact), r)
    rows[1]["CONSTRUCT_LONG_ASSET"] = None
    assert "operating_less_purchases_yuan" not in on.fetch(CODE, DAY, "cash_yoy", data, comparisons=True)["result"]
    rows[0]["UPDATE_DATE"] = str(DAY)
    assert on.fetch(CODE, DAY, "cash_yoy", data, comparisons=True)["status"] == "unavailable"
    rows[0]["SECUCODE"] = "000002.SZ"
    assert on.fetch(CODE, DAY, "cash_yoy", data, comparisons=True)["status"] == "execution_failed"


def test_revision_wave_requires_prior_share_basis_and_current_is_not_next_year():
    data = [report("1", 1, 1, "2026-01-05"), report("1", 2, 1.2, "2026-01-07")]
    for row in data:
        row["predictNextYearEps"] = None
    args = (dict(currentYear=2026, hits=2, data=data), CODE, DAY, date(2026, 1, 1))
    assert am.compare(*args, {"本日": QUOTE}) == {"gap": "no_next_year_eps"}
    current = am.compare(*args, {"本日": QUOTE, "expectations_enabled": True})
    assert current["next_year_gap"] and current["current"]["sample"][0][-1] == 1.2 and not current["sample"]
    series = closes()
    rows = {"a": receipt("analyst_eps", current), "b": receipt("price_path", {"closes": series})}
    assert ex.bridge(rows, DAY)["fiscal_revisions"][0]["positive_pair_scenario"]["new_eps"] == 1.2
    series[-1][-1] *= 2
    x, = ex.bridge(rows, DAY)["fiscal_revisions"]
    assert x["scenario_gap"] == "share_base_changed" and "positive_pair_scenario" not in x
    series.pop()
    assert ex.bridge(rows, DAY)["fiscal_revisions"][0]["scenario_gap"] == "insufficient_revision_history"
    from types import SimpleNamespace
    from trade_compass_agent.evaluation.discovery_gap import assess
    answer = SimpleNamespace(evidence=["a"], signal="opportunity", expectation=SimpleNamespace(verdict="underpriced"))
    result = dict(attention="review")
    assess(answer, result, rows)
    assert result["attention"] == "silent" and not result["anchors"]
