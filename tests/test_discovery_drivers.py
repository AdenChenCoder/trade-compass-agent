"""Public issuer evidence is gathered independently of any private ledger."""
from hashlib import sha256
import json

import pytest

import test_discovery_frontier as fx
from test_discovery_choices import read
from test_discovery_outlook import prepared
from test_discovery_portfolio import write_ledger
from test_discovery_recurring import paired_frame
from test_discovery_sections import request
from test_discovery_sectors import turn
from trade_compass_agent.bots import discovery as worker
from trade_compass_agent.data import announcements
from trade_compass_agent.evaluation import discovery_drivers as drivers
from trade_compass_agent.evaluation import discovery_schedule as sc
from trade_compass_agent.runtime import pdf_evidence


DAY = str(fx.DAYS[1])
CODES = [fx.CODE, "000001.SZ", "000002.SZ", "000003.SZ"]
ARTICLES = ["AN" + str(n)*18 for n in range(1, 5)]
TEXTS = [
    "原料价格上涨，公司自产产品售价上升，毛利增加。",
    "公司销量增加，原料价格上涨带动销售单价上升。",
    "原料价格上涨导致公司成本上升，毛利减少。",
    "结算周期改变，原料价格下跌，采购成本下降。",
]


def setup_lane(root, monkeypatch, plan=worker.PublicDriverPlan, *, split=False):
    lane = prepared(root, paired_frame, plan)
    for day in fx.DAYS[:2]:
        path = lane.service.data_dir / "discovery" / lane.bot_id / f"{day}.json"
        x = json.loads(path.read_text())["data"]
        x["market"]["000007.SZ"]["BOARD_NAME"] = "A"
        for i, code in enumerate(CODES):
            x["market"][code]["PE_TTM"] = [14, 22, 8, 12][i]
            x["notices"][ARTICLES[i]] = dict(title="经营简报", codes=[dict(stock_code=code[:6])], eiTime=str(day))
        path.write_text(json.dumps(dict(data=x, digest=sc._hash(x))))
    fx.advance(lane, 1, None)
    fx.step(lane, fx.pick("A"))

    def extract(raw, **_):
        i = ARTICLES.index(raw.decode())
        header = f"证券代码：{CODES[i][:6]} 证券简称：样本"
        pages = [dict(page=1, text=header + ("\n列名\n"*888 if split else "")),
                 dict(page=2, text=TEXTS[i])]
        return dict(page_count=2, pages=pages, limitations=[], sha256=sha256(raw).hexdigest())

    monkeypatch.setattr(announcements, "read_announcement_pdf", lambda identifier, **kw: identifier.encode())
    monkeypatch.setattr(pdf_evidence, "extract_pdf", extract)
    return lane


def fetch(lane, i, *, split=False):
    selection = dict(subject=CODES[i], question="原材料变化如何传导")
    fields = dict(selection=selection, reason="核对出厂价格")
    answer = (sc.PriorityChoice(**fields, outside_board="C", decision_test="回收率", preference="deepen",
                                alternative_question="需求改善吗") if i else sc.MemberStudy(**fields))
    screen = fx.step(lane, answer)
    base = f"{DAY}/{CODES[i]}"
    tool = f"pdf/{ARTICLES[i]}"
    opening = fx.step(lane, request(tool, [base]))
    assert "operating_factors" not in opening
    assert sc.online.fulfill(lane)
    if split:
        fx.step(lane, request(tool+"/2", [base+"/online/"+tool]))
        assert sc.online.fulfill(lane)
    return screen


def finish(i, *, split=False, link=True, **edit):
    code = CODES[i]
    tool = "pdf/" + ARTICLES[i] + ("/2" if split else "")
    base = f"{DAY}/{code}"
    info = fx.peer_final(code).model_dump()
    info.update(evidence=[base, base+"/online/"+tool],
                peer_comparison="unused" if code == fx.CODE else None)
    links = [dict(ref=fx.CODE+"#1", common="原料价格变动", difference="合同结算和库存不同")] if link and i else []
    detail = dict(tool=tool, quote=TEXTS[i], page=2, factor="原料价格", measure="price", move="fall" if i == 3 else "rise",
                  effect="pressure" if i == 2 else "benefit", channel="销售单价或采购成本",
                  falsifier="原料采购锁价", links=links)
    return sc.OperatingStudy(**info, drivers=[detail | edit])


