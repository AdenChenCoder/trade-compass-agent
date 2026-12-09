from __future__ import annotations

from trade_compass_agent.runtime.activity_events import (
    build_tool_start_payload,
    redact_args,
    summarize_tool_label,
    tool_kind,
    tool_result_status,
)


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


def test_batch_activity_status_reflects_item_receipts():
    assert tool_result_status('{"results":{"000001":{}}}', name="batch_get_bars") == "ok"
    assert tool_result_status(
        '{"results":{"000001":{}},"errors":{"000002":"unavailable"}}', name="batch_get_bars",
    ) == "partial"
    assert tool_result_status(
        '{"results":{},"errors":{"000001":"unavailable"}}', name="batch_search_news",
    ) == "error"
    assert tool_result_status(
        '{"results":{"000001":{"has_real_fundamentals":true},"000002":{"has_real_fundamentals":false}}}',
        name="batch_get_fundamentals",
    ) == "partial"
    assert tool_result_status('{"executed":0,"total":2}', name="batch_paper_trades") == "error"
    assert tool_result_status('{"executed":2,"total":2}', name="batch_paper_trades") == "ok"
