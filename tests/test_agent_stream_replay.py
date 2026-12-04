from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from trade_compass_agent.llm.native import NativeAgentClient
from trade_compass_agent.llm.providers import ChatCompletion, ToolCall
from trade_compass_agent.runtime.tools.registry import ToolRegistry
from trade_compass_agent.runtime.turn_control import get_turn_registry
from trade_compass_agent.runtime.types import TurnEvent
from trade_compass_agent.web import agent_api


def _mock_chat_client() -> type:
    class MockChatClient:
        name = "mock"
        model = "mock"

        def stream_complete(self, messages, *, tools=None, on_delta=None, is_cancelled=None):
            if on_delta:
                on_delta("测试回复")
            return ChatCompletion(content="测试回复", model="mock", provider="mock")

    return MockChatClient


def _parse_sse_body(body: str) -> list[tuple[str | None, str]]:
    events: list[tuple[str | None, str]] = []
    event_id: str | None = None
    event_name = "message"

    for line in body.splitlines():
        if line.startswith("id:"):
            event_id = line.split(":", 1)[1].strip()
            continue
        if line.startswith("event:"):
            event_name = line.split(":", 1)[1].strip()
            continue
        if line.startswith("data:"):
            continue
        if line == "" and event_name:
            events.append((event_id, event_name))
            event_id = None
            event_name = "message"
    return events


def test_agent_stream_replays_after_last_event_id(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "trade_compass_agent.runtime.loop.create_chat_client",
        lambda config: _mock_chat_client()(),
    )
    agent_api._stream_buffers.clear()

    created = client.post("/api/agent/sessions")
    session_id = created.json()["session_id"]

    turn = client.post(
        "/api/agent/turn",
        json={"message": "测试 SSE 重放", "session_id": session_id},
    )
    assert turn.status_code == 200

    buffered = agent_api._buffer_for_session(session_id).replay_after("missing-id")
    assert any(evt.event == "done" for evt in buffered)
    first_id = buffered[0].id
    assert first_id

    replay_response = client.get(
        f"/api/agent/stream?session_id={session_id}",
        headers={"Last-Event-ID": first_id},
    )
    assert replay_response.status_code == 200
    replay_events = _parse_sse_body(replay_response.text)
    replay_names = [name for _, name in replay_events]
    assert "done" in replay_names
    assert replay_names.index("done") >= 0


