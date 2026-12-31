from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from trade_compass_agent.bots.models import Action, ControlInput, CreateBot, MemoryInput, MessageInput, ResolveAttentionInput, ResolveInput, SourceInput
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.runtime.session import SessionMessageRecord, SessionStore


def key():
    return uuid4().hex


@pytest.fixture
def bots(tmp_path):
    return BotService(tmp_path / "data", tmp_path / "memory")


def create(bots, name="策略研究员"):
    return bots.create(CreateBot(name=name, instructions="研究我的笔记，区分观点与证据。", request_id=key()))


def test_create_message_retry_history_and_isolation(bots):
    one, two = create(bots), create(bots, "公司研究员")
    message = MessageInput(request_id=key(), content="研究这份笔记", sources=[SourceInput(name="笔记.md", content="成交量放大可能预示突破。")])
    result = bots.send(one["id"], message)
    assert bots.send(one["id"], message) == result
    reopened = BotService(bots.data_dir, bots.memory_dir)
    view = reopened.snapshot(one["id"])
    assert [m["content"] for m in view["messages"]] == ["研究这份笔记"]
    assert view["messages"][0]["message_id"] == result["message_id"]
    assert reopened.snapshot(two["id"])["messages"] == []
    with pytest.raises(BotError, match="找不到"):
        reopened.read_source(two["id"], result["source_ids"][0])
    with pytest.raises(BotError, match="不同内容"):
        bots.send(one["id"], message.model_copy(update={"content": "另一份"}))


def test_publication_recovers_lost_ack_and_parallel_store_writers(bots):
    bot = create(bots)
    bots.send(bot["id"], MessageInput(request_id=key(), content="hello"))
    with bots.connect(write=True) as db:
        db.execute("UPDATE bot_outbox SET state='pending'")
    bots.flush_outbox()
    assert len(bots.snapshot(bot["id"])["messages"]) == 1
    def publish(_):
        SessionStore(bots.sessions.path).append_once(bot["main_session_id"], SessionMessageRecord(role="assistant", content="same", message_id="stable"))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(publish, range(8)))
    assert len(bots.snapshot(bot["id"])["messages"]) == 2
    session = bots.sessions.get(bot["main_session_id"])
    bots.sessions.replace_context(session, session.messages)
    assert bots.sessions.load_context(session)[1].message_id == "stable"
    assert bots.sessions.load_display_page(session.session_id).messages[1].message_id == "stable"


def test_independent_chat_and_worker_with_durable_question(bots):
    bot = create(bots)
    bots.send(bot["id"], MessageInput(request_id=key(), content="研究突破"))
    coordinate = bots.claim("coordinate")
    bots.finish(coordinate, Action(kind="start_work", text="我会研究这份笔记。", title="突破研究", objective="验证突破"))
    worker = bots.claim("work")
    assert worker and worker["session_id"] != bot["main_session_id"]
    bots.send(bot["id"], MessageInput(request_id=key(), content="另外，解释一下样本外验证"))
    chat = bots.claim("coordinate")
    assert chat and chat["session_id"] != worker["session_id"]
    bots.finish(chat, Action(kind="reply", text="样本外数据没有参与参数选择。"))
    bots.finish(worker, Action(kind="ask_user", text="需要确定突破的窗口。", question="以多少个交易日的最高价为突破？", choices=["20 日", "60 日"]))
    reopened = BotService(bots.data_dir, bots.memory_dir)
    snapshot = reopened.snapshot(bot["id"])
    assert snapshot["work"][0]["state"] == "waiting_input"
    question = snapshot["attentions"][0]
    answer = ResolveInput(request_id=key(), expected_revision=1, answer="20 日")
    reopened.resolve(bot["id"], question["id"], answer)
    reopened.resolve(bot["id"], question["id"], answer)
    resumed = reopened.claim("work")
    assert resumed["work"]["id"] == worker["work"]["id"]
    assert "20 日" in resumed["work"]["objective"]


def test_conversation_reply_resumes_its_original_work_and_keeps_other_question_open(client, tmp_path):
    service = BotService(tmp_path / "data", tmp_path / "memory")
    bot_id = client.get("/api/bots").json()["primary_bot_id"]
    path = f"/api/bots/{bot_id}"

    def post(content, **values):
        return client.post(f"{path}/messages", json={"request_id": key(), "content": content, **values})

    for topic in ("现金流", "库存"):
        assert post(f"研究{topic}").status_code == 202
        service.finish(service.claim("coordinate"), Action(kind="start_work", text=f"开始{topic}研究", title=topic, objective=topic))
        service.finish(service.claim("work"), Action(kind="ask_user", question=f"{topic}使用哪个报告期？"))

    view = client.get(path).json()
    first = next(card for card in view["attentions"] if card["question"].startswith("现金流"))
    second = next(card for card in view["attentions"] if card["id"] != first["id"])
    assert [m["content"] for m in view["messages"] if m["metadata"].get("attention_id") == first["id"]] == [first["question"]]
    assert post("另一个话题").status_code == 202
    service.finish(service.claim("coordinate"), Action(kind="reply", text="另一个话题的回答"))
    assert post("三季度", reply_to_question={"attention_id": first["id"], "expected_revision": 2}).status_code == 409

    request = {"request_id": key(), "content": "三季度", "sources": [{"name": "季度记录.md", "content": "用户已确认报告期"}],
               "reply_to_question": {"attention_id": first["id"], "expected_revision": first["revision"]}}
    def send(_):
        return client.post(f"{path}/messages", json=request)

    with ThreadPoolExecutor(max_workers=2) as pool:
        result, duplicate = list(pool.map(send, range(2)))
    assert result.status_code == duplicate.status_code == 202
    assert result.json() == duplicate.json()
    assert post("覆盖答案", reply_to_question=request["reply_to_question"]).status_code == 409
    view = client.get(path, params={"message_request_id": request["request_id"]}).json()
    assert view["message_receipt"] == {"request_id": request["request_id"], "message_id": result.json()["message_id"]}
    assert len([message for message in view["messages"] if message["content"] == "三季度"]) == 1
    assert {card["id"]: card["state"] for card in view["attentions"]} == {first["id"]: "resolved", second["id"]: "open"}
    assert {work["id"]: work["state"] for work in view["work"]} == {first["work_id"]: "queued", second["work_id"]: "waiting_input"}

    reopened = BotService(service.data_dir, service.memory_dir)
    assert reopened.claim("coordinate") is None
    work = reopened.claim("work")
    assert work["work"]["id"] == first["work_id"]
    inputs = reopened.work_input(bot_id, first["work_id"])
    assert [item["content"] for item in inputs["instructions"]] == ["研究现金流", "三季度"]
    assert set(result.json()["source_ids"]).issubset(inputs["source_ids"])
    reopened.finish(work, Action(kind="finish_work", text="现金流研究已按三季度继续。"))
    assert client.get(path).json()["messages"][-1]["content"] == "现金流研究已按三季度继续。"


