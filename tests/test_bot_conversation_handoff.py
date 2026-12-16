import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from trade_compass_agent.bots import store
from trade_compass_agent.bots.cascades import SHANGHAI
from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.models import Action, CreateBot, MessageInput, SourceInput
from trade_compass_agent.bots.runtime import BotExecutor, build_prompt
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.config import AppConfig
from trade_compass_agent.llm.providers import _reasoning_output_limit
from trade_compass_agent.runtime.exceptions import LLMIncompleteResponseError, LLMOutputLimitError
from trade_compass_agent.runtime.loop import AgentLoop
from trade_compass_agent.runtime.market_stack import MarketStack
from trade_compass_agent.runtime.types import TurnResponse
from trade_compass_agent.runtime.tools.registry import ToolRegistry


def topic_offer(subject, sources=(), sessions=None):
    return Action(kind="offer_follow_up", text="可以先区分传闻和已披露的信息。", title=f"核对{subject}",
                  objective="先读已披露资料和目前可核实的走势", related_inputs=list(sources),
                  offered_research={"subject": subject, "sessions": sessions})


def send(service, bot, text, **fields):
    return service.send(bot, MessageInput(request_id=uuid4().hex, content=text, **fields))


def ask(service, bot, subject="贵州茅台", sessions=2):
    prior = send(service, bot, f"我们先聊聊{subject}，比较时只看公开资料。")
    service.finish(service.claim("coordinate"), Action(kind="reply", text="先核对披露范围。"))
    send(service, bot, "下次披露可能会影响刚才的判断。")
    service.finish(service.claim("coordinate"), topic_offer(subject, [prior["message_id"]], sessions))
    view = service.snapshot(bot)
    return next(q for q in view["attentions"] if q["state"] == "open")


