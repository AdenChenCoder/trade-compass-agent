"""An implied multiple is a sensitivity, never an inferred return or a fresh forecast."""
from copy import deepcopy
import json

import pytest

from test_discovery_guidance import CODE, DAY, packet_for
from test_discovery_expectations import panel, receipt
from trade_compass_agent.bots.discovery_review import _market_reading
from trade_compass_agent.evaluation import discovery_expectations as ex
from trade_compass_agent.evaluation import discovery_pressure as pressure


def observation():
    data = panel()
    data["partial"] = True
    data["current"]["sample"] = [
        ["3", "2026-01-07", "AP3", -3], ["1", "2026-01-02", "AP1", 0],
        ["2", "2026-01-05", "AP2", 1], ["4", "2026-01-06", "AP4", 2]]
    data["current"]["conflicts"] = ["5"]
    return data


def test_each_fiscal_year_and_publication_window_are_separate():
    event = dict(issued="2026-01-05", visible="2026-01-06", period="2025-12-31")
    inputs = dict(financials=dict(rolling=event), analyst_eps=observation())
    (case,) = pressure.checks(inputs, {}, DAY)
    assert case["break_even"] is None and case["truncated"] and not case["partial"]
    assert case["estimates"] == [
        dict(year=2026, earlier=1, overlap=2, later=1, conflicts=1),
        dict(year=2027, earlier=0, overlap=2, later=0, conflicts=0)]
    inputs["analyst_eps"]["current"]["sample"].reverse()
    assert pressure.checks(inputs, {}, DAY) == [case]
    event["visible"] = event["issued"]
    latest = pressure.checks(inputs, {}, DAY)[0]
    assert latest["estimates"][0] == dict(year=2026, earlier=1, overlap=1, later=2, conflicts=1)
    assert not pressure.checks(dict(financials=inputs["financials"]), {}, DAY)
    assert not pressure.checks(dict(analyst_eps=observation()), {}, DAY)


@pytest.mark.parametrize("damage", ["future", "same", "org", "start", "end", "year", "eps"])
def test_ambiguous_samples_are_not_promoted_even_if_the_numbers_sound_plausible(damage):
    event = dict(issued="2026-01-05", visible="2026-01-06", period="2025-12-31")
    x = observation()
    if damage == "future":
        x["sample"][0][1] = str(DAY)
    elif damage == "same":
        x["sample"].append(x["sample"][0])
    elif damage == "org":
        x["current"]["conflicts"] = ["2"]
    elif damage == "start":
        event["issued"] = "2026-01-07"
    elif damage == "end":
        event["visible"] = str(DAY)
    elif damage == "year":
        x["current"]["fiscal_year"] += 1
    else:
        x["current"]["sample"][-1][-1] = True
    with pytest.raises(ValueError):
        pressure.checks(dict(financials=dict(rolling=event), analyst_eps=x), {}, DAY)


def test_rounding_is_conservative_and_one_session_does_not_create_a_second_basis():
    data = dict(market_cap_yuan=1200, carry_yuan=20, low=81, high=99, step_yuan=1, observations=1,
                prior_close=dict(pe=10), prior_median=dict(pe=10))
    r = pressure.break_even(data)
    assert r == dict(low_pe=10, high_pe=12, changes={"prior_close": dict(pe=10, low_pct=0, high_pct=20)})
    assert pressure.break_even(dict(data, carry_yuan=-80)) is None
    assert pressure.break_even(dict(data, trailing_yuan=-10)) is None
    assert pressure.break_even(dict(gap="share_base_changed")) is None
    assert pressure.break_even(dict(data, trailing_yuan=150))["changes"]["prior_close"]["high_pct"] == -20
    for patch in [dict(low=101), dict(prior_close=dict(pe=0)), dict(step_yuan=-1),
                  dict(market_cap_yuan=float("inf"))]:
        with pytest.raises(ValueError):
            pressure.break_even(dict(data, **patch))


def test_model_input_and_owner_view_rebuild_from_the_same_cited_sources(monkeypatch):
    p, view = packet_for(monkeypatch)
    old = deepcopy(p["expectations"])
    assert "pricing_tests" not in old
    docs = p["disclosures"]
    data = receipt("analyst_eps", observation())
    data["subject"] = CODE
    key = f"{DAY}/{CODE}/online/analyst_eps"
    docs[key] = dict(available=str(DAY), id=key, subject=CODE, text=json.dumps(data))
    ex.configure(p, test_price_basis=True)
    estimates = p["expectations"]
    record = dict(expectations=estimates, evidence=list(reversed(docs)))
    def read(result):
        return _market_reading(view, result, docs, test_price_basis=True)

    actual, predicted = estimates["pricing_tests"]
    assert actual["source"] == "report" and predicted["source"] == "guidance"
    assert actual["break_even"]["low_pe"] == pytest.approx(1100/130)
    assert predicted["break_even"]["low_pe"] == pytest.approx(1100/132)
    changes = predicted["break_even"]["changes"]
    assert changes["prior_close"]["high_pct"] < 0 < changes["prior_median"]["low_pct"]
    assert read(record)["pricing_tests"] == [actual, predicted]
    assert predicted["estimates"][0]["overlap"] == 1
    for damage in ("amount", "time", "missing", "uncited", "omitted"):
        bad = deepcopy(record)
        if damage == "amount":
            bad["expectations"]["pricing_tests"][1]["break_even"]["high_pe"] *= 2
        elif damage == "time":
            bad["expectations"]["pricing_tests"][0]["estimates"][0]["later"] = 10
        elif damage == "missing":
            del bad["expectations"]["pricing_tests"]
        elif damage == "uncited":
            bad["evidence"].remove(key)
        else:
            bad["expectations"]["sources"].remove(key)
        with pytest.raises(ValueError):
            read(bad)
    with pytest.raises(ValueError):
        _market_reading(view, record, docs)
    # A legitimate decision can leave the estimates out, retaining the profit-based comparison.
    docs.pop(key)
    ex.configure(p, test_price_basis=True)
    item = read(dict(expectations=p["expectations"], evidence=list(docs)))
    assert not any(c["estimates"] for c in item["pricing_tests"])
    assert item["pricing_tests"][1]["break_even"] == predicted["break_even"]
    ex.configure(p)
    assert p["expectations"] == old