def test_conversation_reply_to_a_chat_question_keeps_the_original_instruction(bots):
    bot_id = create(bots)["id"]
    original = bots.send(bot_id, MessageInput(request_id=key(), content="整理我的行业笔记"))
    bots.finish(bots.claim("coordinate"), Action(kind="ask_user", question="什么范围？"))
    question, = bots.snapshot(bot_id)["attentions"]
    answer = bots.send(bot_id, MessageInput(
        request_id=key(), content="电池行业",
        reply_to_question={"attention_id": question["id"], "expected_revision": question["revision"]},
    ))
    coordinated = bots.claim("coordinate")
    assert coordinated["event"]["payload"]["content"] == "整理我的行业笔记\n\n用户补充：电池行业"
    bots.finish(coordinated, Action(kind="start_work", title="整理行业笔记", objective="整理", text="开始。"))
    work = bots.claim("work")["work"]
    assert bots.work_input(bot_id, work["id"])["instructions"] == [
        {"event_id": original["event_id"], "content": "整理我的行业笔记", "question": None},
        {"event_id": answer["event_id"], "content": "电池行业", "question": "什么范围？"},
    ]


def test_conversation_reply_rejects_expired_foreign_and_approval_targets(bots):
    bot_id, other_id = create(bots)["id"], create(bots, "另一位研究员")["id"]
    bots.send(bot_id, MessageInput(request_id=key(), content="核对笔记"))
    bots.finish(bots.claim("coordinate"), Action(
        kind="ask_user", question="选哪个范围？", expires_at=datetime.now().astimezone() - timedelta(minutes=1),
    ))
    expired, = bots.snapshot(bot_id)["attentions"]
    with pytest.raises(BotError) as denied:
        bots.send(bot_id, MessageInput(
            request_id=key(), content="命令行答复",
            reply_to_question={"attention_id": expired["id"], "expected_revision": expired["revision"]},
        ), actor="cli")
    assert denied.value.code == "unauthorized_surface"
    bots.send(bot_id, MessageInput(request_id=key(), content="每天研究笔记"))
    bots.finish(bots.claim("coordinate"), Action(kind="create_responsibility", responsibility={
        "objective": "核对笔记", "trigger": {"kind": "source_changed"},
    }))
    approval = next(card for card in bots.snapshot(bot_id)["attentions"] if card["kind"] == "responsibility")
    for target_bot, card, code in ((bot_id, expired, "attention_expired"), (other_id, expired, "not_found"),
                                    (bot_id, approval, "invalid_reply_target")):
        with pytest.raises(BotError) as error:
            bots.send(target_bot, MessageInput(
                request_id=key(), content="同意",
                reply_to_question={"attention_id": card["id"], "expected_revision": card["revision"]},
            ))
        assert error.value.code == code
    bots.send(bot_id, MessageInput(request_id=key(), content="同意"))
    assert not bots.snapshot(bot_id)["responsibilities"]
    assert next(card for card in bots.snapshot(bot_id)["attentions"] if card["id"] == approval["id"])["state"] == "open"


def test_steering_fences_old_worker(bots):
    bot = create(bots)
    bots.send(bot["id"], MessageInput(request_id=key(), content="研究"))
    bots.finish(bots.claim("coordinate"), Action(kind="start_work", text="已开始", title="研究", objective="原始要求"))
    run = bots.claim("work")
    bots.send(bot["id"], MessageInput(request_id=key(), content="改为60日", work_id=run["work"]["id"], expected_work_revision=1))
    assert not bots.valid(run)
    with pytest.raises(BotError, match="旧结果不发布"):
        bots.finish(run, Action(kind="finish_work", text="过时成果"))
    assert all(m["content"] != "过时成果" for m in bots.snapshot(bot["id"])["messages"])


