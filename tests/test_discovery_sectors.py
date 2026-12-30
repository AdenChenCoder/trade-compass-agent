"""Cross-sector evidence is optional and never identifies candidates by future outcomes."""
from datetime import date
import json
from types import SimpleNamespace

import pytest

import test_discovery_frontier as fx
from test_discovery_choices import handoff, read
from test_discovery_outlook import prepared
from test_discovery_recurring import paired_frame
from trade_compass_agent.bots import discovery as worker
from trade_compass_agent.config import AppConfig, LLMConfig
from trade_compass_agent.evaluation import discovery_schedule as sc
from trade_compass_agent.evaluation import discovery_sectors as sectors
from trade_compass_agent.llm.providers import ChatCompletion

PLAN = worker.PublicComparisonPlan
MATCH = dict(guidance_floor_change="positive", guidance_peer_return="negative", recurring_ceiling_change="negative")


def ask(match=None, question="盈利改善但落后同行的是同一批扣非恶化的公司吗？"):
    return sectors.Request(compare=dict(question=question, match=match or MATCH, falsifier="不重叠则转向"))


def turn(lane, answer, effect=None):
    def complete(messages, *, tools):
        assert not tools
        if effect:
            effect()
        return ChatCompletion(provider="codex", model="test", content=answer.model_dump_json())

    service = lane.service
    runtime = fx.BotDiscovery(service, lane.bot_id, lane.plan, factory=lambda _: SimpleNamespace(complete=complete))
    config = AppConfig(data_dir=service.data_dir, memory_dir=service.memory_dir,
                       llm=LLMConfig(provider="codex", model="test"))
    claim = service.claim("work", config=config, discovery=runtime)
    assert claim and claim["discovery"] is runtime
    worker.BotExecutor(config, service).execute(claim)
    return claim["packet"]


def challenge(action, board="A", subject=None):
    return sc.competition.CatalogueDecision(decision=action, reason="核实实际现金流", board=board, subject=subject,
                                            different_evidence="核对现金与利润", decision_change="回款改善则重审")


def finalize(lane):
    return fx.step(lane, sc.RelativeStudy(**fx.peer_final(fx.CODE).model_dump(), peer_comparison="unused"))


def test_compare_then_inspect_without_news_reopen_and_read_after_restart(tmp_path, monkeypatch):
    lane = prepared(tmp_path, paired_frame, PLAN)
    assert fx.advance(lane, 1, None)
    packet = turn(lane, ask())
    assert packet["cross_market"]["available"] and packet["cross_market"]["comparisons"] == []
    assert not packet["disclosure_counts"]
    state = lane.snapshot()
    assert state["used"] == 1 and not state.get("public_request") and not state["tool_usage"]["daily"]
    assert not state["frontier"]["history"] and not state["frontier"]["stopped"]
    assert state["events"][-1]["action"] == "sector_comparison"
    action, = worker.history(lane.service, lane.bot_id)["choices"]
    assert action["counts"] == dict(boards=3, tested=18, matched=1, unknown=16, without_title=1)
    initial = read(lane, monkeypatch)["allocation"]
    assert not initial["directions"] and initial["checks"] == [
        dict(question=ask().compare.question, match=MATCH, opened=[], **action["counts"])]
    assert sectors.exposure(state["frontier"], "A", fx.CODE) == "matched"
    assert sectors.exposure(state["frontier"], "A", "000001.SZ") == "unknown"
    assert sectors.exposure(state["frontier"], "B", "000006.SZ") == "excluded"
    lane = fx.BotDiscovery(lane.service, lane.bot_id, lane.plan)
    stop = turn(lane, fx.STOP)
    check, = stop["cross_market"]["comparisons"]
    assert check["sectors"] == {"A": [6, 1, 5, 1], "B": [6, 0, 5, 0], "C": [6, 0, 6, 0]}
    assert check["match"] == MATCH and check["inspected"] == {}
    assert read(lane, monkeypatch)["allocation"]["state"] == "checking"
    opened = turn(lane, challenge("inspect"))
    assert opened["filing_directory"] == {"A": [0, 0, 0, 0]}
    assert opened["bulletins"] == {}
    lane = fx.BotDiscovery(lane.service, lane.bot_id, lane.plan)
    resume = turn(lane, challenge("continue", subject=fx.CODE))
    assert resume["cross_market"]["comparisons"][0]["inspected"] == {"A": [fx.CODE]}
    assert resume["bulletins"] == {"A": {}}
    p = turn(lane, fx.pick("A"))
    assert p["reopened"]["subject"] == fx.CODE and "cross_market" not in p
    assert p["sector_checks"][0]["status"] == "matched"
    screen = turn(lane, sc.RecurringMembers(selection=dict(subject=fx.CODE, question="查实绩"), reason="查现金"))
    assert screen["sector_checks"][0]["codes"] == [fx.CODE]
    issuer = finalize(lane)
    assert issuer["sector_checks"][0]["status"] == "matched" and "cross_market" not in issuer
    assert lane.snapshot()["frontier"]["forecasts"][0]["entry"]["sector_check"] == "matched"
    assert not lane.snapshot()["frontier"]["forecasts"][0]["qualified"]
    handoff(lane)
    gate = fx.step(lane, sc.marginal.Reopen(decision="stop", reason="缺少独立的新增证据"))
    assert set(gate["cross_market"]["comparisons"][0]["sectors"]) == {"B", "C"}
    data = read(lane, monkeypatch)
    assert data["allocation"]["state"] == "stopped" and not data["items"][0]["review"]
    check, = data["allocation"]["checks"]
    assert check["opened"] == [dict(board="A", tested=6, matched=1, unknown=5)]
    assert not {"codes", "partition", "digest"} & check.keys()
    assert not lane.service.snapshot(lane.bot_id)["messages"]


