import json
from types import SimpleNamespace

import pytest

from trade_compass_agent.config import AppConfig
from trade_compass_agent.llm.providers import ChatCompletion, ToolCall
from trade_compass_agent.ops.agent_session import ScheduledAgentSession
from trade_compass_agent.runtime import loop
from trade_compass_agent.runtime.tools.memory import tool_search_memory
from trade_compass_agent.runtime.tools.registry import ToolRegistry


@pytest.mark.parametrize("receipt", ["missing", "partial", "confirmed", "rejected"])
def test_scheduler_memory_uses_current_execution_only(tmp_path, monkeypatch, receipt):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    calls = []
    original = ToolRegistry.execute

    def execute(self, name, arguments):
        if name != "place_paper_trade":
            return original(self, name, arguments)
        calls.append(name)
        fill = dict(status="executed", trade_id="REAL987", symbol="000001", account="short_stock",
                    side="buy", quantity=100, price=10)
        if receipt == "confirmed":
            fill["timestamp"] = "2026-11-10T14:00:00"
        if receipt == "rejected":
            return json.dumps({"status": "rejected", "error": "余额不足"})
        return json.dumps(fill)

    note = {"scope": "trade-log", "content": "本轮已买入000001共100股，成交编号 FAKE987。"}
    replies = [ChatCompletion(content="", tool_calls=[ToolCall("memo", "write_memory", json.dumps(note))]),
               ChatCompletion(content="复盘结束。")]
    if receipt != "missing":
        replies.insert(0, ChatCompletion(content="", tool_calls=[ToolCall("order", "place_paper_trade", "{}")]))

    def respond(messages, **kwargs):
        from report_contract_helpers import report_reply
        return report_reply(messages, metrics=set()) or replies.pop(0)

    monkeypatch.setattr(ToolRegistry, "execute", execute)
    monkeypatch.setattr(loop, "create_chat_client", lambda *_: SimpleNamespace(stream_complete=respond))
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    session = ScheduledAgentSession(config, job_id="eod_review")
    answer = session.run("复盘当天模拟交易", timeout=10)
    assert "复盘结束。" in answer and not replies
    assert calls == ([] if receipt == "missing" else ["place_paper_trade"])
    assert not json.loads(tool_search_memory(config.memory_dir, "FAKE987"))["results"]
    hits = json.loads(tool_search_memory(config.memory_dir, "REAL987"))["results"]
    assert bool(hits) == (receipt == "confirmed")
    assert not (config.data_dir / "paper_trades.jsonl").exists()


def test_learning_storage_error_preserves_http_and_history(client, tmp_path, monkeypatch):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    monkeypatch.setattr("trade_compass_agent.web.agent_api._get_cached_stack",
                        lambda: (config, loop.MarketStack.from_config(config)))
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    monkeypatch.setattr(loop, "create_chat_client", lambda *_: SimpleNamespace(
        stream_complete=lambda *a, **kw: ChatCompletion(content="保留本轮结论。")))
    attempts = []

    def fail(**kwargs):
        attempts.append(kwargs["response"].summary)
        raise OSError("archive unavailable")

    monkeypatch.setattr(loop, "curate_turn_insight", fail)
    response = client.post("/api/agent/turn", json={"session_id": "disk-error", "message": "请分析"})
    assert response.status_code == 200
    assert attempts == [response.json()["summary"]] == ["保留本轮结论。"]
    history = client.get("/api/agent/sessions/disk-error/messages").json()
    rows = history["messages"] if isinstance(history, dict) else history
    assert [row["content"] for row in rows if row["role"] == "assistant"] == attempts