def test_long_term_source_trigger_pause_and_no_duplicate(bots):
    bot = create(bots)
    bots.send(bot["id"], MessageInput(request_id=key(), content="每次更新笔记时帮我研究新内容"))
    bots.finish(bots.claim("coordinate"), Action(kind="create_responsibility", responsibility={
        "objective": "研究新笔记", "trigger": {"kind": "source_changed"},
    }))
    card = bots.snapshot(bot["id"])["attentions"][0]
    bots.resolve(bot["id"], card["id"], ResolveAttentionInput(
        request_id=key(), expected_revision=card["revision"], decision="approve",
    ), actor="web")
    bots.send(bot["id"], MessageInput(request_id=key(), content="新资料", sources=[SourceInput(name="A", content="真实原文")]))
    bots.maintain()
    bots.maintain()
    triggers = [e for e in bots.events(bot["id"]) if e["kind"] == "trigger"]
    assert len(triggers) == 1
    bots.control(bot["id"], ControlInput(request_id=key(), expected_revision=1, action="pause_autonomy"))
    bots.send(bot["id"], MessageInput(request_id=key(), content="第二份", sources=[SourceInput(name="B", content="新增资料")]))
    bots.maintain()
    assert len([e for e in bots.events(bot["id"]) if e["kind"] == "trigger"]) == 1
    assert bots.claim("coordinate") is not None


def test_memory_roundtrip(bots):
    bot = create(bots)
    memory = bots.save_memory(bot["id"], MemoryInput(request_id=key(), content="使用样本外数据"))
    assert bots.snapshot(bot["id"])["memory"][0]["content"] == "使用样本外数据"
    bots.save_memory(bot["id"], MemoryInput(request_id=key(), expected_revision=1, content="明确划分训练与验证区间"), memory["id"])
    assert bots.snapshot(bot["id"])["memory"][0]["revision"] == 2


def test_api_create_send_and_conflict(client):
    request = {"request_id": key(), "name": "策略研究员", "instructions": "研究投资笔记"}
    created = client.post('/api/bots', json=request)
    assert created.status_code == 201
    bot_id = created.json()['id']
    body = {"request_id": key(), "content": "帮我研究笔记"}
    assert client.post(f'/api/bots/{bot_id}/messages', json=body).status_code == 202
    assert client.post(f'/api/bots/{bot_id}/messages', json=body).status_code == 202
    assert len(client.get(f'/api/bots/{bot_id}/messages').json()) == 1
    assert client.patch(f'/api/bots/{bot_id}', json={**request, "request_id": key(), "expected_revision": 99}).status_code == 409
    assert client.get('/api/bots/missing').status_code == 404


def test_bot_tool_scope_and_human_rules(bots, monkeypatch):
    import json

    from trade_compass_agent.bots.context import MARKET_TOOLS, WEB_TOOLS, BotRuntimeContext
    from trade_compass_agent.config import AppConfig
    from trade_compass_agent.runtime.loop import AgentLoop
    from trade_compass_agent.runtime.context import ContextBuilder
    from trade_compass_agent.memory.rules_store import RulesStore
    bot = create(bots)
    bots.send(bot['id'], MessageInput(request_id=key(), content='研究'))
    claim = bots.claim('coordinate')
    context = BotRuntimeContext(bots, claim)
    config = AppConfig(data_dir=bots.data_dir, memory_dir=bots.memory_dir, data_provider='sample')
    loop = AgentLoop.from_config(config, bot_context=context, memory_actor='bot', skill_actor='bot')
    visible = {s["function"]["name"]: s["function"]["parameters"] for s in loop._tools.schemas}
    discoverable = (MARKET_TOOLS | WEB_TOOLS) & context.allowed_tools
    assert set(visible) == context.allowed_tools - discoverable
    for name in ("bot_tool_info", "bot_use_tool"):
        assert set(visible[name]["properties"]["name"]["enum"]) == discoverable
    bars = json.loads(loop._tools.execute("bot_tool_info", {"name": "get_bars"}))
    assert bars["function"]["name"] == "get_bars"
    def forbidden(*args, **kwargs):
        raise AssertionError('Forbidden tool reached implementation')
    monkeypatch.setattr(loop._tools, '_execute', forbidden)
    for name in ('place_paper_trade', 'bot_trade_lab', 'bot_create_lab', 'dispatch_specialists', 'search_memory', 'session_search', 'write_knowledge', 'mcp_filesystem_read'):
        assert 'error' in loop._tools.execute(name, {})
    assert loop._memory_store is not None
    # Explicit private context does not relocate the authoritative human rules.
    bots.memory_dir.mkdir(exist_ok=True)
    (bots.memory_dir / 'USER.md').write_text('GLOBAL_PRIVATE_PREFERENCE')
    RulesStore(bots.memory_dir).add('禁止把样例数据当作实际证据', actor='user')
    context.private_memory_root.mkdir(parents=True, exist_ok=True)
    builder = ContextBuilder(memory_dir=bots.memory_dir, scoped_memory_dir=context.private_memory_root, skills=[], memory_store=loop._memory_store)
    assert 'GLOBAL_PRIVATE_PREFERENCE' not in builder.system_prompt + builder.current_session_state()
    assert '禁止把样例数据当作实际证据' in builder.current_session_state()


