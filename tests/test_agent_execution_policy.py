from __future__ import annotations

import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta

import pytest

from trade_compass_agent.config import AppConfig
from trade_compass_agent.llm.providers import ChatCompletion, ToolCall, llm_request_deadline
from trade_compass_agent.ops.run_store import SqliteRunStore
from trade_compass_agent.runtime.loop import AgentLoop
from trade_compass_agent.runtime.turn_control import TurnRegistry
from trade_compass_agent.runtime.turn_health import TurnHealth


@pytest.mark.parametrize("finish_on, fail_final", [(3, False), (62, False), (62, True)])
def test_api_agent_keeps_working_past_the_legacy_round_budget(tmp_path, monkeypatch, finish_on, fail_final):
    from report_contract_helpers import report_reply

    class Client:
        name = "fixture"
        model = "fixture"
        calls = 0

        def stream_complete(self, messages, **kwargs):
            if result := report_reply(messages):
                return result
            self.calls += 1
            if self.calls == finish_on:
                if fail_final:
                    raise RuntimeError("last model call failed")
                return ChatCompletion("已完成样例数据整理。", model=self.model, provider=self.name)
            return ChatCompletion(None, model=self.model, provider=self.name, tool_calls=[
                ToolCall(str(self.calls), "get_bars", json.dumps({"limit": self.calls})),
            ])

    model = Client()
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda config: model)
    monkeypatch.setattr(AgentLoop, "_maybe_background_review", lambda *args, **kwargs: None)
    events = []
    loop = AgentLoop.from_config(config, on_event=events.append)
    calls = []

    def tools(name, args):
        calls.append(args)
        assert events[-1].event == "tool_start"
        return '{"bars": []}'

    monkeypatch.setattr(loop._tools, "_execute", tools)
    if fail_final:
        with pytest.raises(RuntimeError, match="last model call failed"):
            loop.run_turn("只整理样例数据", turn_id="cap-run")
    else:
        response = loop.run_turn("只整理样例数据", turn_id="cap-run")
        assert "样例数据整理" in response.summary
        assert events[-1].event == "done"
    assert model.calls == finish_on and len(calls) == finish_on - 1
    path = config.data_dir / "diagnostics" / "agent-execution.jsonl"
    assert not path.exists() or all(
        json.loads(line)["reason"] != "round_limit" for line in path.read_text().splitlines()
    )


def test_watchdog_keeps_progressing_phase_and_records_idle_once(tmp_path):
    health = TurnHealth(tmp_path, turn_id="run", session_id="session", provider="fixture", model="test", idle=.5)
    heartbeat_ready = threading.Event()
    with health.observe():
        health.enter("model")
        for _ in range(12):
            assert not health.stalled.wait(.05)
            health.activity()
        heartbeat_ready.set()
        assert health.stalled.wait(2)
        assert health.cancelled()
    assert heartbeat_ready.is_set()
    row, = [json.loads(line) for line in health.path.read_text().splitlines()]
    assert row["reason"] == "stalled" and row["phase"] == "model"
    assert row["idle_seconds"] >= .5


@pytest.mark.parametrize("draft_round", [1, 2])
def test_candidate_supplement_can_finish_past_legacy_api_reserve(tmp_path, monkeypatch, draft_round):
    from trade_compass_agent.runtime.tools.short_stock_review import TOOL, ShortStockReview

    class Model:
        name = model = "fixture"
        calls = 0

        def stream_complete(self, messages, **kwargs):
            self.calls += 1
            content = None
            if self.calls < draft_round:
                calls = [ToolCall("read", "get_bars", '{"symbol":"000001"}')]
            elif self.calls == draft_round:
                content, calls = "已完成初稿。", []
            else:
                calls = [ToolCall("candidate", TOOL, json.dumps({"symbol": "000001", "outcome": "conditions_not_met",
                                                                  "reason": "放量不足"}))]
            return ChatCompletion(content, model=self.model, provider=self.name, tool_calls=calls)

    model = Model()
    review = ShortStockReview("available", {"000001": {"symbol": "000001", "evidence_status": "ready"}})
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    config = replace(config, agent=replace(config.agent, max_tool_rounds=3, learning_enabled=False,
                                          llm_session_titles=False))
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda config: model)
    monkeypatch.setattr(AgentLoop, "_maybe_background_review", lambda *a, **k: None)
    loop = AgentLoop.from_config(config)
    loop._tools.short_stock_review = review

    def execute(name, arguments):
        if name == TOOL:
            return json.dumps(review.record(json.loads(arguments)))
        return '{"bars":[{"close":10.0}]}'

    monkeypatch.setattr(loop._tools, "_execute", execute)
    response = loop.run_turn("整理样例", turn_id="supplement")
    assert model.calls == draft_round + 1
    assert not response.degraded
    assert not review.pending_symbols()
    assert "放量不足" in response.summary


