"""Public shadow book with controlled decisions and no live account or network."""
from datetime import date
import json

import pytest

from trade_compass_agent.bots.models import CreateBot
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.evaluation import discovery_market as market
from trade_compass_agent.evaluation import discovery_schedule as sc
from trade_compass_agent.evaluation import discovery_shadow as shadow
from trade_compass_agent.evaluation.discovery_bot import BotDiscovery
from trade_compass_agent.evaluation.discovery_frontier import HoldingSnapshot

CODE = "000000.SZ"
SPEC = dict(group="pb", bins=2, match={"today": "positive"})
DAYS = [date(2026, 1, i) for i in range(5, 9)]
SIGNALS = [dict(kind=kind, subject=key, threshold=value, until=str(DAYS[-1]), question="分化是否扩大")
           for kind, key, value in [("breadth", "B", 75), ("lag", CODE, 1)]]


def lane_at(root, plan_type=sc.FrontierPlan, **options):
    service = BotService(root/"data", root/"memory")
    bot = service.create(CreateBot(name="研究", instructions="研究", request_id="multi-test"))
    plan = plan_type(sessions=DAYS[1:], topics={}, batch_seconds=120, holdings_scope="demo", **options)
    feed = service.data_dir/"discovery"/bot["id"]
    feed.mkdir(parents=True)
    for index, day in enumerate(DAYS):
        rows = {}
        for i in range(18):
            code = f"{i:06}.SZ"
            rate = 2 if i or index < 2 else 0 if index == 2 else 10
            rows[code] = dict(BOARD_NAME="ABC"[i//6], CHANGE_RATE=rate, CLOSE_PRICE=10, PE_TTM=8,
                              PB_MRQ=i+1, SECUCODE=code, TRADE_DATE=str(day))
        data = dict(day=str(day), period="2025-09-30", captured=str(day), market=rows, notices={},
                    finance={CODE: dict(SECUCODE=CODE, NOTICE_DATE="2025-10-20", UPDATE_DATE="2025-10-20",
                                        REPORTDATE="2025-09-30", YSTZ=10, SJLTZ=12)})
        (feed/f"{day}.json").write_text(json.dumps(dict(data=data, digest=sc._hash(data))))
    return BotDiscovery(service, bot["id"], plan)


def advance(lane, i, symbols=(CODE,), scope="demo"):
    positions = HoldingSnapshot(scope=scope, day=DAYS[i], symbols=symbols) if symbols is not None else None
    return shadow.advance_shadow(lane, DAYS[0], date(2025, 9, 30), DAYS[i],
                                 online=True, adaptive=True, positions=positions)


def step(lane, answer, success=True):
    with lane.service.connect(write=True) as db:
        book = lane._book(db)
        token, packet = book.claim()
        assert book.start(token)
        expansion = None
        if "market" in packet and answer.selection and answer.selection.subject in packet["summaries"]:
            expansion = market.expand(lane.service.data_dir/"discovery"/lane.bot_id, packet,
                                      answer.selection.subject, book.snapshot())
        assert book.finish(token, answer, expansion=expansion) is success
        return packet


def pick(board, **kw):
    return sc.Agenda(reason="独立反证", selection=dict(subject=board, question="估值", test=SPEC), **kw)


def pause(lane):
    step(lane, sc.MemberStudy(reason="检验盈利", selection=dict(subject=CODE, question="现金流")))
    step(lane, sc.FrontierStudy(action="next_observation", question="增长", verdict="unresolved",
                                change_reason="待查", signal="none", method="earnings", why_now="新证据",
                                alternative="周期", falsifier="利润回落", attention="silent", reason="待财报",
                                evidence=[f"{DAYS[1]}/{CODE}"], forecast=dict(sessions=2, probability=0.7),
                                watch=dict(kind="new_report", on_hit="复算", until="2026-05-01",
                                           on_expiry="review")))


STOP = sc.Agenda(reason="其余无独立问题", selection=None)


def test_replan_after_wait_restart_stop_and_prospective_scoring(tmp_path):
    lane = lane_at(tmp_path)
    assert advance(lane, 1)
    step(lane, pick("A", shortlist=["C"], signals=SIGNALS))
    pause(lane)
    lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
    p = step(lane, pick("B"))
    assert set(p["summaries"]) == {"B", "C"} and p["frontier"]["shortlist"] == ["C"]
    assert p["calibration"]["earnings/2"]["pending"] == 1
    step(lane, sc.MemberStudy(reason="已证伪", selection=None))
    p = step(lane, STOP)
    assert set(p["summaries"]) == {"C"} and len(p["frontier"]["history"]) == 2
    with lane.service.connect(write=True) as db:
        assert lane._book(db).claim() is None
    assert advance(lane, 2) and not advance(lane, 2)
    p = step(lane, STOP)
    assert {h["kind"] for h in p["frontier"]["hits"]} == {"breadth", "lag"}
    assert p["calibration"]["earnings/2"]["n"] == 0
    assert advance(lane, 3)
    p = step(lane, STOP)
    assert p["frontier"]["hits"] == []
    assert p["calibration"]["earnings/2"]["brier"] == pytest.approx(.09)
    assert lane.snapshot()["frontier"]["forecasts"][0]["excess_pp"] == pytest.approx(5.96)


def test_missing_positions_not_removed_or_replayed(tmp_path):
    lane = lane_at(tmp_path)
    with pytest.raises(ValueError):
        advance(lane, 1, scope="other")
    assert advance(lane, 1)
    with pytest.raises(ValueError):
        advance(lane, 1, symbols=())
    step(lane, sc.Agenda(reason="等待", selection=None, signals=SIGNALS))
    assert advance(lane, 2, symbols=None)
    p = step(lane, STOP)
    assert p["frontier"]["holdings"] is None and len(p["frontier"]["hits"]) == 1
    assert advance(lane, 3, symbols=())
    assert step(lane, STOP)["frontier"]["hits"] == []
    assert lane.snapshot()["frontier"]["signals"][1]["state"] == "removed"


def test_invalid_agenda_and_revisit(tmp_path):
    lane = lane_at(tmp_path)
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(reason="无增量", selection=None))
    step(lane, pick("A"), False)
    assert lane.snapshot()["events"][-1]["action"] == "invalid_direction"