@pytest.fixture
def scene(tmp_path, monkeypatch):
    at = [datetime(2026, 12, 5, 20, 0, tzinfo=SHANGHAI)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at[0].astimezone(tz) if tz else at[0].replace(tzinfo=None)

    monkeypatch.setattr(store, "datetime", Clock)
    service = BotService(tmp_path / "data", tmp_path / "memory")
    return service, service.ensure_primary_bot(), at


def test_independent_talk_and_offer_leave_no_background_queue(scene, monkeypatch):
    service, bot, _ = scene
    external = []
    monkeypatch.setattr(service, "_notify_external_im_reminder", lambda **v: external.append(v))
    offer = ask(service, bot)
    view = service.snapshot(bot)
    assert not view["work"] and not external
    assert offer["kind"] == "question"
    assert "每个沪深交易日 15:30（上海时间）复查，共 2 次" in view["messages"][-1]["content"]
    assert "要不要我跟进「贵州茅台」" in view["messages"][-1]["content"]
    send(service, bot, "贵州茅台的另一个风险是什么？")
    service.finish(service.claim("coordinate"), topic_offer("贵州茅台"))
    assert len(service.snapshot(bot)["attentions"]) == 1
    assert service.claim("work") is None


@pytest.mark.parametrize(("reply", "choice"), [("就这么安排", "accept"), ("不用，先聊聊", "decline"),
                                              ("这个方案看起来不错", "discuss")])
def test_model_decision_has_to_accept_the_bound_offer_revision(scene, monkeypatch, reply, choice):
    service, bot, _ = scene
    offer = ask(service, bot, "长江电力")
    payload = {"attention_id": offer["id"], "expected_revision": offer["revision"]}
    message = MessageInput(request_id=uuid4().hex, content=reply, reply_to_question=payload)
    result = service.send(bot, message)
    assert service.send(bot, message) == result
    reopened = BotService(service.data_dir, service.memory_dir)
    claim = reopened.claim("coordinate")
    assert claim["research_offer"]["subject"] == "长江电力"
    assert claim["event"]["payload"]["current_reply"] == reply
    monkeypatch.setattr(BotExecutor, "_review_user_request", staticmethod(
        lambda config, request, instructions, cancelled: {"kind": choice},
    ))
    decision = BotExecutor._follow_up_reply(None, claim["event"], claim["research_offer"], None)
    assert decision == choice
    if choice != "accept":
        with pytest.raises(BotError, match="明确接受"):
            reopened.finish(claim, Action(kind="accept_follow_up"))
        reopened.finish(claim, Action(kind="reply", text="好的，先聊风险。"))
        assert reopened.claim("work") is None
        return
    reopened.finish(claim, Action(kind="accept_follow_up"), accepted_follow_up=True)
    worker = reopened.claim("work")
    task = reopened.work_input(bot, worker["work"]["id"])
    assert [m["content"] for m in task["instructions"]] == [
        "我们先聊聊长江电力，比较时只看公开资料。", "下次披露可能会影响刚才的判断。", reply,
    ]
    assert worker["work_plan"] == "先读已披露资料和目前可核实的走势"
    assert worker["research_tracking"]["sessions"] == 2
    context = BotRuntimeContext(reopened, worker)
    tools = ToolRegistry(MarketStack.from_config(AppConfig(
        data_dir=reopened.data_dir, memory_dir=reopened.memory_dir, data_provider="sample",
    )), bot_context=context, memory_actor="bot")
    exposed = {schema["function"]["name"] for schema in tools.schemas}
    forbidden = {"bot_create_lab", "bot_trade_lab", "bot_use_tool", "place_paper_trade"}
    assert "get_bars" in exposed
    assert forbidden.isdisjoint(exposed | context.allowed_tools)
    bars = json.loads(tools.execute("get_bars", {"symbol": "600900", "timeframe": "1d", "limit": 2}))
    assert bars["provider"] == "sample" and bars["symbol"] == "600900" and bars["returned_count"] == 2
    with pytest.raises(BotError, match="只读"):
        reopened.finish(worker, Action(kind="propose_rules", proposed_rules="扩大权限"))
    assert len(reopened.snapshot(bot)["work"]) == 1


def test_finite_tracking_has_a_real_end(scene):
    service, bot, at = scene
    offer = ask(service, bot, "中证红利", 2)
    send(service, bot, "好", reply_to_question={"attention_id": offer["id"], "expected_revision": offer["revision"]})
    service.finish(service.claim("coordinate"), Action(kind="accept_follow_up"), accepted_follow_up=True)
    work = service.claim("work")
    assert work["research_tracking"]["recurring"]
    service.finish(work, Action(kind="finish_work", text="首轮已交付。"))
    assert service.snapshot(bot)["work"][0]["state"] == "waiting_source"
    for day in (7, 8):
        at[0] = datetime(2026, 12, day, 15, 31, tzinfo=SHANGHAI)
        service.maintain()
        review = service.claim("work")
        assert review["work"]["id"] == work["work"]["id"]
        service.finish(review, Action(kind="finish_work", text="复查已完成。", material_change=False))
    at[0] = datetime(2026, 12, 9, 16, 0, tzinfo=SHANGHAI)
    service.maintain()
    assert service.claim("work") is None
    assert all(w["state"] == "completed" for w in service.snapshot(bot)["work"])


def test_multiturn_handoff_and_conflicting_task_selection(scene):
    service, bot, _ = scene
    prior = send(service, bot, "只看国内黄金 ETF，用日线，排除期货。我们先聊。")
    service.finish(service.claim("coordinate"), Action(kind="reply", text="可以。"))
    send(service, bot, "按刚才的口径先查一轮。")
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="黄金研究", objective="核对市场代理与走势",
                                                       related_inputs=[prior["message_id"]]))
    gold = service.claim("work")
    assert "排除期货" in build_prompt(BotRuntimeContext(service, gold))
    assert "核对市场代理与走势" in build_prompt(BotRuntimeContext(service, gold))
    assert prior["source_ids"][0] in service.work_input(bot, gold["work"]["id"])["source_ids"]
    send(service, bot, "新任务，研究原油。")
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="原油", objective="核对资料"))
    oil = next(w for w in service.snapshot(bot)["work"] if w["title"] == "原油")
    send(service, bot, "把黄金研究改成周线。")
    service.finish(service.claim("coordinate"), Action(kind="revise_work", work_id=oil["id"],
                                                       work_reference={"quote": "黄金研究", "revision": 1}))
    assert all(w["revision"] == 1 for w in service.snapshot(bot)["work"])
    send(service, bot, "把黄金研究改成周线。")
    service.finish(service.claim("coordinate"), Action(kind="revise_work", work_id=gold["work"]["id"],
                                                       work_reference={"quote": "黄金研究", "revision": 1}))
    assert not service.valid(gold)


