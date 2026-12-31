"""A relative alert must survive the same evidence and owner checks in every destination."""
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from test_discovery_portfolio import write_ledger
from test_discovery_resident import at
from test_discovery_settings import change, client, cycle, mock_research
from test_discovery_worker import setup
from trade_compass_agent.bots import discovery_delivery as delivery, discovery_review, discovery_settings as daily
from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.runtime import BotSupervisor
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.evaluation import discovery_sources
from trade_compass_agent.evaluation.agent_research import _hash


def paired(tmp_path, monkeypatch, *, revised=False, case=None):
    svc, cfg, args = setup(tmp_path)
    bid = args.bot_id
    at(monkeypatch, args.start)
    monkeypatch.setattr(delivery, "_today", lambda: str(args.start))
    write_ledger(cfg.data_dir, "000001")
    daily.configure(svc, cfg, bid, change(local_updates=True, account_id="scope1", share_position_symbols=True,
                                          ledger=daily.accounts(svc, bid)["ledger"]))
    a, b = "000001.SZ", "000003.SZ"
    original = dict(excerpt="本期交付量同比增加，质保期限延长。", sha256="9"*64, page=4, through=6)

    def read(key, data, day, records):
        code, tool = key.split("/", 1)
        result = original if tool.startswith("pdf/") else dict(revenue=407 if code == a else 892)
        return dict(subject=code, tool=tool, status="observed", as_of=day, result=result, digest=_hash(result))

    def alert(execute):
        def use(tool, **kw):
            return json.loads(execute(SimpleNamespace(name=tool, arguments=json.dumps(kw))))["status"]
        pdf = a + "/pdf/AN202601061234567890"
        note = dict(benchmark=a, candidate=b, benchmark_key=a + "/quality", candidate_key=b + "/financials",
                    mechanism="共同下游需求", judgment="如期交付时弹性较大", invalidate="原有订单回暖",
                    benchmark_eps_pct=3, candidate_eps_pct=9,
                    citations=[dict(claim="基准交付增加", key=pdf, quote="本期交付量同比增加")])
        if case is not None:
            note["relative_case"] = case
        for key in [pdf, note["candidate_key"], note["benchmark_key"]]:
            assert use("research_data", key=key) == "observed"
        assert use("record_comparison", note=json.dumps(note)) == "staged"
        event = dict(subject=b, benchmark=a, hypothesis="订单与交付", action="alert", finding="需求提前兑现",
                     source=note["candidate_key"], invalidate="延迟交付", method="核对交付", revisit=str(args.end))
        assert use("record_review", note=json.dumps(event)) == "invalid"
        assert use("record_review", note=json.dumps(dict(event, action="watch"))) == "staged"
        note.update(downside="质保支出不确定")
        assert use("record_comparison", note=json.dumps(note)) == "staged"
        assert use("record_review", note=json.dumps(event)) == "staged"
        if revised:
            note.update(judgment="交付效率不及原基准")
            assert use("record_comparison", note=json.dumps(note)) == "staged"

    monkeypatch.setattr(discovery_sources, "fetch", read)
    calls = mock_research(monkeypatch, alert)
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    with monkeypatch.context() as stop:
        stop.setattr(delivery, "drain", lambda *a, **kw: None)
        try:
            cycle(sup)
        finally:
            sup.stop()
    assert len(calls) == 1 and not svc.snapshot(bid)["messages"]
    service = BotService(cfg.data_dir, cfg.memory_dir)
    row, = discovery_review.inbox(service, bid)["native_reviews"]
    assert row["decisions"][0]["delivery"] == "pending"
    return service, cfg, args, client(monkeypatch, cfg)