def test_missing_frozen_peer_does_not_improve_score(tmp_path):
    lane = lane_at(tmp_path)
    advance(lane, 1)
    step(lane, pick("A"))
    pause(lane)
    step(lane, STOP)
    path = lane.service.data_dir/"discovery"/lane.bot_id/f"{DAYS[2]}.json"
    data = json.loads(path.read_text())["data"]
    del data["market"]["000001.SZ"]
    path.write_text(json.dumps(dict(data=data, digest=sc._hash(data))))
    advance(lane, 2)
    row = step(lane, STOP)["calibration"]["earnings/2"]
    assert row == dict(gaps=1, pending=0, n=0, brier=None)


@pytest.mark.parametrize("signals", [[SIGNALS[0]]*2, [dict(SIGNALS[1], subject="111111.SZ")],
                                     [dict(SIGNALS[0], until="2026-01-06")]])
def test_no_partial_registration_or_unauthorized_holding(tmp_path, signals):
    lane = lane_at(tmp_path)
    advance(lane, 1)
    step(lane, sc.Agenda(reason="复核", selection=None, signals=signals), False)
    state = lane.snapshot()
    assert state["events"][-1]["action"] == "invalid_agenda" and not state["frontier"]["signals"]


def test_revocation_stops_pending_forecast_and_alert(tmp_path):
    lane = lane_at(tmp_path)
    advance(lane, 1)
    step(lane, pick("A", signals=SIGNALS))
    pause(lane)
    lane.revoke()
    state = lane.snapshot()["frontier"]
    assert all(x["state"] == "revoked" for x in state["signals"]+state["forecasts"])
    with pytest.raises(PermissionError):
        advance(lane, 2)


def test_first_market_can_stop_with_no_calls_after_restart(tmp_path):
    lane = lane_at(tmp_path)
    advance(lane, 1)
    step(lane, STOP)
    lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
    assert not advance(lane, 1)
    with lane.service.connect(write=True) as db:
        assert lane._book(db).claim() is None
    assert lane.snapshot()["used"] == 1


def marginal_study(**kwargs):
    defaults = dict(action="close", question="增长", verdict="weakens", change_reason="未达预期",
                    signal="none", method="earnings", why_now="核实", alternative="周期",
                    falsifier="利润回落", attention="silent", reason="无法进一步区分",
                    evidence=[f"{DAYS[1]}/{CODE}"], marginal_value="无进一步证据")
    return sc.MarginalStudy(**(defaults | kwargs))