@pytest.mark.parametrize("command_text", ["停止", "黄金那项先别跟了"])
def test_conversation_stop_cancels_work_and_preserves_other_research(scene, command_text):
    service, bot, at = scene
    send(service, bot, "跟踪黄金反转")
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="黄金研究", objective="持续核对黄金"))
    worker = service.claim("work")
    gold = worker["work"]["id"]
    send(service, bot, "另外核对原油")
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="原油", objective="核对原油"))
    other = next(w for w in service.snapshot(bot)["work"] if w["id"] != gold)
    send(service, bot, command_text)
    claim = service.claim("coordinate")
    context = BotRuntimeContext(service, claim)
    tools = ToolRegistry(MarketStack.from_config(AppConfig(
        data_dir=service.data_dir, memory_dir=service.memory_dir, data_provider="sample",
    )), bot_context=context, memory_actor="bot")
    call = {"kind": "stop_work", "work_id": gold, "work_reference": {"revision": 2},
            "text": "这项工作还在研究。"}
    assert json.loads(tools.execute("bot_decide", call))["code"] == "stale_work_revision"
    assert context.action is None and service.valid(worker)
    call["work_reference"]["revision"] = 1
    receipt = json.loads(tools.execute("bot_decide", call))
    assert receipt == {"state": "cancelled", "work_id": gold, "message": "已停止「黄金研究」。"}
    assert context.stop_committed and not service.valid(worker)

    reopened = BotService(service.data_dir, service.memory_dir)
    reopened.flush_outbox()
    at[0] += timedelta(days=1)
    reopened.maintain()
    view = reopened.snapshot(bot)
    assert view["messages"][-1]["content"] == receipt["message"]
    assert {w["id"]: w["state"] for w in view["work"]} == {gold: "cancelled", other["id"]: "queued"}
    assert reopened.claim("work")["work"]["id"] == other["id"]
    assert reopened.claim("work") is None


def test_foreign_or_later_message_id_cannot_become_user_authority(scene):
    service, bot, _ = scene
    foreign = service.create(CreateBot(name="另一位助手", instructions="独立研究", request_id=uuid4().hex))["id"]
    send(service, bot, "开始整理笔记。")
    claim = service.claim("coordinate")
    later = send(service, bot, "后来才决定使用新口径")
    outside = send(service, foreign, "另一位助手的资料")
    for request in (later, outside):
        with pytest.raises(BotError, match="无法核对"):
            service.finish(claim, Action(kind="start_work", title="整理", objective="整理", related_inputs=[request["message_id"]]))
    assert not service.snapshot(bot)["work"]


def test_only_latest_reply_authorizes_new_work(monkeypatch):
    captured = {}

    def review(config, request, instructions, cancelled):
        captured.update(request)
        return json.loads('{"kind":"decline"}')

    monkeypatch.setattr(BotExecutor, "_review_user_request", staticmethod(review))
    event = {"payload": {"content": "我想研究黄金。\n\n用户补充：不用了。", "current_reply": "不用了。"}}
    offer = {"title": "研究", "subject": "黄金", "plan": "公开资料跟进", "sessions": 5}
    assert BotExecutor._follow_up_reply(None, event, offer, None) == "decline"
    assert captured["用户实际回答"] == "不用了。"