def test_actual_event_statistics_and_sample_not_evidence(bots, monkeypatch):
    from trade_compass_agent.bots.context import BotRuntimeContext
    from trade_compass_agent.bots.models import Claim, StudyDocument
    from trade_compass_agent.runtime.market_stack import MarketStack
    from trade_compass_agent.config import AppConfig
    bot = create(bots)
    received = bots.send(bot['id'], MessageInput(request_id=key(), content='收盘突破前20日最高价后上涨', sources=[]))
    bots.finish(bots.claim('coordinate'), Action(kind='start_work', title='研究突破', objective='验证突破', text='开始研究'))
    claim = bots.claim('work')
    context = BotRuntimeContext(bots, claim)
    from trade_compass_agent.bots.definition import DefinitionReview
    monkeypatch.setattr('trade_compass_agent.bots.definition.review_definition',
                        lambda *a, **kw: DefinitionReview(ready=True, reason='测试显式模拟定义审阅'))
    stack = MarketStack.from_config(AppConfig(data_dir=bots.data_dir, memory_dir=bots.memory_dir, data_provider='sample'))
    # Use a frozen provider with known, non-overlapping signal and outcome clocks.
    request = dict(claim_id='c1', source_id=received['source_ids'][0], method='event_statistics', symbol='600000',
                   start_date='2024-01-01', end_date='2025-01-01', window=5, limit=60, horizon=2)
    from trade_compass_agent.bots.experiments import ExperimentRequest, run_experiment
    from dataclasses import replace
    from types import SimpleNamespace
    from trade_compass_agent.domain import Bar
    bars = [Bar(timestamp=datetime(2024, 1, 1) + timedelta(days=i), open=10+i/10, high=10.1+i/10, low=9.9+i/10,
                close=10.08+i/10, volume=10000+i*100, adjusted=False, source='sample', symbol='600000') for i in range(60)]
    stack = replace(stack, provider=SimpleNamespace(name='sample', get_bars=lambda *a, **k: bars))
    receipt = run_experiment(stack, ExperimentRequest(**request), context.private_data_root / 'experiments')
    assert receipt['events']['count'] > 0 and receipt['baseline']['count'] > 0
    assert receipt['dataset_sha256'] and receipt['is_sample']
    shadow_parameters = {**request, 'breakout': {'fast_window': 30, 'slow_window': 60, 'volume_ratio': 5}}
    same = run_experiment(stack, ExperimentRequest(**shadow_parameters), context.private_data_root / 'experiments')
    assert same['events'] == receipt['events'] and same['parameters'] == receipt['parameters']
    changed = run_experiment(stack, ExperimentRequest(**{**request, 'window': 10}), context.private_data_root / 'experiments')
    assert changed['baseline']['count'] < receipt['baseline']['count']
    import json
    context.execute('bot_run_experiment', request, stack)
    intent, context.pending_experiment = context.pending_experiment, None
    stored = json.loads(context.execute_pending_experiment(intent, stack))
    study = StudyDocument(title='突破研究', claims=[Claim(id='c1', statement='上涨', source_id=request['source_id'], quote='收盘突破前20日最高价后上涨', testability='quantifiable', assessment='supported', reason='测试', experiment_ids=[stored['experiment_id']])])
    with pytest.raises(BotError, match='样例'):
        bots.finish(claim, Action(kind='finish_work', text='已验证有效', study=study))
    study.claims[0].assessment = 'insufficient'
    study.claims[0].reason = '样例数据不能验证投资结论'
    bots.finish(claim, Action(kind='finish_work', text='证据不足', study=study))
    artifact = bots.snapshot(bot['id'])['artifacts'][0]
    assert bots.read_artifact(bot['id'], artifact['id'])['content']['study']['claims'][0]['assessment'] == 'insufficient'


def test_legacy_conversation_cannot_bypass_bot_scope_or_delete_history(client, monkeypatch):
    from trade_compass_agent.config import load_app_config
    from trade_compass_agent.runtime.loop import AgentLoop
    from trade_compass_agent.runtime.exceptions import AgentTurnError
    config = load_app_config()
    bots = BotService(config.data_dir, config.memory_dir)
    bot = create(bots)
    bots.send(bot['id'], MessageInput(request_id=key(), content='原始委托'))
    loop = AgentLoop.from_config(config)
    def forbidden(*args, **kwargs):
        raise AssertionError('Must reject before model execution')
    monkeypatch.setattr(loop, '_run_turn', forbidden)
    with pytest.raises(AgentTurnError, match='对应 Bot'):
        loop.run_turn('绕过 Bot 工具范围', session_id=bot['main_session_id'])
    assert client.delete(f"/api/agent/sessions/{bot['main_session_id']}").status_code == 409
    listed = client.get('/api/agent/sessions').json()['sessions']
    assert bot['main_session_id'] not in {item['session_id'] for item in listed}
    assert bots.snapshot(bot['id'])['messages'][0]['content'] == '原始委托'


def test_orphan_bot_transcript_is_protected_without_claiming_ownership(client, monkeypatch):
    from trade_compass_agent.config import load_app_config
    from trade_compass_agent.runtime.loop import AgentLoop
    from trade_compass_agent.runtime.exceptions import AgentTurnError
    from trade_compass_agent.runtime.session import SessionMessageRecord
    from trade_compass_agent.bots.ownership import bot_sessions

    cfg = load_app_config()
    service = BotService(cfg.data_dir, cfg.memory_dir)
    orphan = "bot-" + "a"*32
    svc = service.sessions
    svc.append_once(orphan, SessionMessageRecord(role="assistant", content="保留依据", message_id="original",
                    metadata={"bot_id": "a"*32, "discovery_study": "b"*64}))
    ordinary = "bot-" + "c"*32
    svc.append_once(ordinary, SessionMessageRecord(role="user", content="自定义会话", message_id="ordinary"))
    assert orphan not in bot_sessions(cfg.data_dir)
    ids = {item["session_id"] for item in client.get("/api/agent/sessions").json()["sessions"]}
    assert orphan not in ids and ordinary in ids
    for suffix in ("", "/messages"):
        assert client.get(f"/api/agent/sessions/{orphan}{suffix}").status_code == 404
    assert client.delete(f"/api/agent/sessions/{orphan}").status_code == 409
    loop = AgentLoop.from_config(cfg)
    monkeypatch.setattr(loop, "_run_turn", lambda *a, **kw: pytest.fail("not an ordinary conversation"))
    with pytest.raises(AgentTurnError, match="Bot"):
        loop.run_turn("继续", session_id=orphan)
    assert svc.load(orphan).messages[0].content == "保留依据"
    assert client.delete(f"/api/agent/sessions/{ordinary}").status_code == 204


