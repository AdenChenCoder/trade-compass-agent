"""Contract for the isolated model probe, without a model or optional MCP SDK."""
import json
from pathlib import Path
import runpy
from unittest.mock import Mock

import pytest

from trade_compass_agent.llm.providers import ChatCompletion, ToolCall


probe = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/mcp_model_acceptance.py"))


@pytest.mark.parametrize("value,status,reply,extra,accepted", [
    ("first", "ok", "\n\nok", False, True),
    ("bad", "error", "ERROR", False, True),
    ("first", "ok", "first", False, False),
    ("first", "ok", "ok.", False, False),
    ("first", "ok", None, False, False),
    ("bad", "error", "ok", False, False),
    ("first", "ok", "ok", True, False),
])
def test_model_exchange_preserves_tool_context_and_checks_the_public_reply(value, status, reply, extra, accepted):
    registry = Mock()
    name = "mcp_fixture_echo"
    registry.tool_schemas = [{"function": {"name": name, "parameters": {"required": ["value"]}}}]
    raw = json.dumps({"status": status, "text": value, "structured_content": {"result": value}})
    registry.execute.return_value = raw
    call = ToolCall("tool-id", name, json.dumps({"value": value}))
    client = Mock()
    client.complete.side_effect = [
        ChatCompletion(content="", tool_calls=[call], reasoning_content="transient-marker"),
        ChatCompletion(content=reply, tool_calls=[call] if extra else []),
    ]
    record = {}
    if accepted:
        probe["exchange"](client, registry, value, record)
    else:
        with pytest.raises(ValueError, match="incorrect final reply"):
            probe["exchange"](client, registry, value, record)
    registry.execute.assert_called_once_with(name, {"value": value})
    assistant, tool = client.complete.call_args.args[0][-2:]
    assert assistant.reasoning_content == "transient-marker"
    assert assistant.tool_calls[0]["id"] == tool.tool_call_id == call.id
    assert tool.name == name and tool.content == raw
    assert record["status"] == status and record["reply"] == (reply or "")
    assert "transient-marker" not in json.dumps(record)


def test_connection_failure_cannot_satisfy_the_expected_tool_error():
    name = "mcp_fixture_echo"
    registry = Mock()
    registry.tool_schemas = [{"function": {"name": name, "parameters": {"required": ["value"]}}}]
    registry.execute.return_value = json.dumps({"status": "error", "error": "connection failed"})
    client = Mock()
    client.complete.return_value = ChatCompletion(
        content="", tool_calls=[ToolCall("tool-id", name, '{"value":"bad"}')])
    record = {}
    with pytest.raises(ValueError, match="incorrect tool outcome"):
        probe["exchange"](client, registry, "bad", record)
    client.complete.assert_called_once()
    assert record["stage"] == "dispatch"