def test_health_distinguishes_slow_operation_from_repeated_unproductive_calls(tmp_path, monkeypatch):
    now = 0.0
    monkeypatch.setattr("trade_compass_agent.runtime.turn_health.time.monotonic", lambda: now)
    health = TurnHealth(tmp_path, turn_id="run", session_id="session", provider="fixture", model="test", idle=20)
    health.enter("tools")
    now = 50.0
    health.tool_result("get_bars", {"symbol": "000001"}, '{"bars": [1]}')
    assert not health.tool_loop_stalled()
    for step, symbol in enumerate(("000001", "000002", "000003"), start=1):
        now += 11
        health.tool_result("get_bars", {"symbol": symbol}, '{"error":"source unavailable"}')
        assert health.tool_loop_stalled() is (step == 3)
    health.tool_result("get_bars", {"symbol": "000001"}, '{"bars": [1, 2]}')
    assert not health.tool_loop_stalled()


def test_stop_while_waiting_for_headers_closes_late_response(tmp_path):
    from trade_compass_agent.llm.providers import _await_model_response

    requested, cancel, release, closed = (threading.Event() for _ in range(4))

    class Response:
        def close(self):
            closed.set()

    def request():
        requested.set()
        assert release.wait(3)
        return Response()

    def stop():
        assert requested.wait(3)
        cancel.set()

    stopper = threading.Thread(target=stop)
    stopper.start()
    try:
        with llm_request_deadline(None, is_cancelled=cancel.is_set), pytest.raises(TimeoutError):
            _await_model_response(request, 15)
        assert not release.is_set()
    finally:
        release.set()
        stopper.join(2)
    assert closed.wait(2)


def test_cancelled_order_leaves_ledger_lock_wait_without_writing(tmp_path):
    from types import SimpleNamespace

    from trade_compass_agent.llm.providers import LLMExecutionCancelled
    from trade_compass_agent.portfolio.accounts import AccountStore
    from trade_compass_agent.portfolio.trading_policy import portfolio_transaction
    from trade_compass_agent.runtime.tools.portfolio import tool_place_paper_trade

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    AccountStore(config.data_dir / "accounts.json").update("short_stock", capital=50_000)
    ledger = config.data_dir / "paper_trades.jsonl"
    waiting, cancelled = threading.Event(), threading.Event()

    def is_cancelled():
        waiting.set()
        return cancelled.is_set()

    def submit():
        with llm_request_deadline(None, is_cancelled=is_cancelled):
            return tool_place_paper_trade(
                SimpleNamespace(config=config, provider=None), symbol="000001", side="buy",
                price=10.0, price_source="user_confirmed", quantity=100, account="short_stock",
                trade_id="blocked-cancelled-order",
            )

    with ThreadPoolExecutor(max_workers=1) as workers:
        with portfolio_transaction(ledger):
            result = workers.submit(submit)
            assert waiting.wait(2)
            assert not result.done()
            cancelled.set()
            with pytest.raises(LLMExecutionCancelled):
                result.result(timeout=2)
    assert not ledger.exists()