def test_checkpoint_restarts_without_replaying_completed_tools(bots, monkeypatch):
    import json
    from trade_compass_agent.bots.runtime import BotExecutor, build_prompt
    from trade_compass_agent.bots.context import BotRuntimeContext
    from trade_compass_agent.config import AppConfig
    from trade_compass_agent.llm.providers import ChatCompletion, ToolCall
    bot = create(bots)
    received = bots.send(bot['id'], MessageInput(request_id=key(), content='研究笔记'))
    bots.finish(bots.claim('coordinate'), Action(kind='start_work', title='笔记', objective='研究', text='收到'))
    class Client:
        def stream_complete(self, *args, **kwargs):
            return ChatCompletion(content='', tool_calls=[ToolCall(id='read-one', name='bot_read_source', arguments=json.dumps({'source_id': received['source_ids'][0]}))], model='mock', provider='mock')
    monkeypatch.setattr('trade_compass_agent.runtime.loop.create_chat_client', lambda _: Client())
    config = AppConfig(data_dir=bots.data_dir, memory_dir=bots.memory_dir, data_provider='sample')
    first = bots.claim('work')
    BotExecutor(config, bots).execute(first)
    view = bots.snapshot(bot['id'])
    assert view['work'][0]['state'] == 'queued'
    assert view['runs'][0]['status'] == 'completed'
    assert len(view['messages']) == 2  # internal checkpoint does not spam chat
    reopened = BotService(bots.data_dir, bots.memory_dir)
    second = reopened.claim('work')
    checkpoint = reopened.execution_checkpoint(second)
    assert checkpoint['stage'] == 'tools'
    assert checkpoint['evidence'][0][0] == 'bot_read_source'
    assert received['source_ids'][0] in build_prompt(BotRuntimeContext(reopened, second), checkpoint)
    reopened.checkpoint(second, checkpoint['evidence'], Action(kind='finish_work', text='尚未核验的草稿'))
    third = reopened.claim('work')
    assert reopened.execution_checkpoint(third)['stage'] == 'review'
    assert all(m['content'] != '尚未核验的草稿' for m in reopened.snapshot(bot['id'])['messages'])
    # A user edit invalidates the checkpoint as well as the running worker.
    reopened.send(bot['id'], MessageInput(request_id=key(), content='改用新定义', work_id=third['work']['id'], expected_work_revision=1))
    reopened.fail(third, '要求改变', cancelled=True)
    fourth = reopened.claim('work')
    assert fourth and reopened.execution_checkpoint(fourth) == {}


def test_discovered_tool_still_checks_capability_and_inner_budget(bots, monkeypatch):
    import json
    from trade_compass_agent.bots.context import BotRuntimeContext
    from trade_compass_agent.runtime.loop import AgentLoop
    from trade_compass_agent.config import AppConfig
    bot = create(bots)
    bots.send(bot['id'], MessageInput(request_id=key(), content='研究'))
    bots.finish(bots.claim('coordinate'), Action(kind='start_work', title='研究', objective='研究', text='收到'))
    context = BotRuntimeContext(bots, bots.claim('work'))
    loop = AgentLoop.from_config(AppConfig(data_dir=bots.data_dir, memory_dir=bots.memory_dir, data_provider='sample'), bot_context=context)
    assert 'get_bars' not in {s['function']['name'] for s in loop._tools.schemas}
    assert 'error' in loop._tools.execute('bot_tool_info', {'name': 'place_paper_trade'})
    assert 'error' in loop._tools.execute('bot_use_tool', {'name': 'get_bars', 'arguments': {}})
    info = json.loads(loop._tools.execute('bot_tool_info', {'name': 'get_bars'}))
    assert info['function']['name'] == 'get_bars'
    monkeypatch.setattr('trade_compass_agent.runtime.tools.registry.tool_get_bars', lambda *a, **k: '{"authorized":true}')
    assert json.loads(loop._tools.execute('bot_use_tool', {'name': 'get_bars', 'arguments': {'symbol': '600000'}}))['authorized']
    # Revocation fences even a previously discovered tool.
    bots.control(bot['id'], ControlInput(request_id=key(), expected_revision=1, action='pause_all'))
    assert 'error' in loop._tools.execute('bot_use_tool', {'name': 'get_bars', 'arguments': {'symbol': '600000'}})


def test_pause_resume_keeps_progress_and_fences_old_lease(bots):
    bot = create(bots)
    bots.send(bot['id'], MessageInput(request_id=key(), content='研究'))
    bots.finish(bots.claim('coordinate'), Action(kind='start_work', title='研究', objective='研究', text='收到'))
    first = bots.claim('work')
    bots.checkpoint(first, [('get_bars', '{"receipt":"kept"}')])
    active = bots.claim('work')
    paused = bots.control(bot['id'], ControlInput(request_id=key(), expected_revision=1, action='pause_all'))
    assert not bots.valid(active)
    bots.control(bot['id'], ControlInput(request_id=key(), expected_revision=paused['revision'], action='resume_all'))
    resumed = bots.claim('work')
    assert resumed['work']['id'] == first['work']['id']
    assert bots.execution_checkpoint(resumed)['evidence'][0][0] == 'get_bars'
    with pytest.raises(BotError):
        bots.finish(active, Action(kind='finish_work', text='过期结果'))