@pytest.mark.parametrize("after", ["intact", "revised", "ledger", "different_grant"])
def test_owner_publication_and_selected_pair_are_bound_until_handoff(tmp_path, monkeypatch, after):
    svc, cfg, args, web = paired(tmp_path, monkeypatch, revised=after == "revised")
    bid = args.bot_id
    if after == "ledger":
        write_ledger(cfg.data_dir, "000001", "000002")
    if after == "different_grant":
        # Simulate an obsolete pending record left across a grant change on an otherwise identical ledger.
        with svc.connect(write=True) as db:
            db.execute("UPDATE bot_discovery_settings SET data=json_set(data,'$.options.account_id','scope2') "
                       "WHERE bot_id=?", (bid,))
    for _ in range(2):
        delivery.drain(svc, bid, notify=False)
    row, = web.get(f"/bots/{bid}/discovery").json()["native_reviews"]
    pair, = row["comparisons"]
    item, = row["decisions"]
    assert pair["evidence_status"] == "observed" and not pair["unavailable"]
    body = dict(study_id=item["id"], request_id=uuid4().hex, expected_revision=0, settings_revision=1,
                bot_revision=1, objective="请比较交付与质保风险。")
    messages = svc.snapshot(bid)["messages"]
    result = web.post(f"/bots/{bid}/discovery/work", json=body)
    if after != "intact":
        assert not messages and item["delivery"] == "withheld" and result.status_code == 409
        assert not svc.snapshot(bid)["work"] and not svc.snapshot(bid)["messages"]
        return
    assert item["delivery"] == "local" and result.status_code == 200
    message, = messages
    assert all(t in message["content"] for t in ["质保支出不确定", "原有订单回暖", "条件比较",
                                                 "000001.SZ", "000003.SZ", "实际换仓成本"])
    claim = svc.claim("work", config=cfg)
    source = BotRuntimeContext(svc, claim).read_source(claim["discovery_inputs"][0]["source_ids"][0])
    text = source["content"]
    assert all(t in text for t in ["revenue: 407", "revenue: 892", "共同下游需求", "质保支出不确定",
                                     "本期交付量同比增加，质保期限延长。", "第 4 至 6 页"])
    assert text.count("revenue: 892") == 1 and "scope1" not in text
    assert not (cfg.data_dir / "notifications.jsonl").exists()


def test_same_words_cannot_replace_a_missing_or_mutated_original(tmp_path, monkeypatch):
    from copy import deepcopy
    from trade_compass_agent.evaluation.discovery_native_comparison import review_pairs

    svc, cfg, args, web = paired(tmp_path, monkeypatch)
    bid = args.bot_id
    with svc.connect() as db:
        _, state = discovery_review._load(svc, db, bid)
    _, record = next(discovery_review._native_studies(bid, state))
    for fault in ["subject", "tool", "digest", "status", "as_of", "result", "missing", "indices", "citation"]:
        book = deepcopy(state)
        _, report = next(discovery_review._native_studies(bid, book))
        note, = report["comparisons"]
        original = report["actions"][note["evidence"][0]]
        if fault == "missing":
            report["actions"] = []
        elif fault == "indices":
            note["evidence"].reverse()
        elif fault == "citation":
            report["actions"][note["citations"][0]["index"]]["receipt"]["result"]["excerpt"] = "交付下降。"
        elif fault == "result":
            original["receipt"]["result"]["revenue"] += 1
        else:
            original["receipt"][fault] = "changed"
        view, = review_pairs(report)
        assert view["judgment"] == record["comparisons"][0]["judgment"]
        assert view["unavailable"] or view["evidence_status"] == "unavailable"
        with svc.connect(write=True) as db:
            db.execute("UPDATE bot_discovery_books SET data=? WHERE bot_id=?", (json.dumps(book), bid))
        path = f"/bots/{bid}/discovery"
        local = web.post(path+"/comparisons", json=dict(expected_revision=1, day=str(args.start), cost_bps=0))
        assert local.json()["comparisons"][0]["research_stress"]["status"] == "unavailable_evidence"
        row, = web.get(path).json()["native_reviews"]
        item, = delivery._native_items(dict(day=row["day"], native_reviews=[row]))
        assert not delivery._kind(item, None)
        body = dict(study_id=item["id"], request_id=uuid4().hex, expected_revision=0, settings_revision=1,
                    bot_revision=1, objective="请比较交付与质保风险。")
        assert web.post(path+"/work", json=body).status_code == 409
        assert not svc.snapshot(bid)["work"]


