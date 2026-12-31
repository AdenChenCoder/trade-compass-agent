"""Check the original question at the actual Codex boundary, after interruptions and before a switch."""
from datetime import date
import json
from types import SimpleNamespace

import pytest

from trade_compass_agent.bots import discovery, discovery_review
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.evaluation import discovery_schedule as sc
from trade_compass_agent.llm.providers import ChatCompletion
import test_discovery_frontier as fx

OTHER = "000001.SZ"
BASE = date(2025, 9, 30)


def restart(lane):
    return fx.BotDiscovery(BotService(lane.service.data_dir, lane.service.memory_dir), lane.bot_id, lane.plan)


def start(root, plan=discovery.PublicInquiryPlan):
    lane = fx.lane_at(root, plan, observation_sessions=2, period=BASE)
    fx.advance(lane, 1)
    fx.step(lane, fx.pick("A"))
    fx.step(lane, sc.MemberStudy(selection=dict(subject=fx.CODE, question="回款改善是否可持续"), reason="回款偏弱"))
    return lane


def study(code, **kwargs):
    return sc.GapStudy(**(fx.peer_final(code).model_dump() | kwargs))


def test_model_sees_the_opening_question_and_unselected_sector_after_tool_batches(tmp_path, monkeypatch):
    lane = start(tmp_path)
    first = fx.step(lane, study(fx.CODE, question="尚缺足够证据"))
    assert first["inquiry"] == dict(state="verified", question="回款改善是否可持续", alternative=None)
    instead = dict(board="B", question="运价回落的影响", test="库存未去化则转向")
    packet = fx.step(lane, sc.PriorityChoice(selection=dict(subject=OTHER, question="库存能否释放现金"),
                                            preference="deepen", reason="去库拐点", outside_board=instead["board"],
                                            alternative_question=instead["question"], decision_test=instead["test"]))
    prior, = packet["value_review"]["previous_decisions"]
    assert prior["investigation"]["subject"] == fx.CODE and prior["investigation"]["inquiry"] == first["inquiry"]
    def load(code, day, kind):
        assert code == OTHER and day == fx.DAYS[1]
        if kind == "issued_reports":
            return [dict(SECUCODE=code, REPORTDATE=str(BASE), EITIME="2025-10-23", NOTICE_DATE="2025-10-23",
                         UPDATE_DATE="2025-10-23", PARENT_NETPROFIT=130)]
        assert kind == "profit_guidance"
        return [], False
    monkeypatch.setattr(sc.online, "_load", load)
    ref = dict(state="verified", question="库存能否释放现金", alternative=instead)
    base = f"{fx.DAYS[1]}/{OTHER}"
    keys = [base]
    for tool, target, question in [("financials", "PARENT_NETPROFIT", "上期利润是多少"),
                                   ("profit_guidance", "parent_range", "近期是否修订了预告")]:
        req = fx.marginal_study(action="fetch", question=question, tool=tool, evidence=keys,
                                needs={tool: dict(field=target, decision="与存货变化核对")})
        claim = fx.step(restart(lane), sc.GapStudy(**req.model_dump()))
        assert claim["inquiry"] == ref
        assert sc.online.fulfill(restart(lane))
        keys.append(f"{base}/online/{tool}")
    final = study(OTHER, evidence=keys, question="仍需核实库存", change_reason="缺少同期现金流")
    packet = fx.step(restart(lane), final)
    assert packet["question"] == question and packet["inquiry"] == ref
    def model(messages, tools):
        assert not tools and "inquiry.question" in messages[0].content
        submitted = json.loads(messages[1].content)
        assert submitted["question"] == question and submitted["inquiry"] == ref
        return ChatCompletion(provider="codex", model="test", content=final.model_dump_json())
    config = SimpleNamespace(llm=SimpleNamespace(provider="codex", model="test"))
    assert sc.review_packet(config, packet, {}, lambda _: SimpleNamespace(complete=model)).action == "close"
    choice = sc.PriorityChoice(selection=None, preference="switch", outside_board="C", decision_test="算价再判断",
                               alternative_question="另一项证据是否可见", reason="营运资本没有形成结论")
    more = fx.step(restart(lane), choice)
    gate = fx.step(restart(lane), sc.marginal.Reopen(decision="continue", reason="独立问题",
                                                    different_evidence="运价", decision_change="量价齐升"))
    new = fx.step(restart(lane), fx.pick("B"))
    for p in (more, gate, new):
        one, two = p["value_review"]["previous_decisions"]
        assert one == prior
        current = two["investigation"]
        assert current["inquiry"] == ref and current["change"] == "缺少同期现金流"
        assert current["board"] == "A" and current["subject"] == OTHER
        assert sum(current["evidence"].values()) == 2
    assert gate["handoff"]["alternative"] == "C"
    assert "B" in new["summaries"] and new["handoff"]["alternative"] != "B"
    read, original = discovery_review.inbox(lane.service, lane.bot_id)["items"]
    assert read["selection"]["alternative"] == instead and read["selection"]["question"] == ref["question"]
    assert original["selection"]["question"] == first["inquiry"]["question"]