@pytest.mark.parametrize('action', ['pause_all', 'resume_all'])
def test_archived_bot_requires_explicit_restore(bots, action):
    bot = create(bots)
    bot_id = bot['id']
    bots.send(bot_id, MessageInput(request_id=key(), content='保留原研究'))
    bots.finish(bots.claim('coordinate'), Action(kind='start_work', title='原研究', objective='核对原资料', text='收到'))
    archived = bots.control(bot_id, ControlInput(request_id=key(), expected_revision=bot['revision'], action='archive'))
    reopened = BotService(bots.data_dir, bots.memory_dir)
    before = reopened.snapshot(bot_id)

    with pytest.raises(BotError, match='请先恢复') as rejected:
        reopened.control(bot_id, ControlInput(request_id=key(), expected_revision=archived['revision'], action=action))
    assert rejected.value.code == 'archived'
    after = reopened.snapshot(bot_id)
    for field in ('bot', 'work', 'runs', 'messages'):
        assert after[field] == before[field]
    assert reopened.claim('work') is None

    reopened.control(bot_id, ControlInput(request_id=key(), expected_revision=archived['revision'], action='restore'))
    resumed = reopened.claim('work')
    assert resumed['work']['id'] == before['work'][0]['id']
    assert reopened.snapshot(bot_id)['messages'] == before['messages']


def test_deadline_recovery_cooldown_and_stop_are_bounded(bots):
    bot = create(bots)
    bots.send(bot['id'], MessageInput(request_id=key(), content='研究'))
    bots.finish(bots.claim('coordinate'), Action(kind='start_work', title='研究', objective='研究', text='收到'))
    first = bots.claim('work')
    with bots.connect(write=True) as db:
        db.execute("UPDATE bot_runs SET lease_until='2000-01-01' WHERE run_id=?", (first['run_id'],))
    bots.maintain(automatic=False)
    assert not bots.valid(first)
    assert bots.claim('work') is None  # persisted retry deadline
    with bots.connect(write=True) as db:
        db.execute("UPDATE bot_runs SET retry_after='2000-01-01' WHERE run_id=?", (first['run_id'],))
    second = BotService(bots.data_dir, bots.memory_dir).claim('work')
    assert second
    bots.fail(second, '二次失败')
    assert bots.snapshot(bot['id'])['work'][0]['state'] == 'failed'
    assert bots.claim('work') is None


def test_memory_remove_is_private_versioned_and_idempotent(bots):
    from trade_compass_agent.bots.models import RevisionCommand
    one, two = create(bots), create(bots)
    memory = bots.save_memory(one['id'], MemoryInput(request_id=key(), content='只在样本外评估'))
    request = RevisionCommand(request_id=key(), expected_revision=1)
    with pytest.raises(BotError):
        bots.remove_memory(two['id'], memory['id'], request)
    assert bots.remove_memory(one['id'], memory['id'], request) == bots.remove_memory(one['id'], memory['id'], request)
    assert bots.snapshot(one['id'])['memory'][0]['state'] == 'removed'
    with bots.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM bot_memory_revisions').fetchone()[0] == 2


def test_notification_lost_ack_deduplicates_and_image_original_survives(bots):
    import base64
    import io
    from PIL import Image
    buffer = io.BytesIO()
    Image.new('RGB', (2, 2), 'white').save(buffer, format='PNG')
    bot = create(bots)
    received = bots.send(bot['id'], MessageInput(request_id=key(), content='读图', sources=[SourceInput(name='note.png', media_type='image/png', content=base64.b64encode(buffer.getvalue()).decode())]))
    assert base64.b64decode(bots.image_attachments(bot['id'], received['source_ids'])[0]['content']) == buffer.getvalue()
    bots.finish(bots.claim('coordinate'), Action(kind='ask_user', text='确认图片中的日期', question='这份笔记的日期是哪一天？'))
    with bots.connect(write=True) as db:
        db.execute("UPDATE bot_outbox SET state='pending'")
    bots.flush_outbox()
    from trade_compass_agent.ops.notifications import JsonNotificationStore
    events = JsonNotificationStore(bots.data_dir / 'notifications.jsonl').events()
    assert len(events) == 1
    assert len(bots.snapshot(bot['id'])['messages']) == 2


def test_tool_schema_preserves_business_fields_named_title(bots):
    from trade_compass_agent.bots.context import BotRuntimeContext
    bot = create(bots)
    bots.send(bot['id'], MessageInput(request_id=key(), content='研究'))
    context = BotRuntimeContext(bots, bots.claim('coordinate'))
    schema = context.schemas[0]['function']['parameters']
    assert 'title' in schema['properties']
    bots.finish(context.claim, Action(kind='start_work', title='研究', objective='研究', text='收到'))
    worker = BotRuntimeContext(bots, bots.claim('work'))
    schema = worker.schemas[0]['function']['parameters']
    study = schema['$defs']['StudyDocument']
    assert set(study['required']) <= set(study['properties'])
    assert 'title' in study['properties']


def test_experiment_facts_bind_symbols_units_and_sample_boundary():
    import json
    from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog
    receipt = {'experiment_id': 'owned', 'method': 'event_statistics', 'is_sample': True,
               'parameters': {'symbol': '600000', 'start_date': '2024-01-01', 'end_date': '2024-06-01'},
               'claim_id': 'c1', 'source_id': 's1', 'events': {'count': 12, 'mean_return': .025, 'positive_fraction': .75},
               'baseline': {'count': 80, 'mean_return': .01}, 'dataset_sha256': 'frozen'}
    catalog = EvidenceCatalog.build([('bot_run_experiment', json.dumps(receipt))], run_scope='test')
    means = [f for f in catalog.facts.values() if f.pointer.endswith('/mean_return')]
    assert {f.value for f in means} == {'2.500', '1.00'}
    assert all(f.entity == '600000' and f.unit == '%' and '示例数据' in f.source for f in means)
    assert {f.metric for f in means} == {'/events/mean_return', '/baseline/mean_return'}
    assert not EvidenceCatalog.build([('bot_run_experiment', json.dumps({**receipt, 'experiment_id': None}))], run_scope='test').facts