def test_turn_activity_tracks_concurrent_same_name_tools_and_survives_refresh(client, monkeypatch):
    slow_started = Event()
    release_slow = Event()
    fast_published = Event()
    snapshots = []
    live_events = []
    tool_round_text = "临时正文展示边界测试"

    class TwoTools(_mock_chat_client()):
        def stream_complete(self, messages, *, tools=None, on_delta=None, is_cancelled=None):
            if not any(message.role == "tool" for message in messages):
                if on_delta:
                    on_delta(tool_round_text)
                return ChatCompletion(content=tool_round_text, tool_calls=[
                    ToolCall("slow", "get_bars", '{"symbol":"000001","token":"private-probe-value"}'),
                    ToolCall("fast", "get_bars", '{"symbol":"000002"}'),
                ])
            assert any(message.role == "assistant" and message.content == tool_round_text for message in messages)
            return super().stream_complete(messages, tools=tools, on_delta=on_delta, is_cancelled=is_cancelled)

    def frozen_bars(self, name, arguments):
        assert name == "get_bars"
        if json.loads(arguments)["symbol"] == "000001":
            slow_started.set()
            assert release_slow.wait(10)
            return '{"error":"private-probe-value","symbol":"000001"}'
        assert slow_started.wait(10)
        return '{"symbol":"000002","bars":[]}'

    publish = agent_api._publish_stream

    def observe(sid, event):
        live_events.append(event)
        publish(sid, event)
        if event.event == "activity":
            snapshots.append(event.data)
            if any(item["status"] == "ok" for item in event.data["entries"]):
                fast_published.set()

    monkeypatch.setattr(ToolRegistry, "execute", frozen_bars)
    monkeypatch.setattr(agent_api, "_publish_stream", observe)
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda config: TwoTools())
    sid = client.post("/api/agent/sessions").json()["session_id"]
    stream_key = "agent-activity-acceptance"
    with ThreadPoolExecutor(max_workers=1) as workers:
        future = workers.submit(client.post, "/api/agent/turn", json={
            "session_id": sid, "stream_key": stream_key, "message": "查询两只股票",
        })
        try:
            assert fast_published.wait(5), "the fast tool must finish visibly while its sibling is still running"
            active = snapshots[-1]
            assert {entry["label"].split(" · ")[-1]: entry["status"] for entry in active["entries"]} == {
                "000001": "running", "000002": "ok",
            }
            assert len({entry["id"] for entry in active["entries"]}) == 2
        finally:
            release_slow.set()
        response = future.result(timeout=10)

    assert response.status_code == 200
    result = response.json()
    completed = result["activity"]
    assert completed["outcome"] == "partial" and completed["data_insufficient"] is True
    assert result["verification"]["review_status"] == "not_requested"
    assert "测试回复" in result["summary"]
    assert "K线（000001）暂不可用" in result["summary"]
    assert tool_round_text not in "".join(event.data["text"] for event in live_events if event.event == "delta")
    assert [entry["id"] for entry in completed["entries"]] == [entry["id"] for entry in active["entries"]]
    assert {entry["label"].split(" · ")[-1]: entry["status"] for entry in completed["entries"]} == {
        "000001": "error", "000002": "ok",
    }
    replay = client.get("/api/agent/stream", params={"session_id": sid, "stream_key": stream_key})
    assert replay.status_code == 200
    replayed = [json.loads(line[6:]) for line in replay.text.splitlines() if line.startswith("data: ")]
    assert [entry for entry in replayed if "revision" in entry][-1]["entries"] == completed["entries"]

    # The history reader has no live buffer after a process restart.
    agent_api._stream_buffers.pop(sid)
    page = client.get(f"/api/agent/sessions/{sid}/messages").json()
    assert page["page"]["total_messages"] == 2
    assert tool_round_text not in json.dumps(page["messages"], ensure_ascii=False)
    detail = client.get(f"/api/agent/sessions/{sid}").json()
    assert detail["messages"] == page["messages"]
    reply = page["messages"][-1]
    assert reply["activity"] == completed
    assert reply["content"] == result["summary"]
    store = agent_api._session_store()
    session = store.load(sid)
    assert any(message.context_only and message.content == tool_round_text for message in store.load_context(session))
    assert reply["turn_id"] == completed["turn_id"]
    assert "private-probe-value" not in json.dumps(reply["activity"])


def test_interrupting_a_tool_wait_keeps_the_result_unconfirmed(client, monkeypatch):
    started = Event()
    release = Event()
    exited = Event()

    class OneTool:
        def stream_complete(self, messages, **kwargs):
            return ChatCompletion(content=None, tool_calls=[
                ToolCall("bars", "get_bars", '{"symbol":"000001"}'),
            ])

    def wait_for_result(self, name, arguments):
        assert name == "get_bars"
        started.set()
        try:
            assert release.wait(10)
            return '{"error":"late result"}'
        finally:
            exited.set()

    monkeypatch.setattr(ToolRegistry, "execute", wait_for_result)
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda config: OneTool())
    sid = client.post("/api/agent/sessions").json()["session_id"]
    stream_key = "agent-activity-stop"
    with ThreadPoolExecutor(max_workers=1) as workers:
        future = workers.submit(client.post, "/api/agent/turn", json={
            "session_id": sid, "stream_key": stream_key, "message": "查询历史行情",
        })
        try:
            assert started.wait(5)
            stop = client.post("/api/agent/control", json={
                "action": "interrupt", "session_id": sid, "stream_key": stream_key,
            })
            assert stop.status_code == 200
            response = future.result(timeout=5)
        finally:
            release.set()
            if started.is_set():
                assert exited.wait(5)

    assert response.status_code == 200
    result = response.json()
    assert result["interrupted"] is True
    assert result["activity"]["outcome"] == "stopped"
    assert [entry["status"] for entry in result["activity"]["entries"]] == ["unknown"]
    page = client.get(f"/api/agent/sessions/{sid}/messages").json()
    assert page["messages"][-1]["activity"] == result["activity"]
    replay = client.get("/api/agent/stream", params={"session_id": sid, "turn_id": result["turn_id"]})
    assert "event: interrupted" in replay.text
    assert "timed out" not in replay.text and "late result" not in replay.text


