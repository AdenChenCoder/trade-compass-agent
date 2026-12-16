import json
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest

from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.models import Action, MessageInput
from trade_compass_agent.bots.runtime import BotExecutor
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.bots.subagent_journal import BotSubagentJournal
from trade_compass_agent.config import AppConfig, LLMConfig
from trade_compass_agent.llm.providers import ChatCompletion, LLMExecutionCancelled, ToolCall, llm_request_deadline
from trade_compass_agent.runtime.loop import AgentLoop
from trade_compass_agent.runtime.market_stack import MarketStack
from trade_compass_agent.runtime.report_quality import payloads
from trade_compass_agent.runtime.specialists import asset_runner, subagents
from trade_compass_agent.runtime.tools.registry import ToolRegistry

PLAN = {"tasks": [
    {"specialist": "risk_advisor", "task": "核对风险"},
    {"role": "反证核对", "task": "找出反证"},
]}


def config(root, provider="deepseek"):
    return AppConfig(data_dir=root / "data", memory_dir=root / "memory", data_provider="sample",
                     llm=LLMConfig(provider=provider, model="test-model"))


def call(name, args, call_id=None):
    return ChatCompletion(content="", tool_calls=[ToolCall(call_id or uuid4().hex, name, json.dumps(args))])


def test_parent_agent_receives_both_parallel_results_and_their_actual_receipts(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    rendezvous = Barrier(2, timeout=5)
    result = {}

    class Child:
        def complete(self, messages, *, tools=None):
            names = {schema["function"]["name"] for schema in tools}
            assert "get_bars" in names
            assert {"place_paper_trade", subagents.TOOL}.isdisjoint(names)
            if messages[-1].role == "user":
                rendezvous.wait()
                return call("get_bars", {"symbol": "600000", "limit": 2})
            received = json.loads(messages[-1].content)
            assert received["symbol"] == "600000"
            label = messages[1].content
            return call("submit_subagent_result", {"report_markdown": label, "incomplete_reason": None})

    def parent(messages, *, tools=None, **kwargs):
        assert subagents.TOOL in {schema["function"]["name"] for schema in tools}
        if messages[-1].role == "user":
            return call(subagents.TOOL, PLAN)
        result.update(json.loads(messages[-1].content))
        return ChatCompletion(content="风险和反证已分别核对。")

    monkeypatch.setattr(asset_runner, "create_chat_client", lambda _: Child())
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client",
                        lambda _: SimpleNamespace(stream_complete=parent))
    reply = AgentLoop.from_config(cfg).run_turn("请分别核对风险和寻找反证")
    assert reply.summary.startswith("风险和反证已分别核对")
    assert [item["status"] for item in result["results"]] == ["completed", "completed"]
    assert [item["specialist"] for item in result["results"]] == ["risk_advisor", "反证核对"]
    observed = [value["symbol"] for tool, value in payloads([(subagents.TOOL, json.dumps(result))])
                if tool == "get_bars"]
    assert observed == ["600000", "600000"]


