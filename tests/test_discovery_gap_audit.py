from copy import deepcopy
from datetime import date, timedelta
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("audit", Path(__file__).parents[1]/"scripts/discovery_gap_audit.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_fixed_universe_missingness_and_non_mutating_feedback():
    days = [str(date(2026, 1, 1)+timedelta(days=i)) for i in range(21)]
    members = list("abcdefg")
    f = dict(subject="a", after=days[0], sessions=20, due=20, state="pending", factors=dict.fromkeys(members, 1.),
             qualified=True, method="event", probability=.8, regime="up", verdict="underpriced")
    state = dict(gap_mode=True, index=0, topics={}, frontier=dict(groups={"x": members}, history=[dict(board="x")],
                 stopped=True, day=days[0], forecasts=[f]))
    saved = deepcopy(state)
    returns = {day: dict.fromkeys(members, 0.) for day in days[1:]}
    returns[days[1]].update(a=10, b=15)
    returns[days[-1]]["a"] = 10
    result = module.audit(state, days, returns, members)
    assert result["forecasts"][0]["brier"] == pytest.approx(.04)
    assert result["records"]["a"]["excess_pp"] == pytest.approx(21)
    assert result["cohorts"]["unselected_peer"]["complete"]["above_ten"] == 1
    del returns[days[5]]["g"]
    result = module.audit(state, days, returns, members)
    assert result["forecasts"][0]["state"] == "gap"
    assert result["records"]["g"]["absolute_pct"] is None
    assert result["cohorts"]["qualified"]["complete"]["n"] == 0
    assert result["cohorts"]["qualified"]["available"]["n"] == 1
    del returns[days[4]]["f"]
    assert module.audit(state, days, returns, members)["records"]["a"]["excess_pp"] is None
    assert saved == state
    with pytest.raises(ValueError):
        module.audit(state, days[:-1]+[days[-2]], returns, members)
    with pytest.raises(ValueError):
        module.audit(state, days, returns, members[1:])


def test_peer_audit_prospective_order_and_skipped_cohort():
    days = [str(date(2026, 1, 1)+timedelta(days=i)) for i in range(21)]
    members = list("abcdefg")
    template = dict(after=days[0], sessions=20, due=20, state="pending", factors=dict.fromkeys(members, 1.))
    forecasts = [dict(deepcopy(template), subject=k, qualified=False, method="cycle", probability=None, regime="up",
                      verdict="uncertain") for k in "ba"]
    comparison = dict(template, order=list("ba"), skipped=list("cdefg"), board="x")
    book = dict(groups={"x": members}, history=[dict(board="x")], stopped=True, day=days[0],
                forecasts=forecasts, comparisons=[comparison])
    state = dict(gap_mode=True, index=0, marginal=20, topics={}, frontier=book)
    returns = {day: dict.fromkeys(members, 0.) for day in days[1:]}
    returns[days[2]].update(a=8, b=-4)
    result = module.audit(state, days, returns, members)
    group, = result["peer_feedback"]
    assert group["median_additional_minus_first_pp"] == pytest.approx(12)
    assert group["cohorts"]["skipped"]["n"] == 5
    assert comparison["state"] == "pending"
    comparison["order"].reverse()
    with pytest.raises(ValueError):
        module.audit(state, days, returns, members)