@pytest.mark.parametrize("predicted", [False, True])
def test_marginal_learning_and_stop_after_restart(tmp_path, predicted):
    lane = lane_at(tmp_path, sc.MarginalPlan, observation_sessions=2)
    advance(lane, 1)
    step(lane, pick("A", shortlist=["B"]))
    step(lane, sc.MemberStudy(reason="盈利", selection=dict(subject=CODE, question="现金流")))
    choice = dict(forecast=dict(probability=.7, sessions=2)) if predicted else dict(abstain="无依据")
    p = step(lane, marginal_study(**choice))
    assert p["value_review"]["calls"] == 2
    assert p["online"]["pricing"]["required_eps"]["compression"]["flat"] == pytest.approx(1.5625)
    lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
    p = step(lane, sc.marginal.Reopen(decision="stop", reason="无新证据"))
    assert "market" not in p and "summaries" not in p and "breadth" not in p["frontier"]
    assert p["checkpoint"]["candidates"].keys() == {"B"}
    assert p["value_review"]["calls"] == 3 and p["value_review"]["finished"] == 1
    assert lane.snapshot()["frontier"]["stopped"]
    key = ("forecast" if predicted else "abstained")+"/earnings/2"
    advance(lane, 2)
    assert step(lane, STOP)["value_review"]["feedback"][key] == {"states": {"pending": 1}}
    advance(lane, 3)
    p = step(lane, STOP)
    row = p["value_review"]["feedback"][key]
    assert row["median_excess_pp"] == pytest.approx(5.96)
    if predicted:
        assert row["brier_vs_half"] == pytest.approx(-.16) and row["bias"] == pytest.approx(-.3)
    else:
        assert "brier_vs_half" not in row and not p["calibration"]


def test_reopen_requires_case_and_keeps_visited_boards_out(tmp_path):
    lane = lane_at(tmp_path, sc.MarginalPlan)
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(selection=None, reason="证伪"))
    with pytest.raises(ValueError):
        sc.marginal.Reopen(decision="continue", reason="还有行业")
    step(lane, sc.marginal.Reopen(decision="continue", reason="新风险", different_evidence="新公告",
                                  decision_change="撤销增长假设"))
    p = step(lane, pick("C"))
    assert p["reopened"]["different_evidence"] == "新公告" and set(p["summaries"]) == {"B", "C"}
    with pytest.raises(ValueError):
        marginal_study()
    with pytest.raises(ValueError):
        marginal_study(abstain="无依据", forecast=dict(probability=.5, sessions=1))


def report(org, n, eps, day="2026-01-05"):
    return dict(stockCode="000000", market="SHENZHEN", publishDate=day, orgCode=org,
                infoCode="AP"+str(n), predictNextYearEps=eps)


def test_estimate_receipt_and_independent_value(tmp_path, monkeypatch):
    lane = lane_at(tmp_path, sc.MarginalPlan)
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(selection=dict(subject=CODE, question="核实预期"), reason="核实"))
    rows = [report("1", 1, 1), report("2", 2, 3), report("1", 3, 9, "2026-01-04")]
    payload = dict(currentYear=2026, hits=3, data=rows)

    def estimates(code, day, view):
        return sc.marginal.compare(payload, code, day, date(2026, 1, 1), view)

    monkeypatch.setattr(sc.marginal, "estimates", estimates)
    step(lane, marginal_study(action="fetch", tool="analyst_eps",
                              needs=dict(analyst_eps=dict(field="next_year_eps", decision="修正"))))
    assert sc.online.fulfill(lane)
    key = f"{DAYS[1]}/{CODE}/online/analyst_eps"
    p = step(lane, marginal_study(evidence=[key], abstain="财年不匹配"))
    receipt = json.loads(p["disclosures"][key]["text"])
    assert receipt["result"]["median_eps"] == 2 and receipt["result"]["price_to_median_eps"] == 5
    assert receipt["result"]["institutions"] == 2 and "analyst_eps" not in p["online"]["tools"]
    assert p["value_review"]["tools"] == 1 and not lane.snapshot()["research_outcomes"][-1]["supported"]
    v = {"本日": {"SECUCODE": CODE, "CLOSE_PRICE": 10}}
    payload["currentYear"] = 2027
    assert estimates(CODE, DAYS[1], v)["gap"] == "ambiguous_forecast_year"
    payload["currentYear"] = 2026
    for change in [dict(stockCode="123456"), dict(market="SHANGHAI"), dict(publishDate=str(DAYS[1]))]:
        rows[0] = report("1", 1, 1) | change
        with pytest.raises(ValueError):
            estimates(CODE, DAYS[1], v)