def test_bot_resumes_only_unfinished_children_and_delivers_to_original_conversation(tmp_path, monkeypatch):
    cfg = config(tmp_path, "lmstudio")
    svc = BotService(cfg.data_dir, cfg.memory_dir)
    primary = svc.ensure_primary_bot()
    receipt = svc.send(primary, MessageInput(request_id=uuid4().hex, content="请分别核对风险和反证"))
    first = svc.claim("coordinate")
    progress = []

    class LostProcess(BaseException):
        pass

    def invoke(profile, task, **kwargs):
        progress.append(profile.id)
        if profile.id == "temporary" and progress.count("temporary") == 1:
            raise LostProcess()
        return {"report_markdown": task, "incomplete_reason": None}

    monkeypatch.setattr(subagents, "run_scoped_specialist", invoke)
    stack = MarketStack.from_config(cfg)
    with pytest.raises(LostProcess):
        ToolRegistry(stack, bot_context=BotRuntimeContext(svc, first)).execute(subagents.TOOL, PLAN)
    with svc.connect(write=True) as db:
        db.execute("UPDATE bot_runs SET lease_until='2000-01-01' WHERE run_id=?", (first["run_id"],))

    restored = BotService(cfg.data_dir, cfg.memory_dir)
    restored.maintain(automatic=False, config=cfg)
    with restored.connect(write=True) as db:
        db.execute("UPDATE bot_runs SET retry_after='2000-01-01' WHERE run_id=?", (first["run_id"],))
    second = restored.claim("coordinate")
    assert second["event"]["id"] == receipt["event_id"]
    assert second["run_id"] != first["run_id"]
    journal = BotSubagentJournal(restored, second)
    batch_id, _ = journal.plans()[0]

    def parent(messages, *, tools=None, **kwargs):
        evidence = messages[-1].content
        assert batch_id in evidence and "核对风险" in evidence and "找出反证" in evidence
        return call("bot_decide", {"kind": "reply", "text": "风险和反证都已核对，结果已汇总。"})

    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client",
                        lambda _: SimpleNamespace(stream_complete=parent))
    monkeypatch.setattr(BotExecutor, "_review_user_request", staticmethod(lambda *_: {"kind": "reply"}))
    BotExecutor(cfg, restored).execute(second)
    assert restored.snapshot(primary)["messages"][-1]["content"] == "风险和反证都已核对，结果已汇总。"
    assert progress == ["risk_advisor", "temporary", "temporary"]
    with pytest.raises(BotError, match="父任务"):
        BotSubagentJournal(svc, first).save(batch_id, 0, {"output": "迟到结果"})


def test_bot_work_passes_a_completed_batch_to_the_next_execution_stage(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    svc = BotService(cfg.data_dir, cfg.memory_dir)
    primary = svc.ensure_primary_bot()
    svc.send(primary, MessageInput(request_id=uuid4().hex, content="请研究两种相反的假设"))
    svc.finish(svc.claim("coordinate"), Action(kind="start_work", title="假设研究", objective="检查相反的假设"))
    calls = []

    def invoke(profile, task, **kwargs):
        calls.append(profile.id)
        return {"report_markdown": "独立分析结果已取得", "incomplete_reason": None}

    def dispatch(messages, *, tools=None, **kwargs):
        return call(subagents.TOOL, PLAN)

    monkeypatch.setattr(subagents, "run_scoped_specialist", invoke)
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client",
                        lambda _: SimpleNamespace(stream_complete=dispatch))
    BotExecutor(cfg, svc).execute(svc.claim("work"))
    second = svc.claim("work")
    assert second["work"]["continuation_count"] == 1

    def consult(messages, *, tools=None, **kwargs):
        assert "独立分析结果已取得" in messages[-1].content
        return call("bot_decide", {"kind": "ask_user", "question": "能补充用于下一步核对的原始资料吗？"})

    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client",
                        lambda _: SimpleNamespace(stream_complete=consult))
    BotExecutor(cfg, svc).execute(second)
    assert "能补充用于下一步核对的原始资料吗？" in svc.snapshot(primary)["messages"][-1]["content"]
    assert sorted(calls) == ["risk_advisor", "temporary"]


@pytest.mark.parametrize("selection", ["trade", "subtask", "plain", "limited"])
def test_child_cannot_escape_permission_or_claim_incomplete_is_finished(tmp_path, monkeypatch, selection):
    cfg = config(tmp_path)
    reads = []
    prohibited = {"trade": "place_paper_trade", "subtask": subagents.TOOL}.get(selection)

    class Child:
        def complete(self, messages, *, tools=None):
            if prohibited and messages[-1].role == "user":
                return call(prohibited, {})
            if prohibited:
                assert json.loads(messages[-1].content)["error"]
            return ChatCompletion(content="已经取得部分材料。", incomplete_reason="截断" if selection == "limited" else "")

    monkeypatch.setattr(asset_runner, "create_chat_client", lambda _: Child())
    output = asset_runner.run_scoped_specialist(
        subagents._profiles()["risk_advisor"], "核对风险", config=cfg, schemas=[],
        execute_tool=lambda *args: reads.append(args), max_rounds=3,
    )
    assert output["incomplete_reason"] and output["report_markdown"] == "已经取得部分材料。"
    assert not reads