def test_resume_waits_for_the_reserved_turn_instead_of_replaying_the_previous_terminal_event(client, monkeypatch):
    sid = client.post("/api/agent/sessions").json()["session_id"]
    agent_api._publish_stream(sid, TurnEvent(event="done", data={"turn_id": "older", "summary": "上一轮"}))
    registry = get_turn_registry()
    registry.register("reserved", sid)
    subscribed = Event()
    resolve = agent_api._resolve_last_event_id

    def observe(request):
        subscribed.set()
        return resolve(request)

    monkeypatch.setattr(agent_api, "_resolve_last_event_id", observe)
    try:
        detail = client.get(f"/api/agent/sessions/{sid}/messages").json()
        assert detail["active_turn_id"] == "reserved"
        with ThreadPoolExecutor(max_workers=1) as workers:
            response = workers.submit(client.get, "/api/agent/stream", params={
                "session_id": sid, "turn_id": detail["active_turn_id"],
            })
            # Publish even if the observation fails so the test reader can close.
            did_subscribe = subscribed.wait(5)
            agent_api._publish_stream(sid, TurnEvent(event="done", data={"turn_id": "reserved", "summary": "当前轮"}))
            assert did_subscribe
            replay = response.result(timeout=5)
        assert replay.status_code == 200
        payloads = [json.loads(line[6:]) for line in replay.text.splitlines() if line.startswith("data: ")]
        assert payloads == [{"turn_id": "reserved", "summary": "当前轮"}]
    finally:
        registry.unregister("reserved")


def test_trace_setup_failure_releases_the_reserved_session(client, monkeypatch):
    sid = client.post("/api/agent/sessions").json()["session_id"]

    def fail_trace(*args, **kwargs):
        raise OSError("test trace unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(agent_api, "TurnTraceWriter", fail_trace)
        assert client.post("/api/agent/turn", json={"session_id": sid, "message": "首次请求"}).status_code == 502
    assert client.get(f"/api/agent/sessions/{sid}/messages").json()["active_turn_id"] is None
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda config: _mock_chat_client()())
    assert client.post("/api/agent/turn", json={"session_id": sid, "message": "重新发送"}).status_code == 200