@pytest.mark.parametrize(("decision", "expected", "periodic"), [
    ({"kind": "hold"}, "reply", False),
    ({"kind": "once", "quote": "先做一次"}, "reply", False),
    ({"kind": "recurring", "quote": "先做一次", "sessions": 300}, "reply", False),
    ({"kind": "once", "quote": "前一天说要做"}, "reply", False),
])
def test_schedule_cannot_expand_the_validated_launch_intent(scene, monkeypatch, decision, expected, periodic):
    service, bot, _ = scene
    send(service, bot, "先做一次")
    claim = service.claim("coordinate")
    draft = Action(kind="start_work", title="短研究", objective="查公开记录",
                   tracking={"quote": "先做一次", "review_time": "15:30"})
    monkeypatch.setattr(BotExecutor, "_review_user_request", staticmethod(lambda *a: decision))
    action = BotExecutor(None, service)._authorize_launch(None, claim["event"], draft, None)
    assert action.kind == expected and bool(action.tracking) is periodic
    service.finish(claim, action)
    view = service.snapshot(bot)
    assert len(view["work"]) == (expected == "start_work")
    assert all(not row.get("next_review_at") for row in view["work"])


@pytest.mark.parametrize("review_outcome", ["authorized", "hold", "foreign_quote", "exhausted", "empty", "cancelled"])
def test_launch_review_recovers_only_output_exhaustion_without_replaying_coordination(scene, client, monkeypatch, review_outcome):
    service, bot, _ = scene
    from trade_compass_agent.web import bots_api

    monkeypatch.setattr(bots_api, "service", lambda: service)
    monkeypatch.setattr("trade_compass_agent.bots.runtime.datetime", store.datetime)
    path = f"/api/bots/{bot}"
    latest = "请拟一张模拟订单卡。" if review_outcome != "hold" else "先聊聊账户核对口径，今天不执行。"
    assert client.post(path + "/messages", json={"request_id": uuid4().hex, "content": latest}).status_code == 202
    claim = service.claim("coordinate")
    config = AppConfig(data_dir=service.data_dir, memory_dir=service.memory_dir)
    loops = []
    reviews = []
    stopped = False

    def review(_config, payload, instructions, cancelled):
        nonlocal stopped
        reviews.append((_reasoning_output_limit.get(), payload, instructions))
        assert payload["本轮用户原话"] == latest and not cancelled()
        if review_outcome == "empty":
            raise LLMIncompleteResponseError("模型未返回最终答案")
        if len(reviews) == 1 or review_outcome == "exhausted":
            stopped = review_outcome == "cancelled"
            raise LLMIncompleteResponseError("模型达到输出上限") from LLMOutputLimitError(
                output_limit=_reasoning_output_limit.get(), reasoning_started=True,
            )
        if review_outcome == "hold":
            return {"kind": "hold"}
        return {"kind": "operation", "quote": latest if review_outcome == "authorized" else "前一天要求开工"}

    def factory(_config, *, bot_context, **_kwargs):
        def run_turn(*_args, **_kwargs):
            loops.append(bot_context.claim["run_id"])
            proposed = json.loads(bot_context.execute(
                "bot_decide", {"kind": "start_work", "title": "拟定模拟订单卡", "objective": "准备模拟订单卡",
                               "text": "我会拟卡。"}, None))
            text = "我会拟卡。" if proposed["state"] == "proposed" else "这次先继续讨论。"
            if proposed["state"] == "not_created":
                bot_context.execute("bot_decide", {"kind": "reply", "text": text}, None)
            return TurnResponse("fake", text)
        return SimpleNamespace(run_turn=run_turn)

    monkeypatch.setattr(AgentLoop, "from_config", factory)
    monkeypatch.setattr(BotExecutor, "_review_user_request", staticmethod(review))
    BotExecutor(config, service).execute(claim, stopped=lambda: stopped)

    assert loops == [claim["run_id"]]
    assert [row[0] for row in reviews] == ([3072] if review_outcome in {"empty", "cancelled"} else [3072, 5120])
    assert all(row[1:] == reviews[0][1:] for row in reviews)
    reopened = BotService(service.data_dir, service.memory_dir)
    monkeypatch.setattr(bots_api, "service", lambda: reopened)
    view = client.get(path).json()
    assert len(view["work"]) == (review_outcome == "authorized")
    assert view["messages"][0]["content"] == latest
    assert view["attentions"] == []
    if review_outcome == "authorized":
        work, = view["work"]
        assert work["objective"] == latest and work["state"] == "queued"
        assert view["messages"][-1]["content"] == "我会拟卡。"
    elif review_outcome in {"hold", "foreign_quote"}:
        assert "继续讨论" in view["messages"][-1]["content"]
    else:
        assert view["runs"][0]["status"] == ("skipped" if review_outcome == "cancelled" else "failed")