def test_disclosed_effects_remain_public_and_local_comparison_is_two_sided(tmp_path, monkeypatch):
    lane = setup_lane(tmp_path, monkeypatch)
    write_ledger(lane.service.data_dir, fx.CODE[:6], CODES[1][:6])
    for i in range(4):
        screen = fetch(lane, i)
        packet = turn(lane, finish(i))
        peers = packet["operating_factors"]["peers"]
        assert {r["subject"] for r in peers.values()} == set(CODES[:i])
        if i:
            assert screen["operating_factors"]["peers"] == peers
        assert not any(w in str(packet) for w in ("private-account", "scope1", "mid_term", "quantity"))
        lane = fx.BotDiscovery(lane.service, lane.bot_id, lane.plan)
        assert not fx.advance(lane, 1, None)
    before = lane.snapshot()
    owner = read(lane, monkeypatch)
    assert len(owner["items"]) == 4 and not any(t["review"] for t in owner["items"])
    assert "operating_comparison" not in owner
    local = worker.portfolio_history(lane.service, lane.bot_id, "scope1")
    current = local["judgment_history"][fx.CODE]
    assert current["status"] == "observed" and current["changes"] == {}
    assert current["study_id"] == local["public_studies"][fx.CODE]["study_id"]
    assert current["tracking"]["delivery"] is None
    view = local["operating_comparison"]
    assert view["status"] == "observed" and len(view["hypotheses"]) == 4
    for study in owner["items"]:
        ref, = study["operating_factors"]
        n = study["operating_factors"][ref]
        assert n["source"]["page"] == 2 and n["source"]["quote"] == TEXTS[CODES.index(study["subject"])]
        assert view["hypotheses"][ref] == dict(n, study_id=study["id"])
    a = view["comparisons"][fx.CODE]
    assert [a[k]["hypotheses"][0]["relation"] for k in CODES[1:]] == ["aligned", "opposed", "uncertain"]
    assert "already_held" in a[CODES[1]]["relative_review"]["blockers"]
    assert a[CODES[1]]["parity"] == dict(status="conditional", required_factor_ratio=22/14, equal_growth_edge="held")
    inverse = view["comparisons"][CODES[1]][fx.CODE]
    assert inverse["parity"] == dict(status="conditional", required_factor_ratio=14/22, equal_growth_edge="peer")
    assert inverse["hypotheses"][0]["held"] == CODES[1]+"#1"
    assert local["positions"][fx.CODE]["advantage"] == local["positions"][fx.CODE]["driver"] == "unverified"
    assert before == lane.snapshot()


def ordinary(i=0):
    return sc.RelativeStudy.model_validate(finish(i).model_dump(exclude={"drivers"}))


@pytest.mark.parametrize("edit", [
    dict(page=1), dict(page=3), dict(quote=TEXTS[2]), dict(factor="客户数量"),
    dict(tool="pdf/" + ARTICLES[1]), dict(quote="原料 价格 上", factor="原料"),
    dict(links=[dict(ref=fx.CODE+"#1", common="同一方向", difference="不同产品")]),
])
def test_same_words_cannot_replace_issuer_page_and_passage(tmp_path, monkeypatch, edit):
    lane = setup_lane(tmp_path, monkeypatch)
    fetch(lane, 0)
    fx.step(lane, finish(0, **edit), success=False)
    assert lane.snapshot()["events"][-1]["action"] == "invalid_driver_evidence"
    assert not read(lane, monkeypatch)["items"]


def test_only_opened_section_binds_and_must_be_cited(tmp_path, monkeypatch):
    lane = setup_lane(tmp_path, monkeypatch, split=True)
    fetch(lane, 0, split=True)
    packet = turn(lane, finish(0, split=True, quote="原料价格上 涨，\n公司自产产品售价上升"))
    assert packet["operating_factors"] == dict(history="available", peers={})
    row, = read(lane, monkeypatch)["items"]
    proof, = row["operating_factors"].values()
    assert proof["source"]["page"] == 2
    fetch(lane, 1, split=True)
    fx.step(lane, finish(1, split=True, tool="pdf/"+ARTICLES[1]), success=False)
    assert lane.snapshot()["events"][-1]["action"] == "invalid_driver_evidence"


