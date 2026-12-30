import json

from trade_compass_agent.evaluation import discovery_dependencies as deps


def row(key, subject, day):
    return dict(id=key, day=day, subject=subject, board="制造", expectation={"verdict": "risk"},
                evidence=[dict(day=day, quote="凭据", status="observed")])


def test_verified_dependency_is_specific_to_judgment_revision():
    a = row("a", "A", "2026-01-05")
    b = row("b", "B", "2026-01-06")
    other = row("c", "C", b["day"])
    revision = row("rev", "A", "2026-01-07")
    revision.update(previous=dict(id="a"), hypothesis_check=dict(finding="refuted", reason="新证据"))
    a["condition"] = dict(state="settled", next_id="rev")
    edge = dict(subject="A", premise="未锁价")
    result = dict(action="close", depends_on=[edge])
    lease = dict(comparison_sources={"A": "a"}, comparison_bot="bot")
    audit = dict(output=json.dumps(result), provider="codex")
    assert deps.valid(lease, result, audit)
    assert not deps.valid(lease, dict(result, action="fetch"), audit)
    assert not deps.valid(dict(lease, comparison_sources={}), result, audit)
    assert not deps.valid(lease, result, dict(audit, output="{}"))
    state = dict(frontier=dict(day=b["day"]), index=1, plan="root")
    deps.bind(state, lease, result, "new/B")
    b["id"], = state["judgment_links"]

    def affected(*extra, subject=None, day=revision["day"]):
        return deps.collect([a, b, other, *extra], state["judgment_links"], subject, day)[1]

    assert [r["target"] for r in affected(revision)] == ["B"]
    assert not affected(revision, subject="C")
    assert not affected(revision, day=b["day"])
    assert not affected(dict(revision, previous=dict(id="wrong")))
    assert not affected(dict(revision, evidence=[]))
    assert not affected(dict(revision, hypothesis_check=dict(finding="unresolved")))
    assert not affected(revision, row("b2", "B", revision["day"]))
    b["condition"] = dict(state="taken_over")
    assert not affected(revision)


def test_pending_discovery_gets_turn_between_closed_maintenance_jobs():
    s = dict(maintenance={"old": {"d": {"proposal": {"id": "w"}}}},
             topics={"old": dict(watch=dict(id="w", state="ready", after="d")), "new": {}})
    assert deps.priority(s, "old") == deps.priority(s, "new")
    s["last_maintenance"] = True
    assert deps.priority(s, "new") < deps.priority(s, "old")


def test_cross_board_requires_specific_verified_ref_at_registration_and_recheck():
    a = row("a", "A", "2026-01-05")
    b = dict(row("b", "B", a["day"]), board="材料")
    for item in (a, b):
        item["evidence"] = [dict(day=a["day"], status="observed", article=item["id"], page=1, through=2)]
        item["operating_factors"] = {item["subject"]+"#1": dict(
            subject=item["subject"], board=item["board"], source=dict(article=item["id"], page=2, quote="已核原文"))}
    a.update(condition=dict(state="settled", next_id="rev"))
    rev = dict(row("rev", "A", "2026-01-06"), previous=dict(id="a"),
               hypothesis_check=dict(finding="refuted", reason="新证据"))
    edge = dict(subject="A", premise="未锁价")
    links = {"b": [dict(edge, source="a")]}
    lease = dict(comparison_sources={"A": "a"}, cross_refs={"A": ["A#1"]})
    result = dict(action="close", depends_on=[edge])
    audit = dict(output=json.dumps(result), provider="codex")
    assert not deps.valid(lease, result, audit)
    for ref, expected in [("A#2", False), ("A#1", True)]:
        b["operating_factors"]["B#1"]["links"] = [dict(ref=ref)]
        assert bool(deps.collect([a, b, rev], links, None, rev["day"])[1]) == expected
    for invalid in [dict(market=dict(conflict=True)), dict(condition=dict(state="taken_over")),
                    dict(evidence=[dict(b["evidence"][0], through=1)]), dict(evidence=[])]:
        assert not deps.collect([a, dict(b, **invalid), rev], links, None, rev["day"])[1]
    b["operating_factors"] = None
    assert not deps.collect([a, b, rev], links, None, rev["day"])[1]
