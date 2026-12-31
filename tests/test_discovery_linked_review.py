"""Cross-topic recovery using a controlled source projection and real target ledger."""
import json

import pytest
import test_discovery_delivery as delivery
from trade_compass_agent.evaluation import discovery_dependencies as deps
from trade_compass_agent.bots import discovery_review as review

fx = delivery.fx


def linked_lane(root, mp, finding="refuted"):
    first = str(fx.DAYS[1])
    second = str(fx.DAYS[2])
    source = dict(id="original", subject="000001.SZ", day=first, board="A", expectation=dict(verdict="risk"),
                  condition=dict(state="settled", next_id="changed"),
                  evidence=[dict(quote="未回款", status="observed", day=first)])
    child = dict(source, id="changed", day=second, condition=None, previous=dict(id="original"),
                 hypothesis_check=dict(finding=finding, reason="同行票据已收回"),
                 evidence=[dict(quote="全额回款", status="observed", day=second)])
    original = review.project
    original_execute = delivery.execute

    def controlled(lane, answer, enabled=True):
        from types import SimpleNamespace
        data = answer.model_dump(mode="json")
        data["depends_on"] = [dict(subject=source["subject"], premise="同行也存在到期票据未收回的风险")]
        data["expectation"]["variant"] = "同行也有同类逾期，原判断将其视作共同风险"
        return original_execute(lane, SimpleNamespace(model_dump_json=lambda: json.dumps(data)), enabled)

    mp.setattr(delivery, "execute", controlled)
    def project(*a, **kw):
        data = original(*a, **kw)
        data["items"].append(source)
        if a[2]["frontier"]["day"] >= second:
            data["items"].append(child)
        return data

    mp.setattr(review, "project", project)
    lane = delivery.prepare(root, mp, closed=True)
    svc, bot = lane.service, lane.bot_id
    delivery.delivery.drain(svc, bot, notify=True)
    fx.step(lane, fx.sc.PriorityChoice(selection=None, preference="stop", outside_board="B", decision_test="现金差异",
                                      alternative_question="持续性", reason="依据不足"))
    fx.step(lane, fx.sc.marginal.Reopen(reason="暂无其他证据", decision="stop"))
    delivery.clock(mp, fx.DAYS[2])
    fx.advance(lane, 2)
    assert lane.snapshot()["topics"]["new/"+fx.CODE]["status"] == "closed"
    from test_discovery_frontier import STOP
    fx.step(lane, STOP)
    delivery.clock(mp, fx.DAYS[3])
    fx.advance(lane, 3)
    return lane


@pytest.mark.parametrize("finding", ["refuted", "unresolved"])
def test_matured_comparison_without_new_issuer_filing(tmp_path, monkeypatch, finding):
    lane = linked_lane(tmp_path, monkeypatch, finding)
    state = lane.snapshot()
    topic = state["topics"]["new/"+fx.CODE]
    if finding == "unresolved":
        assert topic["status"] == "closed"
        return
    assert topic["watch"]["kind"] == "comparison"
    assert topic["watch"]["state"] == "ready"
    assert topic["pending"]
    target, *_ = review.inbox(lane.service, lane.bot_id)["items"]
    assert target["condition"]["kind"] == "comparison"
    assert target["delivery"]["status"] == "delivered"
    deps.verify_links(lane.bot_id, state)
    next(iter(state["judgment_links"].values()))[0]["premise"] = "changed"
    with pytest.raises(ValueError):
        deps.verify_links(lane.bot_id, state)


def test_method_check_never_promotes_missing_cost_or_unpaired_evidence():
    from trade_compass_agent.evaluation.discovery_trials import compare
    a = dict(case="one", digest="sealed", status="completed", truth=True, answer=False, cost=3)
    b = dict(a, answer=True, cost=5)
    missing = dict(a, case="two", truth=None, answer=None)
    assert compare([a, missing], [missing, b])["decision"] == "review"
    assert compare([a, missing], [b, dict(missing, answer=False)])["decision"] == "hold"
    assert compare([a], [dict(b, status="failed")])["decision"] == "incomplete"
    assert compare([b], [a])["regressions"] == ["one"]
    for wrong in ([], [b, b], [dict(b, digest="other")], [dict(b, cost=-1)]):
        with pytest.raises(ValueError):
            compare([a], wrong)


def test_either_side_of_verified_cross_industry_relation_can_raise_a_question():
    def row(code, board, links):
        evidence = dict(article="article", quote="原材料价格上涨", page=1, through=2, day="2026-01-05", status="observed")
        note = dict(subject=code, board=board, source=evidence, links=links)
        return dict(id=code, subject=code, board=board, day=evidence["day"], evidence=[evidence],
                    operating_factors={code+"#1": note})
    a, b = row("A", "X", []), row("B", "Y", [dict(ref="A#1")])
    links = {"B": [dict(subject="A", source="A", premise="投入价格变化")]}
    for item in [a, b]:
        finding, = deps.linked_disclosures([a, b], links, [item], "2026-01-06")
        assert finding["changed"] == [item["subject"]]
    assert not deps.linked_disclosures([a, b], links, [], "2026-01-06")
    assert not deps.linked_disclosures([a, b, dict(a, id="C", day="2026-01-06")], links, [b], "2026-01-07")
    a["market"] = dict(conflict=True)
    assert not deps.linked_disclosures([a, b], links, [b], "2026-01-06")


@pytest.mark.parametrize("side", ["A", "B"])
@pytest.mark.parametrize("cause", ["hit", "expired"])
def test_linked_premise_reaches_the_actual_filing_wake(monkeypatch, side, cause):
    day = "2026-01-07"
    rows = []
    for code in ["A", "B"]:
        e = dict(article="issuer-"+code, quote="实际运价上涨", page=1, through=1, day="2026-01-06", status="observed")
        note = dict(subject=code, board=code, source=e, links=[] if code == "A" else [dict(ref="A#1")])
        rows.append(dict(id=code, subject=code, board=code, day=e["day"], evidence=[e],
                         operating_factors={code+"#1": note}))
    monkeypatch.setattr(deps, "verify_links", lambda *a: None)
    monkeypatch.setattr(review, "project", lambda *a: dict(items=rows))
    state = dict(judgment_links={"B": [dict(subject="A", source="A", premise="运价传导")]},
                 docs={day+"/"+side: dict(text=json.dumps({"本日": {"BOARD_NAME": side}}))})
    packet = dict(online={}, subject=side, day=day, wake=dict(kind="new_filing", cause=cause))
    deps.attach({"id": "sample"}, state, packet)
    if cause == "hit":
        finding, = packet["linked_disclosures"]
        assert finding["changed"] == [side] and finding["premise"] == "运价传导"
    else:
        assert "linked_disclosures" not in packet
    assert "affected_comparisons" not in packet