def test_reply_streams_separately_from_tools_and_completes_with_learning_enabled(client, monkeypatch):
    from dataclasses import replace

    config = agent_api.load_app_config()
    config = replace(config, agent=replace(config.agent, learning_enabled=True), allow_external_llm_memory=True)
    first_delta = Event()
    continue_reply = Event()
    live, model_calls = [], []
    chart_bar = {"timestamp": "2026-11-30", "open": 12, "high": 13,
                 "low": 11, "close": 12.5, "volume": 100}

    class Qwen:
        name, model = "lmstudio", "qwen3.6-35b-a3b"

        def stream_complete(self, messages, *, tools=None, on_delta=None, is_cancelled=None):
            model_calls.append(messages[-1].content)
            if not tools:
                assert "直接" in messages[-1].content
                on_delta("分段正文第一段。")
                assert continue_reply.wait(10)
                on_delta("最终结论。")
                return ChatCompletion(content="分段正文第一段。最终结论。")
            if any(message.role == "tool" for message in messages):
                assert any(schema["function"]["name"] == "prepare_chat_reply" for schema in tools)
                return ChatCompletion(content=None, tool_calls=[
                    ToolCall("reply", "prepare_chat_reply", "{}"),
                ])
            on_delta("仅供模型的临时内容")
            return ChatCompletion(content="仅供模型的临时内容", tool_calls=[
                ToolCall("pulse", "get_market_pulse", "{}"),
                ToolCall("bars1", "get_bars", '{"symbol":"000001"}'),
                ToolCall("bars2", "get_bars", '{"symbol":"000002","include_chart":true}'),
            ])

    def market_result(self, name, arguments):
        if name == "get_market_pulse":
            return '{"limit_up":{"count":37},"sectors":[{"name":"白酒Ⅲ","change_pct":2.13}]}'
        assert name == "get_bars"  # The reply control must never reach the tool executor.
        return json.dumps({"symbol": json.loads(arguments)["symbol"], "bars": [chart_bar]})

    publish = agent_api._publish_stream

    def watch(sid, event):
        live.append(event)
        publish(sid, event)
        if event.event == "delta":
            first_delta.set()

    monkeypatch.setattr(agent_api, "load_app_config", lambda: config)
    monkeypatch.setattr(agent_api, "_publish_stream", watch)
    monkeypatch.setattr(ToolRegistry, "execute", market_result)
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda _: Qwen())
    sid = client.post("/api/agent/sessions").json()["session_id"]
    with ThreadPoolExecutor(max_workers=1) as executor:
        turn = executor.submit(client.post, "/api/agent/turn",
                               json={"session_id": sid, "message": "市场如何？正文只附 000002 的日线图。"})
        try:
            assert first_delta.wait(10), turn.result().json() if turn.done() else live
            received = [event.data["text"] for event in live if event.event == "delta"]
            assert received == ["分段正文第一段。"]
            assert not any(event.event in {"section", "reply_saved", "done"} for event in live)
            continue_reply.set()
            completed = turn.result(timeout=10)
        finally:
            continue_reply.set()

    assert completed.status_code == 200
    assert len(model_calls) == 3
    assert not (config.data_dir / "learning_reviews").exists()
    assert not any(event.data.get("phase_kind") == "learning" for event in live)
    saved = next(event for event in live if event.event == "reply_saved")
    assert live[-1].event == "done"
    page = client.get(f"/api/agent/sessions/{sid}/messages").json()
    assert page["has_active_turn"] is False
    reply = page["messages"][-1]
    assert reply["content"] == saved.data["summary"] == completed.json()["summary"]
    assert "涨停 37 家" not in reply["content"]
    assert "仅供模型" not in reply["content"]
    assert [section["symbols"] for section in reply["sections"]] == [["000002"]]
    assert reply["sections"][0]["chart_data"]["bars"] == [chart_bar]
    assert any(item.get("result_summary") == "涨停 37 家，领涨 白酒Ⅲ +2.13%" for item in reply["activity"]["entries"])