def test_marginal_cannot_claim_authority_in_an_older_book(tmp_path, monkeypatch):
    lane = lane_at(tmp_path)
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(selection=dict(subject=CODE, question="预期"), reason="核实"))
    monkeypatch.setattr(sc.marginal, "estimates", lambda *a: pytest.fail("must not fetch"))
    answer = sc.FrontierStudy(method="valuation", action="fetch", tool="analyst_eps",
                              reason="检验", alternative="错价", question="验证", falsifier="低于预期",
                              verdict="unresolved", change_reason="缺少材料", signal="none", attention="silent",
                              why_now="核实", evidence=[f"{DAYS[1]}/{CODE}"],
                              needs=dict(analyst_eps=dict(field="next_year_eps", decision="调整判断")))
    p = step(lane, answer, False)
    assert "analyst_eps" not in p["online"]["tools"]
    assert not sc.online.fulfill(lane)


def test_marginal_invalid_reopening_is_not_a_deliberate_stop(tmp_path):
    lane = lane_at(tmp_path, sc.MarginalPlan)
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(selection=None, reason="没有新事实"))
    step(lane, STOP, False)
    assert not lane.snapshot()["frontier"]["stopped"]
    assert lane.snapshot()["events"][-1]["action"] == "invalid_reopening"


def test_analyst_sample_loss_and_conflict_are_not_positive_multiples():
    view = {"本日": {"SECUCODE": CODE, "CLOSE_PRICE": 10}}
    data = dict(currentYear=2026, hits=2, data=[report("1", 1, -1), report("2", 2, -3)])
    result = sc.marginal.compare(data, CODE, DAYS[1], date(2026, 1, 1), view)
    assert result["median_eps"] == -2 and result["price_to_median_eps"] is None
    data["data"][0]["orgCode"] = "2"
    assert sc.marginal.compare(data, CODE, DAYS[1], date(2026, 1, 1), view)["gap"] == "conflicting_same_day_estimates"


def coverage_lane(path):
    lane = lane_at(path, sc.CoveragePlan)
    feed = lane.service.data_dir/"discovery"/lane.bot_id/f"{DAYS[1]}.json"
    data = json.loads(feed.read_text())["data"]
    data["notices"] = {"AN"+"1"*18: dict(title="经营数据", codes=[dict(stock_code="000006")], eiTime=str(DAYS[1])),
                       "AN"+"2"*18: dict(title="次日入库", codes=[dict(stock_code="000012")], eiTime=str(DAYS[2]))}
    feed.write_text(json.dumps(dict(data=data, digest=sc._hash(data))))
    advance(lane, 1)
    return lane


def test_stop_challenge_is_bound_and_consumed_once(tmp_path):
    lane = coverage_lane(tmp_path)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(selection=None, reason="无增量"))
    step(lane, sc.marginal.Reopen(decision="stop", reason="其余假设重复"))
    assert not lane.snapshot()["frontier"]["stopped"]
    lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
    p = step(lane, sc.marginal.Challenge(decision="continue", reason="新公告", different_evidence="产销",
                                        decision_change="核对需求", board="B", subject="000006.SZ"))
    assert p["bulletins"] == {"B": {"000006.SZ": ["经营数据"]}}
    assert step(lane, pick("B"))["reopened"]["subject"] == "000006.SZ"
    step(lane, sc.MemberStudy(selection=None, reason="已解释"))
    step(lane, sc.marginal.Reopen(decision="stop", reason="无新证据"))
    s = lane.snapshot()
    assert s["frontier"]["stopped"] and sum(e["action"] == "bulletin_review" for e in s["events"]) == 1


@pytest.mark.parametrize("valid", [False, True])
def test_initial_stop_challenge_cannot_fabricate_a_subject(tmp_path, valid):
    lane = coverage_lane(tmp_path)
    step(lane, STOP)
    assert not lane.snapshot()["frontier"]["stopped"]
    response = sc.marginal.Challenge(decision="stop", reason="无增量") if valid else sc.marginal.Challenge(
        decision="continue", reason="有增量", different_evidence="新事实", decision_change="核实",
        board="B", subject="000009.SZ")
    step(lane, response, valid)
    assert lane.snapshot()["frontier"]["stopped"] is valid