def test_honest_evidence_gap_is_not_execution_failure(bots):
    bot = create(bots)
    for complete in (True, False):
        bots.send(bot['id'], MessageInput(request_id=key(), content='评议证据缺口'))
        bots.finish(bots.claim('coordinate'), Action(kind='start_work', title='评议', objective='说明证据不足', text='收到'))
        worker = bots.claim('work')
        verification = {'report': 'partial', 'execution': 'completed', 'data': 'insufficient',
                        'findings': [{'category': 'data' if complete else 'review', 'code': 'gap', 'message': '资料不足'}]}
        bots.finish(worker, Action(kind='finish_work', text='证据不足，不能作出该投资判断。'), degraded=True, verification=verification)
        work = next(w for w in bots.snapshot(bot['id'])['work'] if w['id'] == worker['work']['id'])
        assert work['state'] == ('completed' if complete else 'failed')
        assert bots.snapshot(bot['id'])['runs'][0]['status'] == 'degraded'


def test_event_validation_rejects_wrong_instrument_before_calculation(bots):
    from types import SimpleNamespace
    from trade_compass_agent.bots.experiments import ExperimentRequest, run_experiment
    request = ExperimentRequest(claim_id='c1', source_id='s1', method='event_statistics', symbol='600000', start_date='2024-01-01', end_date='2025-01-01')
    stack = SimpleNamespace(provider=SimpleNamespace(get_bars=lambda *a, **k: [SimpleNamespace(symbol='600519', timeframe='1d')]))
    with pytest.raises(ValueError, match='标的或周期'):
        run_experiment(stack, request, bots.data_dir)


def test_original_source_download_checks_ownership(client):
    one = client.post('/api/bots', json={'request_id': key(), 'name': '一', 'instructions': '研究'}).json()['id']
    two = client.post('/api/bots', json={'request_id': key(), 'name': '二', 'instructions': '研究'}).json()['id']
    source = client.post(f'/api/bots/{one}/messages', json={'request_id': key(), 'content': '我的原始笔记'}).json()['source_ids'][0]
    response = client.get(f'/api/bots/{one}/sources/{source}/original')
    assert response.status_code == 200 and response.content.decode() == '我的原始笔记'
    assert 'attachment' in response.headers['content-disposition']
    assert client.get(f'/api/bots/{two}/sources/{source}/original').status_code == 404


def test_bot_progress_has_no_fixed_deadline_for_coordinate_or_work(bots):
    bot = create(bots)
    assert bot['spec']['budget']['run_seconds'] == 900
    bots.send(bot['id'], MessageInput(request_id=key(), content='研究'))
    coordinate = bots.claim('coordinate')
    assert coordinate['deadline'] is None
    assert bots.valid(coordinate)
    bots.finish(coordinate, Action(kind='start_work', title='研究', objective='研究', text='收到'))
    worker = bots.claim('work')
    assert worker['deadline'] is None
    assert bots.valid(worker)


def test_budget_upgrade_preserves_history_checkpoint_and_later_user_choice(bots):
    import json
    from trade_compass_agent.bots.models import Budget, UpdateBot
    from trade_compass_agent.bots.store import digest, encode
    bot = bots.create(CreateBot(name='旧 Bot', instructions='研究', request_id=key(), budget=Budget(run_seconds=180)))
    bots.send(bot['id'], MessageInput(request_id=key(), content='原始要求'))
    bots.finish(bots.claim('coordinate'), Action(kind='start_work', title='研究', objective='研究', text='收到'))
    first = bots.claim('work')
    bots.checkpoint(first, [('bot_run_experiment', '{"experiment_id":"saved"}')])
    with bots.connect(write=True) as db:
        cp = json.loads(db.execute('SELECT checkpoint FROM bot_runs WHERE run_id=?', (first['run_id'],)).fetchone()[0])
        cp['policy'] = digest({k: v for k,v in first['bot']['spec'].items() if k != 'autonomy_enabled'})
        db.execute('UPDATE bot_runs SET checkpoint=? WHERE run_id=?', (encode(cp), first['run_id']))
        db.execute('DELETE FROM bot_schema WHERE version=2')  # prior distribution
    original_history = bots.snapshot(bot['id'])['messages']
    reopened = BotService(bots.data_dir, bots.memory_dir)
    upgraded = reopened.get(bot['id'])
    assert upgraded['spec']['budget'] == {**bot['spec']['budget'], 'run_seconds': 900}
    assert reopened.snapshot(bot['id'])['messages'] == original_history
    with reopened.connect() as db:
        original = json.loads(db.execute('SELECT snapshot FROM bot_revisions WHERE bot_id=? AND revision=1', (bot['id'],)).fetchone()[0])
    assert original['spec']['budget']['run_seconds'] == 180
    continued = reopened.claim('work')
    assert reopened.execution_checkpoint(continued)['evidence'] == [['bot_run_experiment', '{"experiment_id":"saved"}']]
    lower = {**upgraded['spec'], 'budget': {**upgraded['spec']['budget'], 'run_seconds': 300}}
    reopened.update(bot['id'], UpdateBot(**lower, expected_revision=upgraded['revision'], request_id=key()))
    assert BotService(bots.data_dir, bots.memory_dir).get(bot['id'])['spec']['budget']['run_seconds'] == 300
    assert reopened.valid(continued)  # already admitted deadline stays fixed
    # A change in instructions still fences running work and its old evidence.
    current = reopened.get(bot['id'])
    restricted = {**current['spec'], 'instructions': '按更新后的研判口径研究'}
    reopened.update(bot['id'], UpdateBot(**restricted, expected_revision=current['revision'], request_id=key()))
    assert not reopened.valid(continued)
    assert reopened.execution_checkpoint({**continued, 'bot': reopened.get(bot['id'])}) == {}