@pytest.mark.parametrize("adapter", ["openai", "codex"])
@pytest.mark.parametrize("show_charts", [True, False])
def test_final_reply_renders_each_chart_receipt_and_preserves_audit(client, monkeypatch, adapter, show_charts):
    daily = {"timestamp": "2026-11-30", "open": 12, "high": 13, "low": 11, "close": 12.5, "volume": 100}
    hourly = {**daily, "timestamp": "2026-11-30T14:30:00", "close": 11.5}
    predicted = {**daily, "timestamp": "2026-12-01"}
    receipts = {
        "1d": {"symbol": "000002", "timeframe": "1d", "bars": [daily]},
        "60m": {"symbol": "000002", "timeframe": "60m", "bars": [hourly]},
        "forecast": {
            "symbol": "000002", "forecast_summary": {"change_pct": 0.5}, "model": "Kronos",
            "historical_bars": [daily], "forecast_bars": [predicted],
            "confidence_band": {"upper": [13], "lower": [11]}, "quality_status": "experimental",
            "parameters": {"horizon": 1, "lookback": 60, "sample_count": 5, "model_size": "small"},
        },
    }
    calls = [
        ToolCall(period, "get_bars", json.dumps(
            {"symbol": "000002", "timeframe": period, "include_chart": show_charts}
        ))
        for period in ("1d", "60m")
    ]
    calls.append(ToolCall("forecast", "kline_forecast", json.dumps(
        {"symbol": "000002", **({} if show_charts else {"include_chart": False})}
    )))
    reply_text = "已核对 000002 的日线、60 分钟线和模型预测。"

    def check_capability(tools):
        properties = {tool["function"]["name"]: tool["function"]["parameters"].get("properties", {})
                      for tool in tools}
        assert properties["get_bars"]["include_chart"]["default"] is False
        assert properties["kline_forecast"]["include_chart"]["default"] is True
        assert "prepare_chat_reply" not in properties

    class ApiModel:
        name, model = "openai", "test"

        def stream_complete(self, messages, *, tools, **kwargs):
            check_capability(tools)
            if messages[-1].role == "tool":
                return ChatCompletion(content=reply_text)
            return ChatCompletion(content=None, tool_calls=calls)

    class NativeModel(NativeAgentClient):
        def __init__(self):
            self.name, self.model = "codex", "test"

        def run_agent(self, messages, *, tools, execute_tool, **kwargs):
            check_capability(tools)
            for call in calls:
                execute_tool(call)
            return ChatCompletion(content=reply_text)

    def tool_result(self, name, arguments):
        key = "forecast" if name == "kline_forecast" else json.loads(arguments)["timeframe"]
        return json.dumps(receipts[key])

    events = []
    publish = agent_api._publish_stream

    def watch(sid, event):
        events.append(event)
        publish(sid, event)

    monkeypatch.setattr(agent_api, "_publish_stream", watch)
    monkeypatch.setattr(ToolRegistry, "execute", tool_result)
    monkeypatch.setattr("trade_compass_agent.runtime.loop.shared_consolidation_worker", lambda **_: None)
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client",
                        lambda _: NativeModel() if adapter == "codex" else ApiModel())
    prompt = "请附上 000002 的日线、60 分钟线与预测图。" if show_charts else "核对 000002 的走势和预测，只要文字。"
    response = client.post("/api/agent/turn", json={"message": prompt}).raise_for_status().json()
    charts = response["sections"]
    if show_charts:
        assert [s["chart_data"]["timeframe"] for s in charts] == ["1d", "60m", "1d"]
        assert [s["chart_data"]["bars"] for s in charts] == [[daily], [hourly], [daily]]
        assert [s["kind"] for s in charts] == ["chart"] * 3
        assert charts[2]["forecast_data"]["forecast_bars"] == [predicted]
    else:
        assert charts == []
    assert not any(event.event == "section" for event in events)
    saved = next(event for event in events if event.event == "reply_saved")
    history = client.get(f"/api/agent/sessions/{response['session_id']}/messages").json()["messages"]
    assert saved.data["sections"] == [
        {k: v for k, v in s.items() if k != "forecast_data" or v is not None} for s in charts
    ]
    assert (history[-1]["sections"] or []) == charts
    audit = next(event for event in client.get("/api/audit").json() if event["event_type"] == "agent_turn")
    assert audit["payload"]["symbols"] == ["000002"]


def test_terminal_event_waits_until_the_session_can_accept_next_turn(client, monkeypatch):
    stop_before_return = Event()
    release_turn = Event()
    published_done = Event()
    create_loop = agent_api._loop_for_session
    publish = agent_api._publish_stream
    first_key = "same-session-first-turn"

    def delayed_exit(sid, capture):
        def observe(event):
            capture(event)
            if event.event == "done" and not stop_before_return.is_set():
                stop_before_return.set()
                assert release_turn.wait(5)
        return create_loop(sid, observe)

    def observe_public_stream(sid, event):
        publish(sid, event)
        if event.event == "done" and event.data.get("stream_key") == first_key:
            published_done.set()

    monkeypatch.setattr(agent_api, "_loop_for_session", delayed_exit)
    monkeypatch.setattr(agent_api, "_publish_stream", observe_public_stream)
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda _: _mock_chat_client()())
    sid = client.post("/api/agent/sessions").json()["session_id"]
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(client.post, "/api/agent/turn",
                                json={"session_id": sid, "message": "第一轮", "stream_key": first_key})
        try:
            assert stop_before_return.wait(5)
            assert not published_done.is_set()
            assert client.get(f"/api/agent/sessions/{sid}/messages").json()["has_active_turn"]
        finally:
            release_turn.set()
        assert published_done.wait(5)
        second = client.post("/api/agent/turn", json={"session_id": sid, "message": "下一轮"})
        assert first.result(timeout=5).status_code == second.status_code == 200
    assert client.get(f"/api/agent/sessions/{sid}/messages").json()["page"]["total_messages"] == 4