def test_gap_research_restart_and_calibration(tmp_path):
    lane = lane_at(tmp_path, sc.GapPlan, observation_sessions=2)
    advance(lane, 1)
    packet = step(lane, pick("A", shortlist=["B"]))
    assert packet["gap_research"]["pairs"]["A"] == [1, 0, 0]
    assert packet["gap_research"]["feedback"] == []
    step(lane, sc.MemberStudy(reason="盈利", selection=dict(subject=CODE, question="现金流")))
    fields = marginal_study(abstain="期限不一致").model_dump()
    with pytest.raises(ValueError):
        sc.GapStudy(**fields)
    thesis = dict(verdict="uncertain", implied="保价", variant="缺乏反证", catalyst="订单", invalidate="回款")
    step(lane, sc.GapStudy(**fields, expectation=thesis))
    lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
    step(lane, sc.marginal.Reopen(decision="stop", reason="无新证据"))
    for i, state in [(2, "pending"), (3, "scored")]:
        advance(lane, i)
        group, = step(lane, STOP)["gap_research"]["feedback"]
        assert group["regime"] == "up" and group["verdict"] == "uncertain" and not group["qualified"]
        row = group["outcomes"]["abstained/earnings/2"]
        assert row["states"] == {state: 1} and "brier_vs_half" not in row


def test_paired_forecasts_do_not_mix_issuers_dates_or_forecast_years():
    view = {"本日": {"SECUCODE": CODE, "CLOSE_PRICE": 10}, "revisions_enabled": True}
    data = dict(currentYear=2026, hits=3, data=[report("1", 1, 1, "2026-01-02"),
                                               report("2", 2, 5), report("1", 3, 1.5)])
    def compare():
        return sc.marginal.compare(data, CODE, DAYS[1], date(2026, 1, 1), view)
    assert compare()["revisions"]["median_delta_eps"] == .5
    data["data"][0]["orgCode"] = "3"
    assert compare()["revisions"]["median_delta_eps"] is None
    data["data"][0]["publishDate"] = str(DAYS[1])
    with pytest.raises(ValueError):
        compare()
    data["currentYear"] = 2027
    assert compare()["gap"] == "ambiguous_forecast_year"


@pytest.mark.parametrize("status,verdict,signal,attention", [
    ("observed", "underpriced", "opportunity", "review"),
    ("unavailable", "underpriced", "opportunity", "silent"),
    ("observed", "priced", "opportunity", "silent"),
    ("unavailable", "risk", "risk", "review"),
])
def test_pricing_anchor_does_not_replace_operating_evidence(status, verdict, signal, attention):
    fields = marginal_study(abstain="无概率", signal=signal).model_dump()
    answer = sc.GapStudy(**fields, expectation=dict(verdict=verdict, implied="保价", variant="盈利改善",
                                                   catalyst="订单", invalidate="回款"))
    receipts = {answer.evidence[0]: dict(status=status, tool="valuation"),
                "not_cited": dict(status="observed", tool="analyst_eps")}
    for initial in ("review", "silent"):
        result = dict(attention=initial)
        sc.gap.assess(answer, result, receipts)
        assert result["attention"] == (attention if initial == "review" else "silent")