def test_supervisor_shutdown_requeues_original_conversation_with_saved_receipts(scene, monkeypatch):
    from concurrent.futures import Future

    from trade_compass_agent.bots.runtime import BotSupervisor

    service, bot, at = scene
    at[0] = datetime.now(SHANGHAI)
    sent = send(service, bot, "整理资料后在这里发给我。")
    claim = service.claim("coordinate")
    receipt = ("get_bars", '{"as_of":"2026-12-04","symbol":"518880"}')
    service.save_active_evidence(claim, [receipt])
    config = AppConfig(data_dir=service.data_dir, memory_dir=service.memory_dir)
    closing = BotSupervisor(config)
    closing.active[claim["run_id"]] = (Future(), claim)
    closing.stop()
    closing.executor.execute(claim, service_stopping=closing.stop_event.is_set)
    reopened = BotService(service.data_dir, service.memory_dir)
    assert len(reopened.snapshot(bot)["messages"]) == 1
    retry = reopened.claim("coordinate")
    assert retry["event"]["id"] == sent["event_id"]
    checkpoint = reopened.execution_checkpoint(retry)
    assert checkpoint["evidence"] == [list(receipt)]
    assert checkpoint["cause"] == "ServiceShutdown"
    assert checkpoint["stage"] == "tools"

    def resume_loop(prompt, **kwargs):
        assert "本轮从中断处继续" in prompt and "2026-12-04" in prompt
        return TurnResponse(session_id=retry["session_id"], summary="已根据保存的资料完成整理。")

    monkeypatch.setattr(AgentLoop, "from_config", lambda *args, **kwargs: SimpleNamespace(run_turn=resume_loop))
    monkeypatch.setattr(BotExecutor, "_review_coordination_reply", lambda *args, **kwargs: None)
    BotExecutor(config, reopened).execute(retry)
    reopened.flush_outbox()
    assert [m["content"] for m in reopened.snapshot(bot)["messages"]] == [
        "整理资料后在这里发给我。", "已根据保存的资料完成整理。",
    ]
    assert reopened.claim("coordinate") is None


def test_shutdown_leaves_uncertain_operation_paused(scene):
    service, bot, _ = scene
    send(service, bot, "在原验证仓核对记录。")
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="原验证仓", objective="核对记录"))
    claim = service.claim("work")
    with service.connect(write=True) as db:
        db.execute("INSERT INTO bot_operations(id,run_id,tool,args_digest,state,created_at) VALUES(?,?,?,?,?,?)",
                   ("test-operation", claim["run_id"], "bot_trade_lab", "operation", "unknown", store.now()))
    service.interrupt_for_shutdown(claim)
    assert service.snapshot(bot)["work"][0]["state"] == "paused"
    assert service.claim("work") is None


