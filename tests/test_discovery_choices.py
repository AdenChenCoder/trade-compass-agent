"""Public allocation decisions as the owner sees them, independent of the notification filter."""
import json

import pytest

from trade_compass_agent.bots.discovery_review import inbox
from trade_compass_agent.bots.store import BotService

from test_discovery_frontier import CODE, DAYS, STOP, advance, lane_at, peer_final, pick, sc, step
from test_discovery_review import api, start


def read(lane, monkeypatch):
    svc = BotService(lane.service.data_dir, lane.service.memory_dir)
    response = api(monkeypatch, svc).get(f"/api/bots/{lane.bot_id}/discovery")
    assert response.status_code == 200
    return response.json()


def handoff(lane):
    step(lane, sc.PriorityChoice(selection=None, preference="switch", outside_board="C",
                                alternative_question="库存见顶了吗", reason="成本已解释折价", decision_test="现金改善"))


def test_actual_direction_can_differ_from_the_suggested_one(tmp_path, monkeypatch):
    lane = start(tmp_path)
    handoff(lane)
    data = read(lane, monkeypatch)
    a, = data["allocation"]["directions"]
    first, = data["items"]
    assert a == dict(board="A", question="估值", reason="独立反证", candidates=6, completed=True,
                     studies=[first["id"]], pending=None,
                     alternative=dict(board="C", question="库存见顶了吗", test="现金改善"))
    assert not first["review"] and data["allocation"]["state"] == "open"
    step(lane, sc.marginal.Reopen(reason="查新订单", decision="continue", different_evidence="数量",
                                 decision_change="订单回落"))
    step(lane, pick("B"))
    before = lane.snapshot()
    allocation = read(lane, monkeypatch)["allocation"]
    assert allocation["directions"][0] == a
    b = allocation["directions"][1]
    assert b["board"] == "B" and not b["completed"] and b["studies"] == [] and b["pending"] is None
    assert lane.snapshot() == before
    step(lane, sc.MemberStudy(selection=dict(subject="000006.SZ", question="订单是否净增加"), reason="回款"))
    data = read(lane, monkeypatch)
    b = data["allocation"]["directions"][1]
    assert b["pending"] == dict(subject="000006.SZ", question="订单是否净增加")
    assert b["studies"] == [] and len(data["items"]) == 1
    step(lane, peer_final("000006.SZ"))
    handoff(lane)
    step(lane, sc.marginal.Reopen(reason="新增回款没有持续", decision="stop"))
    final = read(lane, monkeypatch)
    assert final["status"] == "stopped" and len(final["items"]) == 2
    view = final["allocation"]
    assert view["state"] == "stopped" and view["reason"] == "新增回款没有持续"
    assert [t["board"] for t in view["directions"]] == ["A", "B"]
    assert view["directions"][1]["studies"] == [final["items"][0]["id"]]
    assert view["directions"][1]["pending"] is None
    assert "audit" not in json.dumps(view) and "receipts" not in json.dumps(view)
    advance(lane, 2)
    data = read(lane, monkeypatch)
    assert data["allocation"] == {"state": "open", "directions": []}
    assert len(data["items"]) == 2
    step(lane, STOP)
    data = read(lane, monkeypatch)
    assert data["allocation"] == {"state": "stopped", "directions": [], "reason": STOP.reason}


def test_stopping_proposal_is_not_final_and_inspection_does_not_open_an_industry(tmp_path, monkeypatch):
    lane = lane_at(tmp_path, sc.ExpectationPlan)
    path = lane.service.data_dir/"discovery"/lane.bot_id/f"{DAYS[1]}.json"
    data = json.loads(path.read_text())["data"]
    data["notices"] = {"AN"+"1"*18: dict(title="经营快报", codes=[dict(stock_code="000006")],
                                         columns=[dict(column_code="001002004002")], eiTime=str(DAYS[1]))}
    path.write_text(json.dumps(dict(data=data, digest=sc._hash(data))))
    advance(lane, 1)
    step(lane, STOP)
    assert read(lane, monkeypatch)["allocation"] == dict(state="checking", directions=[])
    decision = sc.competition.CatalogueDecision
    step(lane, decision(decision="inspect", reason="复核", board="B", different_evidence="经营快报",
                        decision_change="利润下滑"))
    assert read(lane, monkeypatch)["allocation"] == dict(state="checking", directions=[])
    step(lane, decision(decision="stop", reason="未找到独立证据"))
    assert read(lane, monkeypatch)["allocation"] == dict(state="stopped", directions=[], reason="未找到独立证据")


@pytest.mark.parametrize("damage", ["prior", "direction", "question", "alternative", "order", "finish"])
def test_ambiguous_decisions_preserve_the_study_and_never_invent_a_route(tmp_path, damage):
    lane = start(tmp_path)
    handoff(lane)
    s = lane.snapshot()
    with lane.service.connect(write=True) as db:
        board, = [e for e in s["events"] if e["action"] == "direction"]
        if damage == "prior":
            s["scan"]["day"] = str(DAYS[0])
        elif damage == "direction":
            board["result"]["selection"]["subject"] = "B"
        elif damage == "question":
            s["frontier"]["history"][0]["question"] = "被替换的问题"
        elif damage == "alternative":
            s["events"][-1]["result"]["outside_board"] = "A"
        elif damage == "order":
            s["frontier"]["comparisons"][0]["order"] = []
        else:
            s["frontier"]["stopped"] = True
            s["frontier"]["stop_reason"] = "不可采信"
        db.execute("UPDATE bot_discovery_books SET data=? WHERE bot_id=?", (json.dumps(s), lane.bot_id))
    result = inbox(lane.service, lane.bot_id)
    assert result["allocation"] == {"state": "unverified"}
    assert result["items"][0]["subject"] == CODE


def test_all_directions_exhausted_is_not_the_same_as_voluntary_stop(tmp_path, monkeypatch):
    lane = lane_at(tmp_path, sc.ExpectationPlan)
    advance(lane, 1)
    for i, board in enumerate("ABC"):
        if i:
            step(lane, sc.marginal.Reopen(reason="有待验证的新现象", decision="continue", different_evidence="新产品",
                                         decision_change="核对投产"))
        step(lane, pick(board))
        step(lane, sc.MemberStudy(reason="缺少同行差异", selection=None))
    result = read(lane, monkeypatch)
    assert result["status"] == "stopped" and not result["items"]
    view = result["allocation"]
    assert view["state"] == "exhausted" and not view.get("reason")
    assert [r["board"] for r in view["directions"]] == list("ABC")
    assert all(r["completed"] and not r["studies"] for r in view["directions"])


def test_empty_industry_day_does_not_borrow_yesterday_or_rewrite_that_decision(tmp_path, monkeypatch):
    lane = lane_at(tmp_path, sc.ExpectationPlan)
    advance(lane, 1)
    step(lane, STOP)
    assert read(lane, monkeypatch)["allocation"]["reason"] == STOP.reason
    path = lane.service.data_dir/"discovery"/lane.bot_id/f"{DAYS[2]}.json"
    raw = json.loads(path.read_text())["data"]
    for code, q in raw["market"].items():
        q["BOARD_NAME"] = code
    path.write_text(json.dumps(dict(data=raw, digest=sc._hash(raw))))
    advance(lane, 2)
    result = read(lane, monkeypatch)
    assert result["day"] == str(DAYS[2]) and result["allocation"] == dict(state="no_eligible", directions=[])