def test_bot_model_timeout_uses_config_and_preserves_parent_deadline(bots, monkeypatch):
    import time
    from dataclasses import replace
    from types import SimpleNamespace
    from trade_compass_agent.config import AppConfig
    from trade_compass_agent.bots.runtime import BotExecutor
    from trade_compass_agent.llm.providers import llm_request_deadline, _remaining_request_time
    bot = create(bots)
    bots.send(bot['id'], MessageInput(request_id=key(), content='你好'))
    claim = bots.claim('coordinate')
    config = AppConfig(data_dir=bots.data_dir, memory_dir=bots.memory_dir)
    config = replace(config, llm=replace(config.llm, timeout=60))
    def factory(actual, **kwargs):
        assert actual.llm.timeout == 60
        def turn(*args, **kwargs):
            assert 0 < _remaining_request_time() <= 30
            return SimpleNamespace(summary='你好', interrupted=False, degraded=False, verification={})
        return SimpleNamespace(run_turn=turn)
    monkeypatch.setattr('trade_compass_agent.bots.runtime.AgentLoop.from_config', factory)
    monkeypatch.setattr(BotExecutor, '_review_user_request', staticmethod(lambda *_: {'kind': 'reply'}))
    with llm_request_deadline(time.monotonic() + 30):
        BotExecutor(config, bots).execute(claim)
    assert config.llm.timeout == 60  # non-Bot configuration is unchanged
    assert bots.snapshot(bot['id'])['messages'][-1]['content'] == '你好'


def test_configured_root_alias_is_readable_but_source_symlink_is_rejected(tmp_path):
    real = tmp_path / 'actual-root'
    real.mkdir()
    alias = tmp_path / 'configured-root'
    alias.symlink_to(real, target_is_directory=True)
    service = BotService(alias / 'data', alias / 'memory')
    bot = create(service)
    received = service.send(bot['id'], MessageInput(request_id=key(), content='原始笔记'))
    source_id = received['source_ids'][0]
    source = service.read_source(bot['id'], source_id)
    assert source['content'] == '原始笔记'
    path = service.data_dir / source['path']
    backup = path.with_suffix('.original')
    path.rename(backup)
    path.symlink_to(backup)
    with pytest.raises(BotError, match='资料路径不可用'):
        service.read_source(bot['id'], source_id)


def test_bot_reply_keeps_internal_action_out_of_visible_history(bots, monkeypatch):
    import json
    from types import SimpleNamespace
    from trade_compass_agent.bots.runtime import BotExecutor
    from trade_compass_agent.config import AppConfig, LLMConfig
    from trade_compass_agent.llm.providers import ChatCompletion, ToolCall

    config = AppConfig(data_dir=bots.data_dir, memory_dir=bots.memory_dir, data_provider="sample",
                       llm=LLMConfig(provider="lmstudio", model="qwen3.6-35b-a3b"))
    bot_id = bots.ensure_primary_bot()
    bots.send(bot_id, MessageInput(request_id=key(), content="模拟价格从10元到11元，涨了多少？"))
    answer = "涨了1元。"
    reply = ToolCall("answer", "bot_decide", json.dumps({"kind": "reply", "text": answer}))
    client = SimpleNamespace(name="test", stream_complete=lambda *args, **kw: (
        ChatCompletion(content="", tool_calls=[reply]) if kw.get("tools", True)
        else ChatCompletion(content='{"kind":"reply"}')
    ))
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda *args, **kwargs: client)
    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client", lambda *args, **kwargs: client)
    BotExecutor(config, bots).execute(bots.claim("coordinate", config=config))
    messages = BotService(bots.data_dir, bots.memory_dir).snapshot(bot_id)["messages"]
    assert [m["content"] for m in messages if m["role"] == "assistant"] == [answer]


def test_bot_can_finish_after_fifteen_minutes_but_expired_parent_fences_writes(bots, monkeypatch):
    from datetime import timezone
    from trade_compass_agent.bots import store

    class Clock(datetime):
        elapsed = 0

        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(seconds=cls.elapsed)

    monkeypatch.setattr(store, 'datetime', Clock)
    bot = create(bots)
    bots.send(bot['id'], MessageInput(request_id=key(), content='研究'))
    claim = bots.claim('coordinate')
    for _ in range(46):
        Clock.elapsed += 20
        assert bots.heartbeat(claim)
    bots.maintain(automatic=False)
    assert bots.valid(claim)
    bots.finish(claim, Action(kind='start_work', title='分析', objective='核实资料', text='已接收'))
    until = (Clock.now(timezone.utc) + timedelta(seconds=10)).isoformat()
    work = bots.claim('work', parent_deadline=until)
    assert work['deadline'] == until
    Clock.elapsed += 11
    assert not bots.heartbeat(work)
    bots.maintain(automatic=False)
    assert not bots.valid(work)
    assert not bots.snapshot(bot['id'])['artifacts']