@pytest.mark.parametrize("repeat", ["driver", "link"])
def test_repetition_adds_no_support(tmp_path, monkeypatch, repeat):
    lane = setup_lane(tmp_path, monkeypatch)
    fetch(lane, 0)
    fx.step(lane, finish(0))
    fetch(lane, 1)
    answer = finish(1)
    rows = answer.drivers if repeat == "driver" else answer.drivers[0].links
    rows.append(rows[0])
    fx.step(lane, answer, success=False)
    assert lane.snapshot()["events"][-1]["action"] == "invalid_driver_evidence"
    assert len(read(lane, monkeypatch)["items"]) == 1


@pytest.mark.parametrize("plan", [worker.PublicDriverPlan, worker.PublicComparisonPlan])
def test_optional_claims_and_existing_plans(tmp_path, monkeypatch, plan):
    lane = setup_lane(tmp_path, monkeypatch, plan)
    write_ledger(lane.service.data_dir, fx.CODE[:6])
    fetch(lane, 0)
    packet = turn(lane, ordinary())
    new = plan is worker.PublicDriverPlan
    assert ("operating_factors" in packet) == new
    owned, = read(lane, monkeypatch)["items"]
    assert "operating_factors" not in owned
    local = worker.portfolio_history(lane.service, lane.bot_id, "scope1")
    if new:
        assert local["operating_comparison"] == dict(status="no_link", hypotheses={}, comparisons={})
    else:
        assert "operating_comparison" not in local


def test_without_explicit_link_even_a_shared_factor_is_not_a_comparison(tmp_path, monkeypatch):
    lane = setup_lane(tmp_path, monkeypatch)
    write_ledger(lane.service.data_dir, fx.CODE[:6])
    for i in range(2):
        fetch(lane, i)
        fx.step(lane, finish(i, link=False))
    local = worker.portfolio_history(lane.service, lane.bot_id, "scope1")["operating_comparison"]
    assert local["status"] == "no_link" and not local["comparisons"]
    assert len(local["hypotheses"]) == 2
    fetch(lane, 2)
    fx.step(lane, finish(2, effect="mixed"))
    row = worker.portfolio_history(lane.service, lane.bot_id, "scope1")["operating_comparison"]
    link, = row["comparisons"][fx.CODE][CODES[2]]["hypotheses"]
    assert link["relation"] == "uncertain"
    assert drivers.checked(lane.snapshot(), 999, DAY) == {}


@pytest.mark.parametrize("damage", ["driver", "stamp"])
def test_unverified_history_cannot_seed_new_links_or_hide_the_original(tmp_path, monkeypatch, damage):
    lane = setup_lane(tmp_path, monkeypatch)
    write_ledger(lane.service.data_dir, fx.CODE[:6])
    fetch(lane, 0)
    fx.step(lane, finish(0))
    with lane.service.connect(write=True) as db:
        with lane._book(db)._transaction() as s:
            last = s["events"][-1]
            if damage == "driver":
                last["result"]["drivers"][0]["effect"] = "pressure"
            else:
                del last["driver_hash"]
    lane = fx.BotDiscovery(lane.service, lane.bot_id, lane.plan)
    own, = read(lane, monkeypatch)["items"]
    assert own["operating_factors"] is None and own["reason"]
    screen = fetch(lane, 1)
    packet = turn(lane, sc.GapStudy(**fx.peer_final(CODES[1]).model_dump() | dict(evidence=ordinary(1).evidence)))
    assert screen["operating_factors"] == packet["operating_factors"] == dict(history="unverified", peers={})
    assert len(read(lane, monkeypatch)["items"]) == 2
    view = worker.portfolio_history(lane.service, lane.bot_id, "scope1")
    assert view["operating_comparison"] == dict(status="unverified", hypotheses={}, comparisons={})