@pytest.mark.parametrize("gap", [None, "null", "缺少第二条原始记录"])
def test_child_can_submit_its_existing_draft_after_a_plain_response(tmp_path, monkeypatch, gap):
    cfg = config(tmp_path)
    draft = "两条已有收盘记录足以完成比较。"
    queries = []
    receipt = '{"symbol":"600000"}'

    class Child:
        def complete(self, messages, *, tools=None):
            if messages[-1].role == "user" and len(messages) == 2:
                return call("get_bars", {"symbol": "600000"})
            if messages[-1].role == "tool":
                return ChatCompletion(content=draft)
            assert tools[0]["function"]["name"] == "submit_subagent_result" and len(tools) == 1
            assert [m.content for m in messages if m.role == "tool"] == [receipt]
            assert messages[-2].content == draft
            return call("submit_subagent_result", {"report_markdown": draft, "incomplete_reason": gap})

    def query(name, args):
        queries.append((name, args))
        return receipt

    monkeypatch.setattr(asset_runner, "create_chat_client", lambda _: Child())
    output = asset_runner.run_scoped_specialist(
        subagents._profiles()["risk_advisor"], "核对两条日线", config=cfg,
        schemas=[{"function": {"name": "get_bars"}}], execute_tool=query, max_rounds=3,
    )
    assert output["report_markdown"] == draft
    assert output["incomplete_reason"] == (None if gap == "null" else gap)
    assert queries == [("get_bars", {"symbol": "600000"})]