def test_missing_or_duplicated_original_does_not_select_by_proximity(tmp_path):
    lane = start(tmp_path)
    state = lane.snapshot()
    key = "new/"+fx.CODE
    choice, = [e for e in state["events"] if e["action"] == "screened"]
    for invalid in ([], [choice, choice], [dict(choice, index=-1)]):
        s = dict(state, events=[e for e in state["events"] if e is not choice] + invalid)
        packet = dict(day=str(fx.DAYS[1]), online={})
        sc.competition.questions(s, s["topics"][key], packet, [])
        assert packet["inquiry"] == dict(state="unverified")


@pytest.mark.parametrize("cls", [discovery.PublicPagedPlan, discovery.PublicOutlookPlan])
def test_legacy_plans_retain_their_actual_prompt_and_identity(tmp_path, cls):
    lane = start(tmp_path, cls)
    assert "inquiry" not in fx.step(restart(lane), fx.peer_final(fx.CODE))
    packet = fx.step(lane, sc.PriorityChoice(selection=None, preference="stop", outside_board="B", decision_test="无差异",
                                             alternative_question="原有选择", reason="无新证据"))
    assert "investigation" not in packet["value_review"]["previous_decisions"][0]
    assert lane.snapshot()["plan"] == sc._hash(lane.plan.model_dump(mode="json"))


def test_expiry_keeps_the_registered_followup_and_excludes_yesterdays_competition(tmp_path):
    lane = start(tmp_path)
    fx.step(lane, study(fx.CODE, question="单季回款能否解释利润",
                        action="next_observation", watch=dict(kind="close", operator="gte", threshold=11,
                                                              on_hit="复核价格", until=str(fx.DAYS[2]), on_expiry="review")))
    fx.step(lane, sc.PriorityChoice(selection=None, preference="stop", outside_board="B", decision_test="能否核实",
                                   alternative_question="资金需求", reason="依据不足"))
    fx.step(lane, sc.marginal.Reopen(reason="暂无其他证据", decision="stop"))
    lane = restart(lane)
    fx.advance(lane, 2)
    wake = fx.step(lane, study(fx.CODE, question="回款变动", evidence=[f"{fx.DAYS[2]}/{fx.CODE}"]))
    assert "inquiry" not in wake and wake["wake"]["cause"] == "expiry"
    assert wake["wake"]["question"] == "单季回款能否解释利润"
    assert wake["value_review"]["previous_decisions"] == []
    decision, = fx.step(lane, fx.STOP)["value_review"]["previous_decisions"]
    assert decision["investigation"]["inquiry"] is None and decision["investigation"]["subject"] == fx.CODE
    assert decision["investigation"]["evidence"] == {}
    latest, original = discovery_review.inbox(lane.service, lane.bot_id)["items"]
    assert latest["selection"] is None and latest["previous"]["id"] == original["id"]