@pytest.mark.parametrize("cited,amount,qualified", [(True, 42, True), (False, 42, False), (True, 41, False)])
def test_gap_review_requires_two_bound_sources(tmp_path, monkeypatch, cited, amount, qualified):
    lane = lane_at(tmp_path, sc.GapPlan)
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(selection=dict(subject=CODE, question="核实盈利"), reason="盈利与估值分离"))
    monkeypatch.setattr(sc.marginal, "estimates", lambda *args: dict(fiscal_year=2027, sample=[["1", "2026-01-03",
                                                                                             "AP123", 2]]))
    monkeypatch.setattr(sc.online, "_load", lambda *args: [
        dict(SECUCODE=CODE, REPORT_DATE="2025-09-30", NOTICE_DATE="2025-10-20",
             UPDATE_DATE="2025-10-20", KCFJCXSYJLR=42)])
    base = f"{DAYS[1]}/{CODE}"
    evidence = [base]
    for tool, field in [("analyst_eps", "next_year_eps"), ("quality", "KCFJCXSYJLR")]:
        fields = marginal_study(action="fetch", tool=tool, evidence=evidence,
                                needs={tool: dict(field=field, decision="验证")}).model_dump()
        step(lane, sc.GapStudy(**fields))
        assert sc.online.fulfill(lane)
        evidence.append(base+"/online/"+tool)
    fields = marginal_study(evidence=evidence if cited else evidence[-1:], abstain="期限不同",
                            fact=dict(field="KCFJCXSYJLR", value=amount, period="2025-09-30"),
                            growth_pct=12, attention="review", signal="opportunity").model_dump()
    step(lane, sc.GapStudy(**fields, expectation=dict(verdict="underpriced", implied="持平",
                                                     variant="增量", catalyst="财报", invalidate="回落")))
    row, = lane.snapshot()["frontier"]["forecasts"]
    assert row["qualified"] is qualified
    assert row["verdict"] == "underpriced" and row["probability"] is None


def peer_final(code):
    fields = marginal_study(abstain="期限错位", evidence=[f"{DAYS[1]}/{code}"]).model_dump()
    return sc.GapStudy(**fields, expectation=dict(verdict="uncertain", implied="保价", variant="成本",
                                                 catalyst="下一期", invalidate="现金流"))


@pytest.mark.parametrize("count", [0, 1, 3, 6])
def test_peer_chain_restart_exhaustion_and_learning(tmp_path, count):
    lane = lane_at(tmp_path, sc.PeerPlan, observation_sessions=2)
    advance(lane, 1)
    step(lane, pick("A"))
    order = []
    for i in range(count):
        code = f"{i:06}.SZ"
        packet = step(lane, sc.MemberStudy(selection=dict(subject=code, question="分歧"), reason="独立证据"))
        assert [x["subject"] for x in packet["peer_reviews"]] == order
        assert not set(packet["summaries"]).intersection(order)
        assert set(step(lane, peer_final(code))["disclosures"]) == {f"{DAYS[1]}/{code}"}
        order.append(code)
        lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
        assert not advance(lane, 1)
    if count < 6:
        step(lane, sc.MemberStudy(selection=None, reason="没有新问题"))
    step(lane, sc.marginal.Reopen(decision="stop", reason="剩余市场无新证据"))
    book = lane.snapshot()["frontier"]
    assert len(book["history"]) == 1 and len(book["forecasts"]) == count
    row, = book["comparisons"]
    assert row["order"] == order and len(row["skipped"]) == 6-count
    advance(lane, 2)
    report, = step(lane, STOP)["peer_feedback"]
    assert report["states"] == {"pending": 1} and not report["cohorts"]
    advance(lane, 3)
    report, = step(lane, STOP)["peer_feedback"]
    assert report["states"] == {"scored": 1}
    assert report["paired_boards"] == int(count > 1)
    assert sum(x["n"] for x in report["cohorts"].values()) == 6
    if count > 1:
        assert report["median_additional_minus_first_pp"] == pytest.approx(-5.96)


def test_peer_cannot_reselect_or_score_incomplete_comparison(tmp_path):
    lane = lane_at(tmp_path, sc.PeerPlan)
    advance(lane, 1)
    step(lane, pick("A"))
    choose = sc.MemberStudy(selection=dict(subject=CODE, question="核实"), reason="独立")
    step(lane, choose)
    step(lane, peer_final(CODE))
    step(lane, choose, False)
    assert lane.snapshot()["events"][-1]["action"] == "invalid_selection"
    assert len(lane.snapshot()["frontier"]["forecasts"]) == 1
    book = dict(comparisons=[dict(state="pending", due=1, sessions=1, factors={CODE: 1.})])
    sc.peers.advance(book, {}, 1, "2026-01-07")
    assert sc.peers.feedback(book)[0]["states"] == {"gap": 1}