def test_retired_turn_cannot_regain_execution_permission():
    registry = TurnRegistry()
    cancelled = registry.register("old", "session")
    registry.unregister("old")
    current = registry.register("new", "session")
    assert cancelled()
    assert not current()


def test_scheduler_reaps_a_lock_only_after_its_process_exits(tmp_path):
    store = SqliteRunStore(tmp_path / "scheduler.db")
    owner = """
import sys
from pathlib import Path
from trade_compass_agent.ops.run_store import SqliteRunStore
store = SqliteRunStore(Path(sys.argv[1]))
run = store.create_run('scheduled-research')
with store.own_run(run) as owned:
    assert owned
    print(run.id, flush=True)
    sys.stdin.read()
"""
    with subprocess.Popen([sys.executable, "-c", owner, str(store.db_path)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
        assert process.stdout is not None
        run_id = process.stdout.readline().strip()
        assert run_id
        try:
            run = store.get_run(run_id)
            assert store.reap_interrupted_runs(now=run.started_at + timedelta(days=1)) == []
            with store.own_run(store.create_run(run.job_id)) as claimed:
                assert not claimed
        finally:
            process.kill()
            process.wait(timeout=3)
    assert store.reap_interrupted_runs() == [run_id]
    assert store.get_run(run_id).status == "failed"


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("recorded_unconfirmed", [False, True])
@pytest.mark.parametrize("busy_after_restart", [False, True])
def test_reopened_session_checks_persisted_order_id_without_replaying(
    tmp_path, monkeypatch, committed, recorded_unconfirmed, busy_after_restart,
):
    from datetime import datetime

    from report_contract_helpers import report_reply
    from trade_compass_agent.domain import AccountKind, PaperTrade
    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.portfolio.accounts import AccountStore
    from trade_compass_agent.portfolio.trading_policy import portfolio_transaction
    from trade_compass_agent.runtime.session import SessionMessageRecord

    class Interrupted(BaseException):
        pass

    class First:
        name = "fixture"
        model = "fixture"

        def stream_complete(self, messages, **kwargs):
            return ChatCompletion(None, model=self.model, provider=self.name, tool_calls=[
                ToolCall("paper", "place_paper_trade", '{"symbol":"000001","side":"buy","quantity":100}'),
            ])

    class Continued(First):
        def stream_complete(self, messages, **kwargs):
            if report := report_reply(messages):
                return report
            previous, = [item for item in messages if item.role == "tool" and item.tool_call_id == "paper"]
            result = json.loads(previous.content)
            assert bool(result.get("historical")) is (committed or not recorded_unconfirmed)
            if result.get("historical"):
                assert result["trade_id"] == submitted[0]
            assert (result.get("status") == "executed") is committed
            assert bool(result.get("execution_unconfirmed")) is not committed
            if committed:
                assert result["position_after"]["quantity"] == 100
            return ChatCompletion("已核对上次记录。", model=self.model, provider=self.name)

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    monkeypatch.setattr(AgentLoop, "_maybe_background_review", lambda *a, **k: None)
    selected = [First()]
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda config: selected[0])
    first = AgentLoop.from_config(config)
    AccountStore(config.data_dir / "accounts.json").update("short_stock", capital=50_000)
    portfolio = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl", costs=config.trading_costs)
    submitted = []

    def execute(name, arguments):
        order_id = json.loads(arguments)["trade_id"]
        submitted.append(order_id)
        if committed:
            portfolio.record(PaperTrade(symbol="000001", side="buy", quantity=100, price=10,
                timestamp=datetime(2026, 9, 9, 10, 5), account=AccountKind.SHORT_STOCK,
                reason="隔离验收订单", trade_id=order_id))
        raise Interrupted

    monkeypatch.setattr(first._tools, "_execute", execute)
    with pytest.raises(Interrupted):
        first.run_turn("提交这笔样例订单", session_id="recovery")
    if recorded_unconfirmed:
        session = first.session_store.load("recovery")
        first.session_store.append(session, SessionMessageRecord(
            role="tool", name="place_paper_trade", tool_call_id="paper",
            content='{"error":"工具执行超时，写入结果未确认。","execution_unconfirmed":true}',
        ))

    class WhileBusy(First):
        def stream_complete(self, messages, **kwargs):
            previous, = [item for item in messages if item.role == "tool" and item.tool_call_id == "paper"]
            assert json.loads(previous.content)["execution_unconfirmed"] is True
            return ChatCompletion("账本暂不可核对。", model=self.model, provider=self.name)

    if busy_after_restart:
        holding, release = threading.Event(), threading.Event()

        def hold_ledger():
            with portfolio_transaction(portfolio.path):
                holding.set()
                assert release.wait(5)

        selected[0] = WhileBusy()
        with ThreadPoolExecutor(max_workers=1) as pool:
            locked = pool.submit(hold_ledger)
            try:
                assert holding.wait(5)
                assert "暂不可核对" in AgentLoop.from_config(config).run_turn("先读取原记录", session_id="recovery").summary
            finally:
                release.set()
            locked.result(timeout=2)
        if committed:
            portfolio.record(PaperTrade(symbol="000001", side="buy", quantity=200, price=11,
                timestamp=datetime(2026, 9, 10, 10, 5), account=AccountKind.SHORT_STOCK,
                reason="后续独立成交", trade_id="subsequent-order"))
    selected[0] = Continued()
    reopened = AgentLoop.from_config(config)
    monkeypatch.setattr(reopened._tools, "_execute", lambda *args: pytest.fail("An existing order cannot be replayed"))
    assert "已核对" in reopened.run_turn("请核对上次订单", session_id="recovery").summary
    assert len(portfolio.trades) == int(committed) + int(busy_after_restart and committed)
    session = reopened.session_store.load("recovery")
    receipts = [item for item in session.messages if item.role == "tool" and item.tool_call_id == "paper"]
    assert len(receipts) == (2 if (recorded_unconfirmed or busy_after_restart) and committed else 1)


@pytest.mark.parametrize("revoke", [False, True])
def test_order_permit_is_checked_again_after_staging_metadata(tmp_path, monkeypatch, revoke):
    from types import SimpleNamespace

    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.portfolio.accounts import AccountStore
    from trade_compass_agent.runtime.tools.portfolio import revoke_and_reconcile_paper_trade, tool_place_paper_trade

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    AccountStore(config.data_dir / "accounts.json").update("short_stock", capital=50_000)
    staged, proceed = threading.Event(), threading.Event()
    trade_id = f"staging-order-{revoke}"

    def block_metadata(_portfolio, _trades):
        staged.set()
        assert proceed.wait(5)

    monkeypatch.setattr(JsonPaperPortfolio, "remember_signal_metadata", block_metadata)
    stack = SimpleNamespace(config=config, provider=None)
    with ThreadPoolExecutor(max_workers=1) as pool:
        order = pool.submit(tool_place_paper_trade, stack, symbol="000001", side="buy", quantity=100,
                            price=10, price_source="user_confirmed", trade_id=trade_id)
        try:
            assert staged.wait(5)
            if revoke:
                assert revoke_and_reconcile_paper_trade(config.data_dir, config.trading_costs, trade_id, blocking=False) is None
        finally:
            proceed.set()
        result = json.loads(order.result(timeout=5))
    ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    assert len(ledger.trades) == (0 if revoke else 1)
    assert (result.get("code") == "execution_timed_out_before_commit") is revoke


def test_recovered_receipt_matches_the_original_order_when_a_new_turn_reuses_its_call_id():
    from trade_compass_agent.llm.providers import ChatMessage
    from trade_compass_agent.runtime.context import _sanitize_tool_calls

    def call(name, arguments):
        return ChatMessage(role="assistant", tool_calls=[{
            "id": "reused", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)},
        }])

    original = call("place_paper_trade", {"trade_id": "original-order"})
    current = call("get_bars", {})
    report = ChatMessage(role="tool", content='{"bars":[]}', tool_call_id="reused", name="get_bars")
    recovery = ChatMessage(role="tool", tool_call_id="reused", name="place_paper_trade",
                           content='{"historical":true,"trade_id":"original-order","status":"executed"}')
    intervening = ChatMessage(role="user", content="查询行情")
    messages = _sanitize_tool_calls([original, intervening, current, report, recovery])
    assert messages == [original, recovery, intervening, current, report]


