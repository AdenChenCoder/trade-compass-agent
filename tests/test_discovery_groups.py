"""Self-selected samples retain membership, evidence, ownership and history across days."""
from copy import deepcopy
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from test_discovery_resident import at
from test_discovery_settings import change, client, cycle, mock_research
from test_discovery_worker import setup
from trade_compass_agent.bots import discovery_delivery as delivery, discovery_settings as daily
from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.runtime import BotSupervisor
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.evaluation import discovery_followup as followup, discovery_sources
from trade_compass_agent.evaluation.agent_research import _hash


A, B, C = "000001.SZ", "000002.SZ", "000003.SZ"
FIRST, SECOND = "2026-01-06", "2026-01-07"


def proposal(**overrides):
    return dict(dict(subject="出口设备", hypothesis="交付节奏", members=[C, A, B], action="alert",
                     finding="多家提前交付，现金流改善", invalidate="退货率上升", method="核对确认收入",
                     source=A+"/financials", support=[B+"/quality"], revisit="2026-03-31"), **overrides)


def read(key, data, day, records):
    code, tool = key.split("/", 1)
    result = dict(rows=[dict(SECUCODE=code, revenue={A: 920, B: 615, C: 115}[code])])
    return dict(subject=code, tool=tool, status="observed", as_of=day, result=result, digest=_hash(result))


def observed(day, *keys):
    return [dict(tool="research_data", key=k, status="observed", receipt=read(k, {}, day, [])) for k in keys]


def decide(note, day=FIRST, history=None, actions=None):
    data = {code: dict(today=dict(CLOSE_PRICE=8)) for code in [A, B, C, "000004.SZ"]}
    if actions is None:
        actions = observed(day, A+"/financials", B+"/quality", C+"/quality")
    return followup.decide(json.dumps(note), data, day, history or {}, actions)


@pytest.mark.parametrize("change_set", [
    {"members": [A, A]}, {"members": [B, C]}, {"members": [A, B, "unknown"]},
    {"subject": C}, {"above": 15}, {"hypothesis": None}, {"support": []},
    {"support": [A+"/financials"]}, {"support": ["000004.SZ/quality"]}, {"benchmark": A},
])
def test_group_must_have_distinct_issuers_and_an_observable_condition(change_set):
    assert decide(proposal(**change_set))["status"] == "invalid"


def test_membership_and_novelty_do_not_depend_on_order_and_rephrasing():
    first = decide(proposal())["decision"]
    assert first["members"] == [A, B, C]
    history = {FIRST: dict(decisions=[first])}
    later = proposal(parent=FIRST, members=[B, C, A], finding="交付时间提前", source=B+"/quality",
                     support=[A+"/financials"])
    assert decide(later, SECOND, history)["status"] == "unchanged"
    assert decide(dict(later, members=[B, C]), SECOND, history)["status"] == "invalid"
    del later["members"]
    later.update(action="correct", finding="退货使原判断失效", source=C+"/quality", support=[])
    changed = decide(later, SECOND, history)["decision"]
    assert changed["members"] == first["members"] and followup.track(changed) == followup.track(first)
    assert decide(proposal(action="watch", source=None, support=[]))["status"] == "staged"
    assert decide(proposal(subject="运输价格", hypothesis="成本传导", members=[B, A]))["status"] == "staged"


def test_one_document_or_only_price_cannot_sustain_a_group_alert():
    x, y = A+"/pdf/AN202601061234567890", B+"/pdf/AN202601061234567890"
    actions = observed(FIRST, x, y)
    for a in actions:
        result = dict(excerpt="相同联合披露", sha256="b"*64)
        a["receipt"].update(result=result, digest=_hash(result))
    assert decide(proposal(source=x, support=[y]), actions=actions)["status"] == "invalid"
    actions = observed(FIRST, A+"/financials", B+"/price_path")
    assert decide(proposal(support=[B+"/price_path"]), actions=actions)["status"] == "invalid"


def test_second_source_receipt_is_checked_when_reopening():
    actions = observed(FIRST, A+"/financials", B+"/quality")
    row = decide(proposal(), actions=actions)["decision"]
    report = dict(day=FIRST, actions=actions)
    assert followup.evidence(row, report)["status"] == "observed"
    for fault in ("subject", "digest", "status", "tool", "as_of", "replaced"):
        changed = deepcopy(report)
        r = changed["actions"][1]["receipt"]
        if fault == "replaced":
            r["result"]["rows"][0]["revenue"] += 1
            r["digest"] = _hash(r["result"])
        else:
            r[fault] = "changed"
        assert followup.evidence(row, changed)["status"] == "unavailable"


