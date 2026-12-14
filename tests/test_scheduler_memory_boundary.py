import json
from types import SimpleNamespace

import pytest

from trade_compass_agent.config import AppConfig
from trade_compass_agent.llm.providers import ChatCompletion, ToolCall
from trade_compass_agent.ops.agent_session import ScheduledAgentSession
from trade_compass_agent.runtime import loop
from trade_compass_agent.runtime.tools.memory import tool_search_memory
from trade_compass_agent.runtime.tools.registry import ToolRegistry


@pytest.mark.parametrize("receipt", ["missing", "partial", "confirmed", "batch", "invalid", "rejected"])
@pytest.mark.parametrize("text", [
    "本轮已买入000001共100股，成交编号 FAKE987。",
    "本轮买入000001共100股，成交价10元，成交编号 FAKE987。",
    "FAKE987 | 000001 | 100 | 10",
])
def test_scheduler_memory_uses_current_execution_only(tmp_path, monkeypatch, receipt, text):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    calls = []
    original = ToolRegistry.execute

    def execute(self, name, arguments):
        if name not in {"place_paper_trade", "batch_paper_trades"}:
            return original(self, name, arguments)
        calls.append(name)
        fill = dict(status="executed", trade_id="REAL987", symbol="000001", account="short_stock",
                    side="buy", quantity=100, price=10)
        if receipt in {"confirmed", "batch", "invalid"}:
            fill["timestamp"] = "2026-11-10T14:00:00"
        if receipt == "batch":
            return json.dumps({"results": [fill, {"status": "rejected"}]})
        if receipt == "invalid":
            fill["quantity"] = 0
        if receipt == "rejected":
            return json.dumps({"status": "rejected", "error": "余额不足"})
        return json.dumps(fill)

    note = {"scope": "trade-log", "content": text}
    replies = [ChatCompletion(content="", tool_calls=[ToolCall("memo", "write_memory", json.dumps(note))]),
               ChatCompletion(content="复盘结束。")]
    tool = "batch_paper_trades" if receipt == "batch" else "place_paper_trade"
    if receipt != "missing":
        replies.insert(0, ChatCompletion(content="", tool_calls=[ToolCall("order", tool, "{}")]))

    def respond(messages, **kwargs):
        return replies.pop(0)

    monkeypatch.setattr(ToolRegistry, "execute", execute)
    monkeypatch.setattr(loop, "create_chat_client", lambda *_: SimpleNamespace(stream_complete=respond))
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    session = ScheduledAgentSession(config, job_id="eod_review")
    answer = session.run("复盘当天模拟交易", timeout=10)
    assert "复盘结束。" in answer and not replies
    assert calls == ([] if receipt == "missing" else [tool])
    assert not json.loads(tool_search_memory(config.memory_dir, "FAKE987"))["results"]
    hits = json.loads(tool_search_memory(config.memory_dir, "REAL987"))["results"]
    assert bool(hits) == (receipt in {"confirmed", "batch"})
    assert not (config.data_dir / "paper_trades.jsonl").exists()