@pytest.mark.parametrize("cut_again", [False, True])
def test_truncated_response_never_executes_even_parseable_tool_arguments(tmp_path, monkeypatch, cut_again):
    from report_contract_helpers import report_reply

    class Client:
        name = model = "fixture"
        calls = 0

        def stream_complete(self, messages, **kwargs):
            if response := report_reply(messages):
                return response
            self.calls += 1
            if self.calls <= 2:
                from trade_compass_agent.llm.providers import OpenAIChatClient
                from types import SimpleNamespace as NS

                client = OpenAIChatClient(
                    model="fixture", api_key="fixture", base_url="http://127.0.0.1:1/v1"
                )
                first = self.calls == 1
                item = NS(
                    index=0,
                    id="cut" if first else "complete",
                    function=NS(
                        name="get_bars",
                        arguments=json.dumps(dict(symbol="000001" if first else "000002")),
                    ),
                )

                def chunk(items, reason):
                    return NS(
                        choices=[NS(delta=NS(content=None, tool_calls=items), finish_reason=reason)]
                    )

                client._client.chat.completions.create = lambda **kw: iter(
                    [chunk([item], None), chunk(None, "length" if first or cut_again else "tool_calls")]
                )
                return client.stream_complete(messages)
            return ChatCompletion("样例已整理。")

    config = AppConfig(
        data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample"
    )
    model = Client()
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda _: model)
    monkeypatch.setattr(AgentLoop, "_maybe_background_review", lambda *a, **kw: None)
    loop = AgentLoop.from_config(config)
    arguments = []

    def execute(name, raw):
        arguments.append(json.loads(raw))
        return '{"bars": []}'

    monkeypatch.setattr(loop._tools, "_execute", execute)
    if cut_again:
        from trade_compass_agent.runtime.exceptions import TruncatedToolCallError

        with pytest.raises(TruncatedToolCallError):
            loop.run_turn("整理样例", turn_id="truncated-tool")
        assert model.calls == 2 and not arguments
        return
    assert "样例已整理" in loop.run_turn("整理样例", turn_id="truncated-tool").summary
    assert arguments == [{"symbol": "000002"}]