def test_other_member_triggers_review_even_after_intervention():
    original = decide(proposal())["decision"]
    securities = {code: dict(today=dict(CLOSE_PRICE=5)) for code in [A, B, C]}
    history = {FIRST: dict(decisions=[original], review_inputs=followup.review_inputs([original], securities, {}))}
    securities[C]["notices"] = [["new", "项目取消", SECOND]]
    del securities[B]
    follow, = followup.context(history, securities, SECOND)
    assert follow["due"] == ["announcement"] and follow["changes"][C]["notices"] == ["new"]
    assert follow["missing_members"] == [B]
    owner = followup.owner_key(original)
    sibling = dict(original, hypothesis="回款周期")
    report = dict(decisions=[original, sibling], due_reviews=[follow], review_inputs=history[FIRST]["review_inputs"])
    followup.settle({"followup_controls": {owner: dict(state="taken_over", revision=3)}}, {}, report)
    assert report["decisions"] == [sibling] and not report["due_reviews"]
    assert sorted(report["review_inputs"]) == [A, B, C]


@pytest.mark.parametrize("follow", ["assign", "correct", "pause"])
def test_daily_group_across_restart(tmp_path, monkeypatch, follow):
    svc, cfg, args = setup(tmp_path)
    bid, path = args.bot_id, f"/bots/{args.bot_id}/discovery"
    at(monkeypatch, args.start)
    daily.configure(svc, cfg, bid, change(local_updates=True))
    monkeypatch.setattr(discovery_sources, "fetch", read)
    day = FIRST
    monkeypatch.setattr(delivery, "_today", lambda: day)

    def act(execute):
        def perform(tool, **kw):
            return json.loads(execute(SimpleNamespace(name=tool, arguments=json.dumps(kw))))
        if day == FIRST:
            note = proposal(revisit=SECOND)
        else:
            rows = perform("check_followups", subject="*")["plan"]
            if follow == "pause":
                assert not rows
                return
            assert rows[0]["members"] == [A, B, C] and rows[0]["outstanding"] == ["date"]
            note = proposal(action="correct", parent=FIRST, source=C+"/financials", support=[],
                            finding="交付取消，撤回先前判断")
        for key in [note["source"], *note["support"]]:
            assert perform("research_data", key=key)["status"] == "observed"
        assert perform("record_review", note=json.dumps(note))["status"] == "staged"

    mock_research(monkeypatch, act)
    web = client(monkeypatch, cfg)
    for day, date in [(FIRST, args.start), (SECOND, args.end)]:
        at(monkeypatch, date)
        supervisor = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            cycle(supervisor)
        finally:
            supervisor.stop()
        svc = BotService(cfg.data_dir, cfg.memory_dir)
        for _ in range(2):
            delivery.drain(svc, bid, notify=False)
        entry = web.get(path).json()["native_reviews"][0]
        assert entry["day"] == day
        messages = svc.snapshot(bid)["messages"]
        if day == FIRST:
            assert len(messages) == 1 and "出口设备" in messages[0]["content"]
            item, = entry["decisions"]
            assert item["delivery"] == "local" and item["members"] == [A, B, C]
            assert len(item["evidence"]["observations"]) == 2
            request = dict(request_id=uuid4().hex, study_id=item["id"], expected_revision=0)
            if follow == "assign":
                request.update(bot_revision=1, settings_revision=1, objective="核实各家的收入。")
                assert web.post(path+"/work", json=request).is_success
                claim = svc.claim("work", config=cfg)
                source = BotRuntimeContext(svc, claim).read_source(claim["discovery_inputs"][0]["source_ids"][0])
                assert all(x in source["content"] for x in [A, B, C, "revenue: 920", "revenue: 615"])
                break
            if follow == "pause":
                assert web.post(path+"/control", json=dict(request, action="pause")).is_success
        elif follow == "pause":
            assert not entry["due_reviews"] and len(messages) == 1
        else:
            assert len(messages) == 2 and "研究更正" in messages[-1]["content"]
            due, = entry["due_reviews"]
            assert sorted(due["member_reactions"]) == [A, B, C]
            assert "price_response" not in due and due["member_reactions"][C]["difference_pp"] == 0


def single(**kw):
    return proposal(**dict(dict(subject=A, members=None, support=[A+"/quality"]), **kw))