@pytest.mark.parametrize("case,expected", [
    ("candidate", "更支持候选"), ("benchmark", "更支持原基准"),
    ("different", "受益方向不同"), ("sensitive", "取决于情景"), ("uncertain", "相对优势尚不明确"),
    (None, None),
])
def test_direction_follows_the_public_comparison_even_for_the_same_prose(tmp_path, monkeypatch, case, expected):
    svc, cfg, args, web = paired(tmp_path, monkeypatch, case=case)
    bid = args.bot_id
    for _ in range(2):
        svc = BotService(cfg.data_dir, cfg.memory_dir)
        delivery.drain(svc, bid, notify=False)
    message, = svc.snapshot(bid)["messages"]
    assert "同方向比较基准为" not in message["content"]
    assert "比较基准为 000001.SZ" in message["content"]
    assert "原基准可能更合适的条件" not in message["content"]
    url = f"/bots/{bid}/discovery"
    row, = web.get(url).json()["native_reviews"]
    pair, = row["comparisons"]
    local, = web.post(url+"/comparisons", json=dict(day=str(args.start), expected_revision=1)).json()["comparisons"]
    for output in pair, local:
        assert output.get("relative_case") == case
        if expected:
            assert expected in output["relative_label"] and output["relative_label"] in message["content"]
        else:
            assert "relative_label" not in output
    item, = row["decisions"]
    payload = dict(study_id=item["id"], request_id=uuid4().hex, expected_revision=0, settings_revision=1,
                   bot_revision=1, objective="核实经营关联")
    assert web.post(url+"/work", json=payload).status_code == 200
    claim = svc.claim("work", config=cfg)
    source = BotRuntimeContext(svc, claim).read_source(claim["discovery_inputs"][0]["source_ids"][0])
    if expected:
        assert pair["relative_label"] in source["content"]
    assert "scope1" not in source["content"] and "max_scenario_loss_pct" not in source["content"]
    assert not (cfg.data_dir / "notifications.jsonl").exists()


@pytest.mark.parametrize("tamper", [None, "body", "metadata"])
def test_recovered_old_comparison_keeps_original_wording_only_for_the_same_message(tmp_path, monkeypatch, tamper):
    svc, cfg, args, _ = paired(tmp_path, monkeypatch)
    bid = args.bot_id
    publish = svc._materialize_publication

    def previous_release(row, payload):
        text = payload["content"].replace("比较基准为 ", "同方向比较基准为 ")
        text = text.replace("比较失效条件为", "原基准可能更合适的条件为")
        if tamper == "body":
            text = text.replace("质保支出不确定", "与本轮研究无关")
        elif tamper == "metadata":
            payload["research_kind"] = "correction"
        publish(row, dict(payload, content=text))
        raise OSError("lost receipt")

    monkeypatch.setattr(svc, "_materialize_publication", previous_release)
    with pytest.raises(OSError, match="lost receipt"):
        delivery.drain(svc, bid, notify=False)
    resumed = BotService(cfg.data_dir, cfg.memory_dir)
    if tamper:
        with pytest.raises(ValueError, match="different content"):
            delivery.drain(resumed, bid, notify=False)
    else:
        delivery.drain(resumed, bid, notify=False)
        delivery.drain(resumed, bid, notify=False)
    decision, = discovery_review.inbox(resumed, bid)["native_reviews"][0]["decisions"]
    assert decision["delivery"] == ("pending" if tamper else "local")
    message, = resumed.snapshot(bid)["messages"]
    assert "同方向比较基准为" in message["content"] and "原基准可能更合适的条件为" in message["content"]
    assert not (cfg.data_dir / "notifications.jsonl").exists()


@pytest.mark.parametrize("after", ["disabled", "changed", "active"])
def test_research_history_is_not_implicit_permission_for_chat(tmp_path, monkeypatch, after):
    from trade_compass_agent.bots.models import MessageInput
    from trade_compass_agent.bots.runtime import build_prompt

    svc, cfg, args, _ = paired(tmp_path, monkeypatch)
    bid = args.bot_id
    delivery.drain(svc, bid, notify=False)
    original, = svc.snapshot(bid)["messages"]
    assert "000001.SZ" in original["content"] and original["metadata"]["discovery_study"]
    if after == "disabled":
        daily.configure(svc, cfg, bid, change(version=1, enabled=False))
    elif after == "changed":
        write_ledger(cfg.data_dir, "000001", "000002")
    fresh = BotService(cfg.data_dir, cfg.memory_dir)
    fresh.send(bid, MessageInput(request_id=uuid4().hex, content="今天有哪些待办？"))
    claim = fresh.claim("coordinate", config=cfg)
    prompt = build_prompt(BotRuntimeContext(fresh, claim))
    assert "今天有哪些待办？" in prompt
    assert "质保支出不确定" not in prompt and "000001.SZ" not in prompt
    assert original["metadata"]["discovery_study"] not in prompt
    assert fresh.snapshot(bid)["messages"][0] == original