@pytest.mark.parametrize("has_calls", [False, True])
def test_nonstream_length_never_returns_callable_arguments(monkeypatch, has_calls):
    from types import SimpleNamespace

    from trade_compass_agent.llm.providers import OpenAIChatClient
    from trade_compass_agent.runtime.exceptions import LLMOutputLimitError, TruncatedToolCallError

    client = OpenAIChatClient(model="fixture", api_key="fixture")
    message = SimpleNamespace(tool_calls=[SimpleNamespace()] if has_calls else [])
    response = SimpleNamespace(choices=[SimpleNamespace(finish_reason="length", message=message)])
    monkeypatch.setattr(client._client.chat.completions, "create", lambda **kw: response)
    expected = TruncatedToolCallError if has_calls else LLMOutputLimitError
    with pytest.raises(expected) as caught:
        client.complete([])
    assert type(caught.value) is expected


def test_resumed_turn_uses_persisted_text_and_returns_to_original_history(tmp_path, monkeypatch):
    from hashlib import sha256
    from datetime import datetime
    from uuid import uuid4

    from report_contract_helpers import report_reply

    from trade_compass_agent.runtime.output_recovery import OutputCheckpoint
    from trade_compass_agent.runtime.session import SessionMessageRecord
    from trade_compass_agent.web.agent_api import session_messages_payload

    class Client:
        name, model = "lmstudio", "qwen3.6-35b-a3b"

        def stream_complete(self, messages, *, tools=None, **kwargs):
            if response := report_reply(messages):
                return response
            assert tools is None
            assert "这是已保存的前半段。" in messages[-1].content
            assert all("prepare_chat_reply" not in (message.content or "") for message in messages)
            assert any("isolated receipt" in message.content for message in messages)
            return ChatCompletion("这是续写的后半段。")

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda _: Client())
    monkeypatch.setattr(AgentLoop, "_maybe_background_review", lambda *a, **kw: None)
    loop = AgentLoop.from_config(config)
    session = loop.session_store.create()
    turn_id = str(uuid4())
    task = "继续整理我的原始材料"
    loop.session_store.append(session, SessionMessageRecord(
        role="user", content=task, timestamp=datetime.now(), turn_id=turn_id))
    loop.session_store.append(session, SessionMessageRecord(
        role="assistant", content="", timestamp=datetime.now(),
        tool_calls=[{"id": "read", "type": "function", "function": {"name": "get_bars", "arguments": "{}"}}]))
    loop.session_store.append(session, SessionMessageRecord(
        role="tool", name="get_bars", tool_call_id="read", content="isolated receipt", timestamp=datetime.now()))
    checkpoint = OutputCheckpoint.scoped(config.data_dir, f"{session.session_id}:{turn_id}",
                                         sha256(task.encode()).hexdigest())
    checkpoint.save("这是已保存的前半段。")

    restarted = AgentLoop.from_config(config)
    restarted.activity_snapshot = lambda *args: None
    page = session_messages_payload(restarted.session_store, session.session_id, 50, None, include_activity=True)
    assert page.pending_output_turn_id == turn_id
    response = restarted.run_turn(task, session_id=session.session_id, turn_id=turn_id, resume_output=True)
    assert response.summary.split("\n", 1)[0] == "这是已保存的前半段。这是续写的后半段。"
    page = session_messages_payload(restarted.session_store, session.session_id, 50, None, include_activity=True)
    assert page.pending_output_turn_id is None
    assert [(record.role, record.turn_id) for record in page.messages if record.turn_id] == [
        ("user", turn_id), ("assistant", turn_id),
    ]