def test_one_company_support_is_bound_without_promoting_it_to_a_group():
    actions = observed(FIRST, A+"/financials", A+"/quality", A+"/cash_yoy")
    note = single(support=[A+"/quality", A+"/cash_yoy", A+"/quality"])
    row = decide(note, actions=actions)["decision"]
    assert "members" not in row and row["support"] == [A+"/quality", A+"/cash_yoy"]
    report = dict(day=FIRST, actions=actions, decisions=[row])
    proof = followup.evidence(row, report)
    assert [p["key"] for p in proof["observations"]] == [a["key"] for a in actions]
    assert proof["tool"] == "financials"
    for changed in (dict(row, support=[]), dict(row, support=[A+"/quality"]), dict(row, source=A+"/quality")):
        assert followup.evidence(changed, report)["status"] == "unavailable"
    for field in ("subject", "as_of", "result", "digest", "status"):
        changed = deepcopy(report)
        r = changed["actions"][-1]["receipt"]
        if field == "result":
            r["result"]["rows"][0]["revenue"] = 83
            r["digest"] = _hash(r["result"])
        else:
            r[field] = "changed"
        assert followup.evidence(row, changed)["status"] == "unavailable"
        assert decide(note, actions=changed["actions"])["status"] == ("staged" if field == "result" else "invalid")
    malformed = deepcopy(actions)
    receipt = malformed[1]["receipt"]
    receipt["result"]["sha256"] = ["not a version"]
    receipt["digest"] = _hash(receipt["result"])
    assert decide(note, actions=malformed)["status"] == "invalid"
    assert decide(single(support=[B+"/quality"]))["status"] == "invalid"
    assert decide(single(source=None, action="watch"), actions=actions)["status"] == "invalid"
    assert decide(single(support=[A+"/cash_yoy"]), actions=actions[:2])["status"] == "invalid"


def test_switching_the_main_source_or_dropping_support_cannot_repeat_an_alert():
    primary, other = A+"/financials", A+"/quality"
    first = observed(FIRST, primary, other)
    first[1]["receipt"]["result"] = {"cash": 83}
    first[1]["receipt"]["digest"] = _hash({"cash": 83})
    row = decide(single(), actions=first)["decision"]
    history = {FIRST: dict(day=FIRST, actions=first, decisions=[row])}
    actions = deepcopy(first)
    for a in actions:
        a["receipt"]["as_of"] = SECOND

    def check(source, support):
        note = single(parent=FIRST, finding="重新描述旧判断", source=source, support=support)
        return decide(note, SECOND, history, actions)["status"]

    assert check(other, [primary]) == check(primary, []) == check(other, []) == "unchanged"
    actions[1]["receipt"].update(result={"cash": 102}, digest=_hash({"cash": 102}))
    assert check(primary, [other]) == "unchanged"
    assert check(other, [primary]) == "staged"
    history[FIRST]["decisions"] = [decide(single(support=[]), actions=first)["decision"]]
    assert check(primary, [other]) == "unchanged"


def test_single_issuer_sources_survive_restart_delivery_and_read_only_handoff(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    bid = args.bot_id
    at(monkeypatch, args.start)
    daily.configure(svc, cfg, bid, change(local_updates=True))
    monkeypatch.setattr(discovery_sources, "fetch", read)
    monkeypatch.setattr(delivery, "_today", lambda: FIRST)

    def act(execute):
        def call(tool, **kw):
            return json.loads(execute(SimpleNamespace(name=tool, arguments=json.dumps(kw))))
        note = single()
        for key in [note["source"], *note["support"]]:
            assert call("research_data", key=key)["status"] == "observed"
        assert call("record_review", note=json.dumps(note))["status"] == "staged"

    mock_research(monkeypatch, act)
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        cycle(sup)
    finally:
        sup.stop()
    restored = BotService(cfg.data_dir, cfg.memory_dir)
    delivery.drain(restored, bid, notify=False)
    message, = restored.snapshot(bid)["messages"]
    web = client(monkeypatch, cfg)
    path = f"/bots/{bid}/discovery"
    item, = web.get(path).json()["native_reviews"][0]["decisions"]
    assert [o["label"] for o in item["evidence"]["observations"]] == ["累计财务数据", "财务质量指标"]
    assert "2 项" in item["source_name"] and "原观察样本" not in message["content"]
    body = dict(request_id="single-sources", study_id=item["id"], bot_revision=1, settings_revision=1,
                expected_revision=0, objective="分别核对原始资料。")
    assert web.post(path + "/work", json=body).is_success
    claim = restored.claim("work", config=cfg)
    sid, = claim["discovery_inputs"][0]["source_ids"]
    text = BotRuntimeContext(restored, claim).read_source(sid)["content"]
    assert "累计财务数据" in text and "财务质量指标" in text and text.count("revenue: 920") == 2


def test_group_preview_preserves_legacy_shape_and_binds_pages_to_the_individual_sources():
    x, y = A+"/pdf/AN202601061234567890", B+"/pdf/AN202601061234567891"
    actions = observed(FIRST, x, y)
    for i, a in enumerate(actions, start=1):
        result = dict(excerpt=f"第{i}份原件", sha256=str(i)*64, page=i, through=i+1)
        a["receipt"].update(result=result, digest=_hash(result))
    note = decide(proposal(source=x, support=[y]), actions=actions)["decision"]
    proof = followup.evidence(note, dict(day=FIRST, actions=actions))
    records = proof.pop("observations")
    assert proof == dict(tool="group", as_of=FIRST, status="observed", excerpt="第1份原件")
    assert [(r["page"], r["through"]) for r in records] == [(1, 2), (2, 3)]
