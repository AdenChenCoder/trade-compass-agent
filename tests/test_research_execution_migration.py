"""Exercise the workflow entry point with frozen tool calls and a scoped lease."""
import json
from types import SimpleNamespace

from trade_compass_agent.config import AppConfig, LLMConfig
from trade_compass_agent.llm.providers import ChatCompletion, ToolCall
from trade_compass_agent.ops.research_checks import ResearchChecks
from trade_compass_agent.ops.research_executor import run_research_agent
from trade_compass_agent.ops.research_evidence import READ_TOOLS


def test_research_repairs_only_the_document_and_preserves_tool_scope(tmp_path, monkeypatch):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory",
                       data_provider="sample", llm=LLMConfig(provider="disabled"))
    spec = {"schedule": {"timezone": "Asia/Shanghai"}, "symbols": ["SZ000001"],
            "hypotheses": [{"id": "trend", "evidence_requirements": ["涨幅"]}]}
    check = {"task_id": "demo", "session_id": "research-test", "run_id": "run-test",
             "started_at": "2026-12-01T08:00:00+08:00", "spec_json": json.dumps(spec)}
    monkeypatch.setattr(ResearchChecks, "execution_input", lambda self, reference: check)
    calls = []

    def answer(messages, *, tools=None, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            assert {tool["function"]["name"] for tool in tools} <= READ_TOOLS
            return ChatCompletion(None, tool_calls=[
                ToolCall("other", "get_bars", '{"symbol":"600519"}'),
                ToolCall("write", "write_memory", '{"content":"forbidden","scope":"trade-log"}'),
            ])
        if len(calls) == 2:
            return ChatCompletion("not a report")
        assert tools is None
        return ChatCompletion(json.dumps({"assessments": [
            {"symbol": "SZ000001", "hypothesis_id": "trend", "status": "supports", "explanation": "尚缺原始行情"}
        ]}))

    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client",
                        lambda *_: SimpleNamespace(stream_complete=answer))
    result = run_research_agent(config, {}, timeout=20)
    assert len(calls) == 3
    assert result["research_result"]["assessments"][0]["status"] == "unresolved"
    assert [row["tool_call_id"] for row in result["receipts"]] == ["other", "write"]
    assert all(row["payload"].get("error") for row in result["receipts"])
