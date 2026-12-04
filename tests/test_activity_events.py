from __future__ import annotations

import pytest

from trade_compass_agent.runtime.activity_events import (
    build_tool_end_payload,
    build_tool_start_payload,
    redact_args,
    summarize_tool_label,
    tool_kind,
)
from trade_compass_agent.runtime.turn_activity import TurnActivity
from trade_compass_agent.runtime.types import TurnEvent


def test_summarize_tool_label_get_bars() -> None:
    label = summarize_tool_label("get_bars", {"symbol": "600519", "timeframe": "1d"})
    assert label == "get_bars(600519, 1d)"


def test_summarize_tool_label_mcp() -> None:
    label = summarize_tool_label("mcp_github_search", {})
    assert label == "mcp:github/search"


def test_redact_secret_args() -> None:
    redacted = redact_args({"api_key": "sk-secret", "symbol": "600519"})
    assert redacted["api_key"] == "***"
    assert redacted["symbol"] == "600519"


def test_build_tool_start_payload_includes_kind_and_label() -> None:
    payload = build_tool_start_payload("load_skill", '{"name": "compliance"}')
    assert payload["kind"] == "skill"
    assert payload["label"] == "load_skill(compliance)"
    assert payload["arguments"]["name"] == "compliance"


def test_tool_kind_dispatch_specialists() -> None:
    assert tool_kind("dispatch_specialists") == "specialist"


@pytest.mark.parametrize(("name", "receipt", "legacy", "activity"), [
    ("batch_get_bars", '{"results":{"000001":{}}}', "ok", "ok"),
    ("batch_get_bars", '{"results":{"000001":{}},"errors":{"000002":"unavailable"}}', "ok", "partial"),
    ("batch_search_news", '{"results":{},"errors":{"000001":"unavailable"}}', "ok", "error"),
    ("batch_get_fundamentals",
     '{"results":{"000001":{"has_real_fundamentals":true},"000002":{"has_real_fundamentals":false}}}',
     "ok", "partial"),
    ("batch_paper_trades", '{"executed":0,"total":2}', "ok", "error"),
    ("batch_paper_trades", '{"executed":2,"total":2}', "ok", "ok"),
    ("get_bars", '{"error":"market source unavailable"}', "error", "error"),
    ("get_bars", '{"error":"tool timed out","execution_unconfirmed":true}', "error", "unknown"),
])
def test_activity_status_reflects_receipts_while_preserving_tool_events(name, receipt, legacy, activity):
    recorder = TurnActivity("turn-1")
    identity = {"activity_id": "tool-1"}
    assert recorder.record(TurnEvent("tool_start", {**identity, "tool": name}))
    event_data = build_tool_end_payload(name, 0, receipt)
    assert event_data["status"] == legacy
    assert event_data["preview"] == receipt
    assert recorder.record(TurnEvent("tool_end", {**identity, **event_data}))
    assert recorder.snapshot()["entries"][0]["status"] == activity