@pytest.mark.parametrize("i,relation", [(1, "aligned"), (2, "opposed"), (3, "uncertain")])
def test_cross_industry_research_rejoins_locally_after_restart(tmp_path, monkeypatch, i, relation):
    from test_discovery_choices import handoff

    codes = CODES.copy()
    codes[i] = "000012.SZ"
    monkeypatch.setitem(globals(), "CODES", codes)
    lane = setup_lane(tmp_path, monkeypatch)
    write_ledger(lane.service.data_dir, fx.CODE[:6])
    fetch(lane, 0)
    turn(lane, finish(0))
    handoff(lane)
    fx.step(lane, sc.marginal.Reopen(reason="验证成本传导", decision="continue", different_evidence="合同",
                                     decision_change="锁价"))
    fx.step(lane, fx.pick("C"))
    packet = fx.step(lane, sc.MemberStudy(reason="核对成本", selection=dict(subject=codes[i], question="价格传导")))
    assert packet["operating_factors"]["peers"][fx.CODE+"#1"]["board"] == "A"
    fx.step(lane, request("pdf/"+ARTICLES[i], [DAY+"/"+codes[i]]))
    assert sc.online.fulfill(lane)
    answer = finish(i)
    answer.drivers[0].links[0].source_factor = "原料价格"
    answer.drivers[0].links[0].same_variable = True
    turn(lane, answer)
    lane = fx.BotDiscovery(lane.service, lane.bot_id, lane.plan)
    local = worker.portfolio_history(lane.service, lane.bot_id, "scope1")
    assert codes[i] not in local["positions"][fx.CODE]["peers"]
    pair = local["operating_comparison"]["comparisons"][fx.CODE][codes[i]]
    assert pair["hypotheses"][0]["relation"] == relation
    assert pair["parity"]["status"] == "unavailable"
    assert pair["independent"]["advantage"] == "unverified"
    review = pair["relative_review"]
    priced = worker.portfolio_history(lane.service, lane.bot_id, "scope1", cost_bps=50, growth_range=(5, 6))
    decision = priced["operating_comparison"]["comparisons"][fx.CODE][codes[i]]["relative_review"]
    assert decision["scenario_decision"] == ("review_peer" if i == 1 else "blocked")
    assert review["advantage"] == "unverified" and "switching_cost" in review["unresolved"]
    assert ("joint_benefit" in review["blockers"]) == (i != 1)
    assert set(review["invalidate"]) == {fx.CODE, codes[i]}
    grid = pair["independent"]["break_even"]
    assert grid["status"] == "conditional"
    assert pair["transmission"] == {1: "joint_benefit", 2: "opposed", 3: "unverified"}[i]
    spreads = {(r["held_exit"], r["peer_exit"]): r["flat_eps_spread_pp"] for r in grid["scenarios"]}
    assert spreads["unchanged", "compression"] == pytest.approx(-20)
    assert spreads["compression", "unchanged"] == pytest.approx(20)
    ratios = {(r["held_exit"], r["peer_exit"]): r["required_factor_ratio"] for r in grid["scenarios"]}
    assert len(ratios) == 9
    assert ratios["unchanged", "compression"] == pytest.approx(1.25)
    assert ratios["compression", "unchanged"] == pytest.approx(.8)
    assert ratios["unchanged", "unchanged"] == pytest.approx(1)
    assert pair["independent"]["peer"]["other_peers"] == 5
    assert pair["independent"]["peer"]["scenarios"]["compression"]["flat_pct"] == pytest.approx(25)