@pytest.mark.parametrize("test", [dict(reversed(MATCH.items())), {"quarter_ceiling": "negative"}])
def test_reworded_and_equivalent_checks_return_control_to_allocation(tmp_path, test, monkeypatch):
    lane = prepared(tmp_path, paired_frame, PLAN)
    fx.advance(lane, 1, None)
    turn(lane, ask())
    turn(lane, ask(test, "换一种提问方式"))
    s = lane.snapshot()
    assert s["events"][-1]["repeated"] and s["events"][-1]["check"] == 0
    assert len(s["frontier"]["sector_checks"]) == 1 and s["daily"] == 2
    assert len(read(lane, monkeypatch)["allocation"]["checks"]) == 1
    lane = fx.BotDiscovery(lane.service, lane.bot_id, lane.plan)
    p = turn(lane, fx.pick("B"))
    assert not p["cross_market"]["available"]
    members = fx.step(lane, sc.MemberStudy(selection=None, reason="仍无增量"))
    assert not members["sector_checks"][0]["codes"]
    gate = turn(lane, ask({"pe": "above_median"}))
    assert gate["cross_market"]["available"]
    checks = lane.snapshot()["frontier"]["sector_checks"]
    assert set(checks[-1]["boards"]) == {"A", "C"}
    assert all(r["counts"] == [6, 0, 0, 0] for r in checks[-1]["boards"].values())
    fx.step(lane, sc.marginal.Reopen(decision="stop", reason="等新资料"))
    fx.step(lane, sc.competition.CatalogueDecision(decision="stop", reason="没有催化剂"))
    assert fx.advance(lane, 2, None)
    nxt = fx.step(lane, fx.STOP)
    assert not nxt["cross_market"]["comparisons"] and nxt["cross_market"]["available"]
    assert "checks" not in read(lane, monkeypatch)["allocation"]
    assert len([x for x in worker.history(lane.service, lane.bot_id)["choices"] if x["stage"] == "sector_comparison"]) == 3


def test_comparison_does_not_spend_a_direction_or_require_chasing_a_hit(tmp_path, monkeypatch):
    lane = prepared(tmp_path, paired_frame, PLAN)
    fx.advance(lane, 1, None)
    fx.step(lane, fx.pick("A"))
    fx.step(lane, sc.MemberStudy(reason="核对", selection=dict(subject=fx.CODE, question="回款")))
    finalize(lane)
    p = turn(lane, ask({"pb": "above_median", "notices": "zero"}))
    assert set(p["outside"]) == {"B", "C"} and p["industry_cost"]["issuers"] == 1
    choice = turn(lane, sc.RecurringPriority(selection=None, preference="stop", outside_board="C",
                                             alternative_question="是否有政策变化", decision_test="降价", reason="无增量"))
    assert choice["industry_cost"]["calls"] == p["industry_cost"]["calls"]+1
    assert choice["cross_market"]["comparisons"][0]["sectors"] == {"B": [6, 3, 0, 3], "C": [6, 3, 0, 3]}
    gate = fx.step(lane, sc.marginal.Reopen(decision="stop", reason="无增量"))
    assert gate["handoff"]["preference"] == "stop"
    fx.step(lane, sc.competition.CatalogueDecision(decision="stop", reason="没有催化剂"))
    assert [v["board"] for v in read(lane, monkeypatch)["allocation"]["directions"]] == ["A"]


@pytest.mark.parametrize("mode", ["unopened", "unmatched", "wrong_industry", "missing"])
def test_cannot_reopen_an_uninspected_or_unknown_issuer(tmp_path, mode):
    lane = prepared(tmp_path, paired_frame, PLAN)
    fx.advance(lane, 1, None)
    turn(lane, ask())
    fx.step(lane, fx.STOP)
    if mode != "unopened":
        fx.step(lane, challenge("inspect"))
    code = {"unmatched": "000006.SZ", "missing": "000001.SZ"}.get(mode, fx.CODE)
    fx.step(lane, challenge("continue", "C" if mode == "wrong_industry" else "A", code), False)
    assert lane.snapshot()["events"][-1]["action"] == "invalid_catalogue_selection"