@pytest.mark.parametrize("code,restricted", [(CODE, False), ("000001.SZ", True)])
def test_peer_watch_menu_requires_issuer_report(tmp_path, code, restricted):
    lane = lane_at(tmp_path, sc.PeerPlan)
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(selection=dict(subject=code, question="业绩"), reason="核查"))
    a = peer_final(code).model_dump()
    a.update(action="next_observation", watch=dict(kind="new_report", until="2026-04-30",
                                                  on_hit="核验现金流", on_expiry="expire"))
    packet = step(lane, sc.GapStudy(**a), not restricted)
    if restricted:
        assert packet["watch_options"] == ["new_filing", "close"]
        assert lane.snapshot()["events"][-1]["action"] == "invalid_watch"
    else:
        assert "watch_options" not in packet
        assert lane.snapshot()["topics"]["new/"+code]["watch"]["state"] == "waiting"


@pytest.mark.parametrize("other", ["B", "A"])
def test_competing_direction_requires_available_board_and_goes_to_gate(tmp_path, other):
    lane = lane_at(tmp_path, sc.BalancedPlan)
    advance(lane, 1)
    step(lane, pick("A"))
    first = step(lane, sc.MemberStudy(selection=dict(subject=CODE, question="核实"), reason="现金流"))
    assert "outside" not in first
    step(lane, peer_final(CODE))
    lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
    answer = sc.PeerChoice(reason="同行都在重复同一判断", selection=None,
                           outside_board=other, decision_test="有订单增量才会改变判断")
    p = step(lane, answer, other == "B")
    assert set(p["outside"]) == {"B", "C"} and CODE not in p["summaries"]
    if other == "A":
        assert lane.snapshot()["events"][-1]["action"] == "invalid_alternative"
    else:
        gate = step(lane, sc.marginal.Reopen(reason="成本较高", decision="stop"))
        assert "B" in gate["checkpoint"]["candidates"]


def test_issuer_in_disclosure_inspection_requires_opened_board(tmp_path):
    lane = lane_at(tmp_path, sc.ExpectationPlan)
    feed = lane.service.data_dir/"discovery"/lane.bot_id/f"{DAYS[1]}.json"
    data = json.loads(feed.read_text())["data"]
    data["notices"] = {"AN"+"1"*18: dict(title="经营快报", codes=[dict(stock_code="000006")],
                                       columns=[dict(column_code="001002004002")], eiTime=str(DAYS[1])),
                       "AN"+"2"*18: dict(title="次日入库", codes=[dict(stock_code="000012")], eiTime=str(DAYS[2]))}
    feed.write_text(json.dumps(dict(data=data, digest=sc._hash(data))))
    advance(lane, 1)
    decision = sc.competition.CatalogueDecision
    common = dict(reason="查证预告", board="B", different_evidence="利润快报", decision_change="下调则放弃")
    first = step(lane, STOP)
    assert first["disclosure_counts"] == {"B": [1, 0, 0, 1]}
    directory = step(lane, decision(decision="inspect", **common))
    assert directory["filing_directory"] == first["disclosure_counts"] and directory["bulletins"] == {}
    lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
    packet = step(lane, decision(decision="continue", subject="000006.SZ", **common))
    assert packet["filing_directory"] == {} and packet["bulletins"] == {"B": {"000006.SZ": ["经营快报"]}}
    assert step(lane, pick("B"))["reopened"]["subject"] == "000006.SZ"
    p = step(lane, sc.MemberStudy(selection=None, reason="已有预告"))
    assert p["disclosure_types"] == {"000006.SZ": ["flash"]}
    assert p["original_cue"]["board"] == "B"
    step(lane, sc.marginal.Reopen(decision="stop", reason="已解释"))
    assert lane.snapshot()["frontier"]["stopped"]


def test_research_handoff_reaches_independent_gate_and_next_selection(tmp_path):
    lane = lane_at(tmp_path, sc.ExpectationPlan)
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(selection=dict(subject=CODE, question="新事实"), reason="现金流"))
    discovery = step(lane, peer_final(CODE))
    assert {"report_index", "profit_guidance", "price_path"} <= discovery["online"]["tools"].keys()
    answer = sc.PriorityChoice(selection=None, preference="switch", outside_board="C",
                               alternative_question="存货减值是否已反映", reason="同行已验证", decision_test="扣非扭亏")
    p = step(lane, answer)
    assert p["industry_cost"]["issuers"] == 1 and p["industry_cost"]["calls"] == 3
    lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
    gate = step(lane, sc.marginal.Reopen(reason="验证减值", decision="continue", different_evidence="库存",
                                        decision_change="库存见顶"))
    assert gate["handoff"]["alternative"] == "C" and gate["handoff"]["question"] == answer.alternative_question
    assert step(lane, pick("B"))["handoff"] == gate["handoff"]
    assert [v["board"] for v in lane.snapshot()["frontier"]["history"]] == ["A"]