def test_late_child_completion_cannot_be_committed(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    cancelled = False

    class Child:
        def complete(self, messages, *, tools=None):
            nonlocal cancelled
            cancelled = True
            return call("submit_subagent_result", {"report_markdown": "迟到正文", "incomplete_reason": None})

    monkeypatch.setattr(asset_runner, "create_chat_client", lambda _: Child())
    with llm_request_deadline(None, is_cancelled=lambda: cancelled), pytest.raises(LLMExecutionCancelled):
        asset_runner.run_scoped_specialist(subagents._profiles()["risk_advisor"], "核对风险", config=cfg,
                                           schemas=[], execute_tool=lambda *_: "", max_rounds=3)


def test_work_checkpoints_do_not_cross_research_rounds(tmp_path, monkeypatch):
    svc = BotService(tmp_path / "data", tmp_path / "memory")
    claim = {"bot": {"id": "bot"}, "work": {"id": "work", "revision": 2, "continuation_count": 1}}
    monkeypatch.setattr(svc, "_checkpoint_policy", lambda _: "policy")
    tuesday = {"research_tracking": {"current_review": {"scheduled_for": "2026-12-15"}}}
    wednesday = {"research_tracking": {"current_review": {"scheduled_for": "2026-12-16"}}}
    first = BotSubagentJournal(svc, {**claim, **tuesday})
    assert first.scope == BotSubagentJournal(svc, {**claim, **tuesday, "run_id": "new"}).scope
    assert first.scope != BotSubagentJournal(svc, {**claim, **wednesday}).scope
    assert first.scope != BotSubagentJournal(svc, {**claim, **tuesday,
                                                  "work": {**claim["work"], "continuation_count": 2}}).scope


def test_parallel_subagent_receipts_keep_each_market_provider(tmp_path, monkeypatch):
    from dataclasses import replace
    from datetime import datetime
    from trade_compass_agent.data.providers import ChainProvider, ProviderError
    from trade_compass_agent.domain import Bar

    class Feed:
        allow_historical = True

        def __init__(self, name, symbol):
            self.name, self.symbol = name, symbol

        def get_bars(self, symbol, **kwargs):
            if symbol != self.symbol:
                raise ProviderError("证券不在本数据源")
            return [Bar(symbol=symbol, timestamp=datetime(2025, 12, 4),
                        open=10, high=11, low=9, close=10, volume=100)]

    chain = ChainProvider([Feed("first", "600000"), Feed("second", "600900")])
    real_get_bars = chain.get_bars
    both_read = Barrier(2, timeout=5)

    def get_bars(*args, **kwargs):
        bars = real_get_bars(*args, **kwargs)
        both_read.wait()
        return bars

    monkeypatch.setattr(chain, "get_bars", get_bars)

    class Child:
        def complete(self, messages, *, tools=None):
            if messages[-1].role == "user":
                return call("get_bars", {"symbol": messages[1].content, "limit": 1})
            return call("submit_subagent_result", {"report_markdown": "已读取", "incomplete_reason": None})

    monkeypatch.setattr(asset_runner, "create_chat_client", lambda _: Child())
    stack = replace(MarketStack.from_config(config(tmp_path)), provider=chain)
    registry = ToolRegistry(stack)
    result = json.loads(registry.execute(subagents.TOOL, {"tasks": [
        {"role": "行情甲", "task": "600000"}, {"role": "行情乙", "task": "600900"},
    ]}))
    receipts = [json.loads(item["tool_receipts"][0]["result"]) for item in result["results"]]
    assert [(r["symbol"], r["provider"], r["bars"][0]["source"]) for r in receipts] == [
        ("600000", "first", "first"), ("600900", "second", "second"),
    ]


@pytest.mark.parametrize("cut_again", [False, True])
def test_child_regenerates_only_the_unexecuted_truncated_batch(tmp_path, monkeypatch, cut_again):
    from trade_compass_agent.runtime.exceptions import TruncatedToolCallError

    queries = []
    requests = []

    class Child:
        def complete(self, messages, *, tools=None):
            requests.append(tuple(m.content for m in messages if m.role == "tool"))
            if len(requests) == 1:
                return call("get_bars", {"symbol": "600000"})
            if len(requests) == 2 or (len(requests) == 3 and cut_again):
                raise TruncatedToolCallError()
            if len(requests) == 3:
                return call("get_bars", {"symbol": "600900"})
            return call("submit_subagent_result", {"report_markdown": "已读取", "incomplete_reason": None})

    def query(name, args):
        queries.append(args["symbol"])
        return args["symbol"]

    monkeypatch.setattr(asset_runner, "create_chat_client", lambda _: Child())
    output = asset_runner.run_scoped_specialist(
        subagents._profiles()["risk_advisor"], "核对两只证券", config=config(tmp_path),
        schemas=[{"function": {"name": "get_bars"}}], execute_tool=query, max_rounds=5,
    )
    assert requests[1] == requests[2] == ("600000",)
    assert queries == (["600000"] if cut_again else ["600000", "600900"])
    assert bool(output["incomplete_reason"]) is cut_again


@pytest.mark.parametrize("stuck", [False, True])
def test_child_tracks_own_progress_past_legacy_ceiling(tmp_path, monkeypatch, stuck):
    from trade_compass_agent.runtime import turn_health

    clock = [0]
    monkeypatch.setattr(turn_health, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    class Child:
        calls = 0

        def complete(self, messages, *, tools=None):
            self.calls += 1
            clock[0] += 500
            if self.calls <= 61:
                return call("get_bars", {"limit": 1 if stuck else self.calls})
            return call("submit_subagent_result", {"report_markdown": "完成核对", "incomplete_reason": None})

    child = Child()
    monkeypatch.setattr(asset_runner, "create_chat_client", lambda _: child)
    output = asset_runner.run_scoped_specialist(
        subagents._profiles()["risk_advisor"], "核对资料", config=config(tmp_path),
        schemas=[{"function": {"name": "get_bars"}}], execute_tool=lambda name, args: json.dumps(args),
        max_rounds=None,
    )
    assert bool(output["incomplete_reason"]) is stuck
    assert child.calls == (4 if stuck else 62)