def test_changed_closes_fail_instead_of_becoming_an_empty_comparison(tmp_path):
    lane = prepared(tmp_path, paired_frame, PLAN)
    fx.advance(lane, 1, None)

    def change():
        root = lane.service.data_dir/"discovery"/lane.bot_id
        path = root/f"{fx.DAYS[0]}.json"
        d = json.loads(path.read_text())["data"]
        d["market"][fx.CODE]["CHANGE_RATE"] = 20
        path.write_text(json.dumps(dict(data=d, digest=sc._hash(d))))

    turn(lane, ask(), change)
    state = lane.snapshot()
    assert state["events"][-1]["action"] == "market_evidence_failed" and not state["frontier"]["sector_checks"]
    assert not state["frontier"]["stopped"] and not state["lease"]


def test_original_protocol_cannot_acquire_new_capabilities_or_change_prompt(tmp_path):
    lane = prepared(tmp_path, paired_frame, worker.PublicDistributionPlan)
    fx.advance(lane, 1, None)
    assert "cross_market" not in turn(lane, ask())
    assert "sector_checks" not in lane.snapshot()["frontier"]
    assert lane.snapshot()["events"][-1]["action"] == "incomplete"


@pytest.mark.parametrize("plan", [PLAN, worker.PublicDistributionPlan])
def test_q1_uses_its_own_interval_without_subtraction_or_inventing_a_baseline(tmp_path, monkeypatch, plan):
    monkeypatch.setattr(fx, "DAYS", [date(2026, 4, day) for day in range(20, 24)])

    def quarter(_, pending):
        pending["sources"]["quarters"] = sc._hash({})
        pending["rows"][fx.CODE].update(period="2026-03-31")

    lane = prepared(tmp_path, quarter, plan)
    assert fx.advance(lane, 1, None)
    if plan is PLAN:
        turn(lane, ask({"quarter_floor": "positive"}))
        outcome, = lane.snapshot()["frontier"]["sector_checks"]
        assert outcome["boards"]["A"]["codes"] == [fx.CODE]
        assert outcome["boards"]["B"]["counts"] == [6, 0, 6, 0]
    p = fx.step(lane, fx.pick("A"))
    v = p["release_survey"]["outlook"]
    assert v.get("first_quarters") == ({"A": 1} if plan is PLAN else None)
    assert v["quarters"] == {}
    x = fx.step(lane, sc.MemberStudy(selection=dict(subject=fx.CODE, question="核实预告"), reason="查实绩"))
    assert x["release_survey"]["outlook"]["quarter_ranges"] == ({fx.CODE: [100, 130]} if plan is PLAN else {})
    assert "quarter_comparison" not in finalize(lane)["release_survey"]
    f, = lane.snapshot()["frontier"]["forecasts"]
    assert "implied_quarter" not in f["entry"]
    assert f["entry"].get("first_quarter") == ("positive" if plan is PLAN else None)


def test_no_result_can_be_derived_from_different_evidence(tmp_path):
    lane = prepared(tmp_path, paired_frame, PLAN)
    fx.advance(lane, 1, None)
    with lane.service.connect(write=True) as db:
        with lane._book(db)._transaction() as s:
            s["frontier"]["pending_guidance"]["A"][fx.CODE]["low"] = 50
    turn(lane, ask())
    s = lane.snapshot()
    assert s["events"][-1]["action"] == "market_evidence_failed" and not s["frontier"]["sector_checks"]


@pytest.mark.parametrize("damage", ["question", "same_count", "event"])
def test_bad_cross_reference_does_not_replace_the_company_record(tmp_path, monkeypatch, damage):
    lane = prepared(tmp_path, paired_frame, PLAN)
    fx.advance(lane, 1, None)
    turn(lane, ask())
    fx.step(lane, fx.pick("A"))
    fx.step(lane, sc.MemberStudy(reason="核对", selection=dict(subject=fx.CODE, question="回款")))
    finalize(lane)
    original = read(lane, monkeypatch)
    with lane.service.connect(write=True) as db:
        with lane._book(db)._transaction() as s:
            row = s["frontier"]["sector_checks"][0]
            if damage == "question":
                row["match"] = {"today": "positive"}
            elif damage == "same_count":
                row["boards"]["A"]["codes"] = ["000001.SZ"]
            else:
                s["events"] = [r for r in s["events"] if r["action"] != "sector_comparison"]
    data = read(lane, monkeypatch)
    assert data["allocation"]["checks"] is None and data["allocation"]["directions"] == original["allocation"]["directions"]
    assert original["items"] == data["items"]
    before = lane.snapshot()["used"]
    with lane.service.connect(write=True) as db:
        assert not lane._book(db).claim()
    after = lane.snapshot()
    assert after["used"] == before and after["events"][-1]["action"] == "invalid_sector_history"
    assert worker.history(lane.service, lane.bot_id)["status"] == "incomplete"
