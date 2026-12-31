"""Owners can distinguish a historical method correction from its later evaluation."""
from copy import deepcopy

import pytest

from trade_compass_agent.bots.discovery_review import native_reviews
from trade_compass_agent.evaluation import discovery_method_audit as audit

ORIGINAL = "2026-09-08/0"
REVISION = "2026-09-09/0"


def _report(day, actions, **kw):
    return dict(day=day, actions=actions, report="原判断", verification="not_reviewed", failure=None, **kw)


def _view(*later):
    original = dict(tool="run_python", status="observed", code="print(1)")
    revision = dict(tool="audit_program", status="historical", same_program=False, ref=ORIGINAL, code="print(2)")
    update = dict(tool="record_method", status="recorded", index=0, ref=ORIGINAL, impact="样本变化", lesson="核查期间")
    reports = [_report("2026-09-08", [original]), _report("2026-09-09", [revision, update]), *later]
    state = dict(native_research=True, plan="local", events=[
        dict(action="native_report", index=i, result=r) for i, r in enumerate(reports)])
    before = deepcopy(state)
    view = native_reviews("bot", state, {})[-1]
    assert before == state and view["report"] == "原判断"
    return view


def _check(day, *changes, **kw):
    programs = {ORIGINAL: "print(1)", REVISION: "print(2)"}
    runs = [dict(tool="run_python", status="observed", program_ref=k, code=v, evidence_hash="a", output="x")
            for k, v in programs.items()]
    for choice in changes:
        bound = audit.trial(runs, "1", "遗漏延期", "核对原文", {REVISION: ORIGINAL}, programs, choice)
        runs.append(dict(tool="record_method", **bound))
    return _report(day, runs, **kw)


def test_conflicting_trials_do_not_overwrite_the_original_or_get_counted_as_two_days():
    view = _view()
    assert view["method_updates"][0]["program"] == REVISION and not view.get("method_checks")
    for votes in (("suspend", "restore"), ("restore", "suspend")):
        conflict = _check("2026-09-10", *votes)
        later = _view(conflict)
        assert later["id"] == view["id"] and later["method_updates"] == view["method_updates"]
        check = later["method_checks"][REVISION]
        assert (check["state"], check["trial_days"]) == ("conflict", 1)
        assert [c["disposition"] for c in check["trials"]] == list(votes)
        assert all("index" not in c and c["same_output"] for c in check["trials"])
        assert _view(conflict, _check("2026-09-11", "keep"))["method_checks"][REVISION]["state"] == "conflict"
        restored = _view(conflict, _check("2026-09-11", "restore"))["method_checks"][REVISION]
        assert (restored["state"], restored["trial_days"]) == ("active", 2)


@pytest.mark.parametrize("scope", [dict(live_web=True), dict(benchmark_scope="other"), dict(sources_enabled=False)])
def test_other_scope_and_failed_research_cannot_reinstate_a_suspended_method(scope):
    stop = _check("2026-09-10", "suspend")
    other = _check("2026-09-11", "restore", **scope)
    failed = _check("2026-09-14", "restore")
    failed["failure"] = "no_evidence"
    visible = _view(stop, other, failed)["method_checks"][REVISION]
    assert visible["state"] == "suspended"
    assert [c["day"] for c in visible["trials"]] == [stop["day"]]


def test_method_read_failure_does_not_remove_history_or_claim_restore():
    damaged = _check("2026-09-10", "restore")
    damaged["actions"][1]["evidence_hash"] = "changed"
    view = _view(damaged)
    assert view["method_checks"][REVISION] == {"state": "unverified"}
    assert view["method_updates"][0]["impact"] == "样本变化"
    failure = _check("2026-09-10")
    failure["actions"][1]["status"] = "execution_failed"
    check = _view(failure)["method_checks"][REVISION]
    assert check["state"] == "needs_repair" and not check["trials"]


def _prospective(*, through="2026-09-16"):
    row = _check("2026-09-10", "keep")
    action = row["actions"][-1]
    action["request_hash"] = "sealed request"
    scope = audit.method_scope(row)
    programs = {ORIGINAL: "print(1)", REVISION: "print(2)"}
    action["forward"] = audit.design(
        action, "先去重，遗漏独立客户即撤回", through, action["request_hash"], row["day"],
        scope, {"2026-09-08": scope, "2026-09-09": scope}, programs, row["actions"][:-1])
    return row


def test_forward_windows_do_not_cherry_pick_or_count_prior_same_day_or_out_of_scope_runs():
    first = _prospective(through="2026-09-14")
    before = _view(first)["method_checks"][REVISION]
    proposal, = before["plans"]
    assert before["trial_days"] == 1 and proposal["observations"] == 0
    second = _prospective()
    second["day"] = "2026-09-11"
    tested = _check("2026-09-14", "suspend", "restore")
    scope = audit.method_scope(first)
    action = second["actions"][-1]
    action["forward"] = audit.design(
        action, "补上异名客户，核对合同主体", "2026-09-16", action["request_hash"], second["day"],
        scope, {"2026-09-08": scope, "2026-09-09": scope},
        {ORIGINAL: "print(1)", REVISION: "print(2)"}, second["actions"][:-1])
    failed = _check("2026-09-15")
    failed["actions"][1]["status"] = "execution_failed"
    unrelated = _check("2026-09-16", "restore", benchmark_scope="other")
    later = _check("2026-09-17", "keep")
    check = _view(first, second, tested, failed, unrelated, later)["method_checks"][REVISION]
    a, b = check["plans"]
    assert a["observations"] == 2 and a["matched_days"] == ["2026-09-11", "2026-09-14"]
    assert b["observations"] == 2 and b["matched_days"] == ["2026-09-14"]
    assert a["expired"] and b["expired"]
    assert not a["failed_days"] and b["failed_days"] == ["2026-09-15"]
    assert check["state"] == "conflict" and check["trial_days"] == 4


@pytest.mark.parametrize("field", ["criterion", "day", "program", "through", "request", "scope", "digest"])
def test_changed_plans_cannot_backfill_a_decision_or_alter_the_original(field):
    future = _prospective()
    action = future["actions"][-1]
    if field == "scope":
        future["live_web"] = True
        assert not _view(future).get("method_checks")
        return
    if field == "request":
        action["request_hash"] = "unrelated"
    else:
        action["forward"][field] = "2026-09-18" if field in ("day", "through") else "changed"
    saved = _view(future, _check("2026-09-11", "restore"))
    assert saved["method_checks"][REVISION] == {"state": "unverified"}
    assert saved["method_updates"][0]["lesson"] == "核查期间"


def test_scoped_and_versioned_design_is_checked_on_resume():
    future = _prospective()
    day, actions = future["day"], future["actions"]
    scope = audit.method_scope(future)
    prior = {"2026-09-08": scope, "2026-09-09": scope}
    programs = {ORIGINAL: "print(1)", REVISION: "print(2)"}
    design, = audit.designs(day, scope, prior, actions, {REVISION: ORIGINAL}, programs)
    assert design["through"] == "2026-09-16"
    changed = deepcopy(actions)
    changed[1]["code"] = "print(3)"
    for other, stamps, scripts, sequence in [
        (("private", False, True), prior, programs, actions),
        (scope, {**prior, "2026-09-08": (None, True, True)}, programs, actions),
        (scope, prior, {**programs, REVISION: "print(3)"}, changed),
    ]:
        with pytest.raises(ValueError):
            list(audit.designs(day, other, stamps, sequence, {REVISION: ORIGINAL}, scripts))