def test_text_checkpoint_leaves_interrupted_line_for_the_model_to_finish():
    from trade_compass_agent.runtime.output_recovery import TextContinuation

    progress = TextContinuation()
    assert progress.add_cutoff("第一段写完。\n第二段写到一半") == "第一段写完。\n"
    assert progress.request()[-1].content.endswith(progress.text)
    assert progress.add("\n第二段补齐。") == "第二段补齐。"
    assert progress.text == "第一段写完。\n第二段补齐。"


def test_repeated_unproductive_tools_stop_the_actual_loop(tmp_path, monkeypatch):
    from trade_compass_agent.runtime import turn_health
    from trade_compass_agent.runtime.exceptions import AgentTurnError

    clock = [0.]
    calls = []

    class Client:
        name = model = "fixture"

        def stream_complete(self, messages, **kwargs):
            calls.append(1)
            assert len(calls) <= 4
            clock[0] += 500
            return ChatCompletion(None, tool_calls=[ToolCall(str(len(calls)), "get_bars", '{"limit": 2}')])

    monkeypatch.setattr(turn_health, "time", type("Clock", (), {"monotonic": lambda: clock[0]}))
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda _: Client())
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    loop = AgentLoop.from_config(replace(config, agent=replace(config.agent, llm_session_titles=False)))
    monkeypatch.setattr(loop._tools, "_execute", lambda *_: '{"error":"source unavailable"}')
    with pytest.raises(AgentTurnError, match="未取得新结果"):
        loop.run_turn("核对资料", turn_id="stall")
    assert len(calls) == 3
    log = config.data_dir / "diagnostics" / "agent-execution.jsonl"
    assert any(json.loads(line).get("operation") == "repeated_tools" for line in log.read_text().splitlines())