def test_directory_forbids_reinspect_or_unopened_company():
    book = dict(filing_types={"B": {"x": []}, "C": {"y": []}}, bulletins={"B": {"x": ["a"]}, "C": {"y": ["b"]}})
    topic = dict(inspected=["B"], summaries={"B": [], "C": []})
    opts = dict(reason="分歧", different_evidence="收入", decision_change="检验")
    for answer in [sc.competition.CatalogueDecision(decision="inspect", board="B", **opts),
                   sc.competition.CatalogueDecision(decision="continue", board="C", subject="y", **opts)]:
        assert not sc.competition.accepts(answer, topic, book)


def test_survey_from_no_bulletins_to_issuer_to_next_market_and_calibration(tmp_path):
    lane = lane_at(tmp_path, sc.SurveyPlan, observation_sessions=2)
    path = lane.service.data_dir/"discovery"/lane.bot_id/f"{DAYS[1]}.json"
    current = json.loads(path.read_text())["data"]
    first, day = str(DAYS[0]), str(DAYS[1])
    from trade_compass_agent.ops.trading_calendar import prev_trading_day
    start = str(prev_trading_day(DAYS[0]))
    r = dict(subject=CODE, period="2025-12-31", guidance="2026-01-03", issued=first, visible=first,
             low=10, high=20, actual=25)
    current["release_survey"] = dict(day=day, first=first, status="observed", reports=1, gaps={},
                                     sources={"reports": "a", r["period"]: "b"}, matched={CODE: r})
    current["repricing"] = dict(day=day, first=start, status="observed", sources={d: "c" for d in (day, first, start)},
                                gaps={"missing_session": 16}, rows={
                                    CODE: dict(board="A", price=-1, multiple=-10, implied=10),
                                    "000006.SZ": dict(board="B", price=0, multiple=100, implied=-50)})
    path.write_text(json.dumps(dict(data=current, digest=sc._hash(current))))
    assert advance(lane, 1)
    test = dict(group="window_return", bins=2, where={"implied_change": "positive"}, match={"guidance_gap": "positive"})
    packet = step(lane, sc.SurveyAgenda(reason="时间错位", selection=dict(subject="A", question="实绩", test=test)))
    assert packet["release_survey"]["changes"] == {"A": [1, -1, 1, 0, 1], "B": [1, 0, 0, 1, 0]}
    assert packet["release_survey"]["sectors"]["A"] == [1, 1, 0, 0, 0]
    lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
    packet = step(lane, sc.SurveyMembers(reason="有独立性", selection=dict(subject=CODE, question="现金验证")))
    assert packet["release_survey"]["moves"] == {CODE: [-1, -10, 10]}
    assert packet["calculations"][0]["eligible"] == 1
    assert packet["calculations"][0]["centers"]["guidance_gap"] == 25
    packet = step(lane, peer_final(CODE))
    assert packet["release_survey"]["matched_report"] == r
    assert packet["release_survey"]["price_response"]["gap"] == "insufficient_price_history"
    assert packet["online"]["targets"]["cash_yoy"]["NETCASH_OPERATE"][0].startswith(r["period"])
    answer = sc.SurveyPriority(selection=None, preference="stop", outside_board="B", decision_test="重复",
                               reason="没有不同的解释", alternative_question="低基数效应")
    follow = step(lane, answer)
    assert set(follow["release_survey"]["changes"]) == {"B"} and not follow["release_survey"]["moves"]
    gate = step(lane, sc.marginal.Reopen(decision="stop", reason="依据不足"))
    assert gate["release_survey"]["changes"] == {"B": [1, 0, 0, 1, 0]}
    assert lane.snapshot()["frontier"]["forecasts"][0]["entry"] == dict(matched=True, bulletin=False,
                                                                         pricing="up_discount")
    for i, state in [(2, "pending"), (3, "scored")]:
        assert advance(lane, i)
        view = step(lane, STOP)["release_survey"]
        assert not view["changes"] and view["movement"]["status"] == "unavailable"
        cohort, = view["prior"]["pricing/up_discount"].values()
        assert cohort["states"] == {state: 1}
        assert ("median_excess_pp" in cohort) == (i == 3)
        assert "brier_vs_half" not in cohort