@pytest.mark.parametrize("request_text", [
    "核对浦发银行最近两条日线。",
    "比较长江电力最近两天的收盘价，我先去忙，做完在这里告诉我。",
])
def test_one_off_research_uses_tool_receipts_in_chat_even_if_agent_proposes_a_job(scene, client, monkeypatch, request_text):
    from trade_compass_agent.llm.providers import ChatCompletion, ToolCall
    from trade_compass_agent.web import bots_api

    service, bot, at = scene
    at[0] = datetime.now(SHANGHAI)
    monkeypatch.setattr(bots_api, "service", lambda: service)
    calls = []
    symbol = "600900" if "长江电力" in request_text else "600000"
    def judge(_config, request, _instructions, _cancelled):
        return {"kind": "inline" if isinstance(request, dict) else "reply"}

    monkeypatch.setattr(BotExecutor, "_review_user_request", staticmethod(judge))

    def complete(messages, *, tools=None, **kwargs):
        calls.append(messages[-1])
        def call(name, arguments):
            return ChatCompletion(content="", tool_calls=[ToolCall(str(len(calls)), name, json.dumps(arguments))])
        if len(calls) == 1:
            exposed = {tool["function"]["name"] for tool in tools}
            assert {"bot_tool_info", "bot_use_tool"} <= exposed and "bot_trade_lab" not in exposed
            return call("bot_decide", {"kind": "start_work", "title": "行情核对", "objective": request_text})
        if len(calls) == 2:
            assert json.loads(messages[-1].content)["state"] == "not_created"
            return call("bot_tool_info", {"name": "get_bars"})
        if len(calls) == 3:
            return call("bot_use_tool", {"name": "get_bars", "arguments": {"symbol": symbol, "timeframe": "1d", "limit": 2}})
        receipt = json.loads(messages[-1].content)
        assert receipt["symbol"] == symbol and receipt["returned_count"] == 2
        text = f"样本行情已核对，{symbol} 返回两条日线。"
        if symbol == "600900":
            text += "\n\n---\n数据来源：sample"
        return call("bot_decide", {"kind": "reply", "text": text})

    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client",
                        lambda *_: SimpleNamespace(stream_complete=complete))
    post = client.post(f"/api/bots/{bot}/messages", json={"request_id": uuid4().hex, "content": request_text})
    assert post.status_code == 202
    claim = service.claim("coordinate")
    config = AppConfig(data_dir=service.data_dir, memory_dir=service.memory_dir, data_provider="sample")
    BotExecutor(config, service).execute(claim)
    reopened = BotService(service.data_dir, service.memory_dir)
    monkeypatch.setattr(bots_api, "service", lambda: reopened)
    view = client.get(f"/api/bots/{bot}").json()
    assert not view["work"] and not view["responsibilities"] and reopened.claim("work") is None
    user_message, answer = view["messages"]
    assert user_message["content"] == request_text
    assert answer["content"].startswith(f"样本行情已核对，{symbol} 返回两条日线。")
    assert answer["content"].count("数据来源：sample") == 1


def test_accepted_one_off_suggestion_researches_in_the_same_conversation(scene, monkeypatch):
    service, bot, at = scene
    at[0] = datetime.now(SHANGHAI)
    offer = ask(service, bot, "长江电力", sessions=None)
    send(service, bot, "好", reply_to_question={"attention_id": offer["id"], "expected_revision": offer["revision"]})
    claim = service.claim("coordinate")
    config = AppConfig(data_dir=service.data_dir, memory_dir=service.memory_dir, data_provider="sample")
    monkeypatch.setattr(BotExecutor, "_review_user_request", staticmethod(lambda *_: {"kind": "accept"}))

    def factory(*_args, bot_context, **_kwargs):
        def run_turn(prompt, **_kw):
            assert "用户已接受上面的单次研究" in prompt
            assert "get_bars" in bot_context.allowed_tools
            return TurnResponse(claim["session_id"], "已在原对话交付这次核对。")
        return SimpleNamespace(run_turn=run_turn)

    monkeypatch.setattr(AgentLoop, "from_config", factory)
    BotExecutor(config, service).execute(claim)
    view = service.snapshot(bot)
    assert not view["work"] and not view["responsibilities"]
    assert view["messages"][-1]["content"] == "已在原对话交付这次核对。"
    assert service.claim("work") is None


def test_external_evidence_blocks_extra_offer_without_blocking_original_reply(scene):
    service, bot, _ = scene
    request = send(service, bot, "读附件，研究红利入场机会。做完发我。", sources=[
        SourceInput(name="资料", content="演练资料表明目前只有第一期数据。"),
    ])
    claim = service.claim("coordinate")
    context = BotRuntimeContext(service, claim)
    assert "第一期" in context.read_source(request["source_ids"][-1])["content"]
    action = topic_offer("红利", sessions=5)
    action.text = "现有资料只有第一期，尚不足以判断是否存在入场机会。"
    service.finish(claim, action)
    view = service.snapshot(bot)
    assert view["messages"][-1]["content"] == action.text
    assert view["messages"][-1]["metadata"]["taint"] == "external"
    assert not view["attentions"] and not view["work"] and not view["responsibilities"]
    assert service.claim("coordinate") is None