def test_continuous_cross_industry_dependency_requires_both_filings(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from test_discovery_choices import handoff
    from test_discovery_delivery import execute
    from trade_compass_agent.evaluation import discovery_dependencies as deps

    codes = CODES.copy()
    codes[1] = "000012.SZ"
    monkeypatch.setitem(globals(), "CODES", codes)
    lane = setup_lane(tmp_path, monkeypatch)
    lane.continuous = True
    fetch(lane, 0)
    execute(lane, finish(0, link=False).model_copy(update={"quote": TEXTS[0]}), False)
    handoff(lane)
    fx.step(lane, sc.marginal.Reopen(reason="验证成本传导", decision="continue", different_evidence="合同",
                                     decision_change="锁价"))
    fx.step(lane, fx.pick("C"))
    fx.step(lane, sc.MemberStudy(reason="成本", selection=dict(subject=codes[1], question="价格传导")))
    fx.step(lane, request("pdf/"+ARTICLES[1], [DAY+"/"+codes[1]]))
    assert sc.online.fulfill(lane)
    data = finish(1).model_dump(mode="json")
    data.update(quote=TEXTS[1], depends_on=[dict(subject=fx.CODE, premise="若上游涨价未兑现，则无法支持共同提价")])
    packet = execute(lane, SimpleNamespace(model_dump_json=lambda: json.dumps(data)), False)
    assert packet["comparison_inputs"][fx.CODE]["board"] == "A"
    assert fx.CODE+"#1" in packet["operating_factors"]["peers"]
    state = lane.snapshot()
    deps.verify_links(lane.bot_id, state)
    assert len(state["judgment_links"]) == 1
    legacy = drivers.checked(state, state["index"], DAY)[codes[1]+"#1"]["links"][0]
    assert legacy["relation"] == "uncertain" and legacy["variable_unverified"]


@pytest.mark.parametrize("variable,same", [("销量", True), ("销售价格", False)])
def test_same_passage_is_not_same_driver(monkeypatch, variable, same):
    raw = {"a": dict(board="矿产", factor="销售价格", links=[]),
           "b": dict(board="材料", factor="原料价格", links=[
               dict(ref="a", source_factor=variable, same_variable=same, relation="aligned")])}
    monkeypatch.setattr(drivers, "records", lambda *_: raw)
    link, = drivers.checked({}, 0, DAY)["b"]["links"]
    assert link["relation"] == "uncertain" and link["variable_unverified"]


@pytest.mark.parametrize("measure,expected", [
    ("price", "opposed"), ("volume", "uncertain"), ("other", "uncertain"), (None, "uncertain")])
@pytest.mark.parametrize("board", ["运输", "出口"])
def test_measure_mismatch_overrides_model_confirmation(monkeypatch, measure, expected, board):
    raw = {"a": dict(board="运输", factor="运价", measure="price", links=[]),
           "b": dict(board=board, factor="运费单价", measure=measure, links=[
               dict(ref="a", source_factor="运价", same_variable=True, relation="opposed")])}
    monkeypatch.setattr(drivers, "records", lambda *_: raw)
    link, = drivers.checked({}, 0, DAY)["b"]["links"]
    assert link["relation"] == expected


def test_independent_hurdles_no_invented_exit_multiple():
    from trade_compass_agent.bots.discovery_portfolio import _industry_scenarios, _relative_hurdles

    def side(pe):
        return _industry_scenarios({"a": [0, 0, pe]}, "a")

    assert len(_relative_hurdles(side(15), side(30))["scenarios"]) == 4
    assert _relative_hurdles(side(-1), side(30)) == dict(status="unavailable", scenarios=[])


@pytest.mark.parametrize("gap,valid", [("\n", True), ("\n运输收入 125.00\n", False)])
def test_variable_must_be_contiguous_in_selected_quote(tmp_path, monkeypatch, gap, valid):
    text = "本季度货运单" + gap + "价上升，毛利增加。"
    monkeypatch.setitem(globals(), "TEXTS", [text, *TEXTS[1:]])
    lane = setup_lane(tmp_path, monkeypatch)
    fetch(lane, 0)
    turn(lane, finish(0, factor="货运单价"))
    assert lane.snapshot()["events"][-1]["action"] == ("reviewed" if valid else "invalid_driver_evidence")


@pytest.mark.parametrize("mode", ["fixed", "repeat", "drop", "changed"])
def test_correction_has_one_new_grant_and_no_duplicate_research(tmp_path, monkeypatch, mode):
    broken = "本期运费单\n收入 125.00\n价上升，利润增加。"
    clean = "本期运费单价上升，运输利润增加。"
    monkeypatch.setitem(globals(), "TEXTS", [broken + clean, *TEXTS[1:]])
    lane = setup_lane(tmp_path, monkeypatch)
    fetch(lane, 0)
    invalid = finish(0, factor="运费单价", quote=broken)
    turn(lane, invalid)
    before = lane.snapshot()
    event = before["events"][-1]
    assert event["action"] == "invalid_driver_evidence" and event["correction_pending"]
    assert worker.phase(before) == "pending" and not read(lane, monkeypatch)["items"]
    lane = fx.BotDiscovery(lane.service, lane.bot_id, lane.plan)
    good = finish(0, factor="运费单价", quote=clean)
    answer = {"fixed": good, "repeat": invalid, "drop": ordinary(),
              "changed": finish(0, factor="运输利润", quote=clean)}[mode]
    packet = turn(lane, answer)
    after = lane.snapshot()
    assert packet["driver_correction"]["run_id"] == event["audit"]["run_id"]
    assert not packet["online"]["tools"]
    assert after["used"] == before["used"] + 1
    assert after["docs"] == before["docs"] and not after.get("public_request")
    last = after["events"][-1]
    assert last["audit"]["run_id"] != event["audit"]["run_id"]
    if mode == "fixed":
        assert last["action"] == "reviewed" and last["corrects"] == event["audit"]["run_id"]
        item, = read(lane, monkeypatch)["items"]
        assert item["operating_factors"][fx.CODE+"#1"]["source"]["quote"] == clean
    else:
        assert last["action"] == "invalid_driver_evidence" and not last.get("correction_pending")
        assert worker.phase(after) == "incomplete"
        assert not read(lane, monkeypatch)["items"]


def test_benchmark_search_rebuilds_only_verbatim_terms(tmp_path, monkeypatch):
    lane = setup_lane(tmp_path, monkeypatch)
    fetch(lane, 0)
    turn(lane, finish(0, search_terms=["自产产品", "无关材料", "自产 产品"]))
    again = fx.BotDiscovery(lane.service, lane.bot_id, lane.plan)
    again.comparison_symbols = (fx.CODE,)
    from trade_compass_agent.config import AppConfig, LLMConfig
    svc = again.service
    cfg = AppConfig(data_dir=svc.data_dir, memory_dir=svc.memory_dir,
                    llm=LLMConfig(provider="codex", model="test"))
    screen = svc.claim("work", config=cfg, discovery=again)["packet"]
    assert screen["mechanism_search"]["leads"][fx.CODE+"#1"]["terms"] == ["自产产品"]


def test_history_search_rebuilds_sealed_body_after_restart(tmp_path, monkeypatch):
    lane = setup_lane(tmp_path, monkeypatch, split=True)
    fetch(lane, 0, split=True)
    turn(lane, finish(0, split=True))
    state = fx.BotDiscovery(lane.service, lane.bot_id, lane.plan).snapshot()
    pools = {"A": {fx.CODE: []}}

    def matches(day):
        lead = dict(terms=["自产产品"], candidates={})
        count = worker.portfolio_view._body_leads(state, day, {"x": lead}, pools, set())
        return count, lead["candidates"]

    assert matches(DAY) == (0, {})
    state["index"] += 1
    assert matches(DAY) == (0, {})
    count, rows = matches("2026-01-07")
    assert count == 1
    assert rows[fx.CODE]["historical_pages"] == [
        dict(observed=DAY, article=ARTICLES[0], page=2, section=2, terms=["自产产品"])]
    first = next(iter(state["filing_sections"]))
    state["filing_sections"][first][0]["text"] += "改动"
    with pytest.raises(ValueError):
        matches("2026-01-07")


@pytest.mark.parametrize("baseline", [False, True])
def test_history_hit_reopens_only_original_closed_topic(tmp_path, monkeypatch, baseline):
    from types import SimpleNamespace
    import test_discovery_delivery as delivery

    codes = CODES.copy()
    codes[1] = "000012.SZ"
    monkeypatch.setitem(globals(), "CODES", codes)
    lane = setup_lane(tmp_path, monkeypatch)
    lane.continuous = True
    fetch(lane, 0)
    delivery.execute(lane, finish(0).model_copy(update={"quote": TEXTS[0]}), False)
    fx.step(lane, sc.PriorityChoice(selection=None, preference="stop", outside_board="B",
                                   decision_test="现金", alternative_question="持续性", reason="证据不足"))
    fx.step(lane, sc.marginal.Reopen(reason="暂无其他证据", decision="stop"))
    fx.step(lane, sc.competition.CatalogueDecision(decision="stop", reason="没有催化剂"))
    monkeypatch.setitem(globals(), "DAY", str(fx.DAYS[2]))
    path = lane.service.data_dir/"discovery"/lane.bot_id/(DAY+".json")
    data = json.loads(path.read_text())["data"]
    fresh_id = "AN" + "9"*18
    data["notices"][fresh_id] = dict(title="经营情况更新", codes=[dict(stock_code=fx.CODE[:6])], eiTime=DAY)
    for i, code in enumerate(codes[:2]):
        data["notices"][ARTICLES[i]] = dict(title="经营情况简报", codes=[dict(stock_code=code[:6])], eiTime=DAY)
    path.write_text(json.dumps(dict(data=data, digest=sc._hash(data))))
    fx.advance(lane, 2, None)
    fx.step(lane, fx.pick("C"))
    fx.step(lane, sc.MemberStudy(reason="核实毛利", selection=dict(subject=codes[1], question="毛利变化原因")))
    fx.step(lane, request("pdf/"+ARTICLES[1], [DAY+"/"+codes[1]]))
    assert sc.online.fulfill(lane)
    delivery.execute(lane, finish(1, link=False).model_copy(update={"quote": TEXTS[1]}), False)
    fx.step(lane, sc.PriorityChoice(selection=None, preference="switch", outside_board="A",
                                   decision_test="原料", alternative_question="持续性", reason="核对传导"))
    fx.step(lane, sc.marginal.Reopen(reason="原料", decision="continue", different_evidence="合同", decision_change="锁价"))
    fx.step(lane, fx.pick("A"))
    answer = sc.MemberStudy(selection=dict(subject=fx.CODE, question="提价是否仍有效？"), reason="复查")
    svc = lane.service
    cfg = delivery.AppConfig(data_dir=svc.data_dir, memory_dir=svc.memory_dir,
                             llm=delivery.LLMConfig(provider="codex", model="test"))
    completion = delivery.ChatCompletion(provider="codex", model="test", content=answer.model_dump_json())
    again = fx.BotDiscovery(svc, lane.bot_id, lane.plan,
                            factory=lambda _: SimpleNamespace(complete=lambda *a, **kw: completion))
    again.comparison_symbols = (fx.CODE,) if baseline else (codes[1],)
    job = svc.claim("work", config=cfg, discovery=again)
    packet = job["packet"]
    assert fx.CODE not in packet["summaries"]
    if baseline:
        history = packet["benchmark_history"][fx.CODE]
        assert history["observed"] == str(fx.DAYS[1])
        assert history["factors"][0]["factor"] == "原料价格"
        assert history["status"] == "historical"
        assert history["changes"]["new_article_ids"] == [fresh_id]
        write_ledger(svc.data_dir, fx.CODE[:6])
        local = worker.portfolio_history(svc, lane.bot_id, "scope1")
        assert fx.CODE not in local["public_studies"]
        assert local["judgment_history"][fx.CODE]["changes"] == history["changes"]
        assert local["judgment_history"][fx.CODE]["status"] == "review_due"
    else:
        assert "benchmark_history" not in packet
    assert packet["mechanism_rechecks"] == {fx.CODE: ["benchmark" if baseline else codes[1]+"#1"]}
    delivery.BotExecutor(cfg, svc).execute(job)
    state = lane.snapshot()
    assert state["events"][-1]["action"] == "mechanism_recheck"
    assert state["topics"]["new/"+fx.CODE]["watch"]["state"] == "ready"
    next_job = svc.claim("work", config=cfg, discovery=again)
    assert next_job["packet"]["subject"] == fx.CODE
    assert "mechanism_rechecks" not in next_job["packet"]


def test_search_aliases_are_separate_from_verified_anchors(tmp_path, monkeypatch):
    from trade_compass_agent.bots.discovery_portfolio import _leads

    lane = setup_lane(tmp_path, monkeypatch)
    fetch(lane, 0)
    turn(lane, finish(0, search_terms=["自产产品"], search_aliases=["精制材料", "精制 材料", "自产产品"]))
    state = lane.snapshot()
    notes = drivers.checked(state, state["index"], DAY)
    note = notes[fx.CODE+"#1"]
    assert note["search_terms"] == ["自产产品"] and note["search_aliases"] == ["精制材料"]
    current = dict(day=DAY, finance={}, notices={"A": dict(eiTime=DAY, title="精制材料合同",
                                                           codes=[dict(stock_code=CODES[1][:6])])})
    leads = _leads(notes, {fx.CODE}, {"B": [CODES[1]]}, current, set())
    lead = leads[fx.CODE+"#1"]
    assert lead["aliases"] == ["精制材料"] and lead["measure"] == "price"
    assert lead["candidates"][CODES[1]]["notices"]["A"] == ["精制材料"]
    assert not note["links"]


def test_public_questions_without_current_driver_after_restart(tmp_path, monkeypatch):
    from trade_compass_agent.config import AppConfig, LLMConfig

    advance = fx.advance

    def with_guidance(lane, *args, **kwargs):
        path = lane.service.data_dir/"discovery"/lane.bot_id/(DAY+".json")
        data = json.loads(path.read_text())["data"]
        data["public_explanations"] = dict(status="observed", first="2025-01-06", before=DAY, captured=DAY,
            records={CODES[1]: [dict(issued="2026-01-05", period="2025-12-31", text="生产负荷改善")]})
        path.write_text(json.dumps(dict(data=data, digest=sc._hash(data))))
        return advance(lane, *args, **kwargs)

    monkeypatch.setattr(fx, "advance", with_guidance)
    lane = setup_lane(tmp_path, monkeypatch)
    fetch(lane, 0)
    turn(lane, ordinary())
    svc = lane.service
    again = fx.BotDiscovery(svc, lane.bot_id, lane.plan)
    again.comparison_symbols = (fx.CODE,)
    cfg = AppConfig(data_dir=svc.data_dir, memory_dir=svc.memory_dir, llm=LLMConfig(provider="codex", model="test"))
    search = svc.claim("work", config=cfg, discovery=again)["packet"]["mechanism_search"]
    assert search["status"] == "no_factor" and not search["leads"]
    assert set(search["open_questions"]) == {fx.CODE}
    assert search["unmatched_context"]["members"][CODES[1]]["excerpt"] == "生产负荷改善"


@pytest.mark.parametrize("first", [True, False])
def test_before_decision_public_scope_and_missing_side(tmp_path, monkeypatch, first):
    from trade_compass_agent.config import AppConfig, LLMConfig

    lane = setup_lane(tmp_path, monkeypatch)
    if first:
        fetch(lane, 0)
        turn(lane, finish(0))
    fetch(lane, int(first))
    svc = lane.service
    code = CODES[int(not first)]
    write_ledger(svc.data_dir, code[:6])
    lane.research_account = "scope1"
    lane.position_grant = ("scope1", worker.portfolio_view.account_version(svc.data_dir))
    cfg = AppConfig(data_dir=svc.data_dir, memory_dir=svc.memory_dir,
                    llm=LLMConfig(provider="codex", model="test"))
    claim = svc.claim("work", config=cfg, discovery=lane)
    packet = claim["packet"]
    check = packet["comparison_check"]["benchmarks"][code]
    assert check["reference"]["status"] == ("reviewed" if first else "unreviewed")
    assert check["pending"]["candidate"] == CODES[int(first)]
    ratio = 22/14 if first else 14/22
    assert check["pending"]["gross_factor_ratio_range"] == pytest.approx([ratio, ratio])
    assert not any(x in str(packet) for x in ("private-account", "scope1", "quantity", "mid_term", "paper_trades"))
    write_ledger(svc.data_dir, CODES[3][:6])
    lane.factory = lambda _: pytest.fail("invalidated grant reached model")
    with pytest.raises(PermissionError):
        lane.execute(svc, claim, cfg)


def test_comparison_after_restart_is_public_and_preserves_blockers(tmp_path, monkeypatch):
    lane = setup_lane(tmp_path, monkeypatch)
    for i in range(3):
        fetch(lane, i)
        turn(lane, finish(i))
    svc = lane.service
    write_ledger(svc.data_dir, *(x[:6] for x in CODES[:2]))
    restored = fx.BotDiscovery(svc, lane.bot_id, lane.plan)
    state = restored.snapshot()
    explicit, granted = dict(day=DAY, checkpoint=True), dict(day=DAY, checkpoint=True)
    with svc.connect(write=False) as db:
        bot = svc._bot(db, lane.bot_id)
    view = worker.portfolio_view
    view.benchmark_context(svc.data_dir, lane.bot_id, state, explicit, CODES[:2])
    view.benchmark_context(svc.data_dir, lane.bot_id, state, granted, (),
                           grant=("scope1", view.account_version(svc.data_dir)), account="scope1", bot=bot)
    assert explicit == granted
    pairs = explicit["comparison_check"]["benchmarks"][fx.CODE]["linked"]
    assert "already_held" not in pairs[CODES[1]]["blockers"]
    assert "switching_cost" in pairs[CODES[1]]["unresolved"]
    assert "joint_benefit" in pairs[CODES[2]]["blockers"]
    local = worker.portfolio_history(svc, lane.bot_id, "scope1")
    pair = local["operating_comparison"]["comparisons"][fx.CODE][CODES[1]]
    assert "already_held" in pair["relative_review"]["blockers"]
