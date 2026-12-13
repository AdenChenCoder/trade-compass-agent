"""Consumer-level regressions for tool dispatch and search provider recovery."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import json
from types import SimpleNamespace

from trade_compass_agent.runtime.tool_dispatch_guard import dispatch_tool_call, tool_dispatch_scope
from trade_compass_agent.runtime.tools import search


def test_duplicate_after_success_only_and_concurrent_gate():
    registry = object()
    executions = []

    def execute():
        executions.append(True)
        return '{"error":"transient failure"}' if len(executions) == 1 else '{"results":[1]}'

    with tool_dispatch_scope(), ThreadPoolExecutor(max_workers=3) as pool:
        calls = [pool.submit(copy_context().run, dispatch_tool_call, registry, "web_search", {"query": "same"}, execute)
                 for _ in range(3)]
        results = [json.loads(call.result()) for call in calls]
        assert len(executions) == 2
        assert sum(x.get("code") == "duplicate_tool_call" for x in results) == 1
        assert sum(x.get("error") == "transient failure" for x in results) == 1
    with tool_dispatch_scope():
        assert "results" in json.loads(dispatch_tool_call(registry, "web_search", '{"query":"same"}', execute))


def test_search_skips_limited_source_across_calls_and_reopen(tmp_path, monkeypatch):
    from ddgs.ddgs import DDGS

    calls = []
    def engines(self, category, source):
        def request(*args, **kwargs):
            calls.append(source)
            return SimpleNamespace(status_code=429 if source == "brave" else 200, headers={"Retry-After": "90"})
        return [SimpleNamespace(http_client=SimpleNamespace(request=request))]
    def text(self, query, *, backend, **kwargs):
        self._get_engines("text", backend)[0].http_client.request()
        return [{"title": "fixture", "href": "https://example.org/source", "body": "confirmed"}]
    monkeypatch.setattr(DDGS, "_get_engines", engines)
    monkeypatch.setattr(DDGS, "text", text)
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "auto")
    # Make the expected fallback independent of the installed engine catalogue.
    import ddgs.engines
    monkeypatch.setattr(ddgs.engines, "ENGINES", {"text": {"brave": object(), "yahoo": object()}})
    first = json.loads(search.tool_web_search(query="first", data_dir=tmp_path))
    second = json.loads(search.tool_web_search(query="second", data_dir=tmp_path))
    assert calls == ["brave", "yahoo", "yahoo"]
    assert first["provider"] == second["provider"] == "yahoo"
    status, = second["source_failures"]
    assert status["code"] == "rate_limited" and status["http_status"] == 429
    assert status["retry_at"] == first["source_failures"][0]["retry_at"]
    assert status["request_skipped"] is True
    assert first["source_failures"][0]["request_skipped"] is False


def test_bot_receives_rate_limit_status_without_untrusted_provider_text():
    from trade_compass_agent.bots.context import BotRuntimeContext

    context = BotRuntimeContext(None, {})
    status = {"provider": "brave", "code": "rate_limited", "http_status": 429,
              "retry_at": "2026-12-11T06:00:00+00:00", "request_skipped": True}
    raw = json.dumps({"error": "untrusted remote message", "source_failures": [status]})
    receipt = json.loads(context.capture_external_result("web_search", raw))
    assert receipt["source_failures"] == [status]
    assert "untrusted remote message" not in receipt["error"]


def test_agent_turn_deduplicates_parallel_searches_but_refreshes_next_turn(tmp_path, monkeypatch):
    from trade_compass_agent.config import AgentConfig, AppConfig
    from trade_compass_agent.llm.providers import ChatCompletion, ToolCall
    from trade_compass_agent.runtime import loop
    from trade_compass_agent.runtime.tools import registry

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       agent=AgentConfig(learning_enabled=False, llm_session_titles=False))
    calls = []

    def search_once(**kwargs):
        calls.append(kwargs["query"])
        return json.dumps({"results": [{"title": "fixture", "url": "https://example.org"}]})

    def request(key, args):
        return ToolCall(id=key, name="web_search", arguments=args)

    args = '{"query":"same","limit":1}'
    replies = iter([
        ChatCompletion(content="", tool_calls=[request("a", args), request("b", '{"limit":1,"query":"same"}')]),
        ChatCompletion(content="第一次完成"),
        ChatCompletion(content="", tool_calls=[request("c", args)]),
        ChatCompletion(content="第二次完成"),
    ])
    monkeypatch.setattr(registry, "tool_web_search", search_once)
    monkeypatch.setattr(loop, "create_chat_client", lambda *_: SimpleNamespace(
        stream_complete=lambda *a, **kw: next(replies)))
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **kw: None)
    agent = loop.AgentLoop.from_config(config)
    for turn in (1, 2):
        response = agent.run_turn("查询同一资料", session_id="dispatch-test")
        assert calls == ["same"] * turn
        assert "网络搜索暂不可用" not in response.summary
    history = (config.data_dir / "agent_sessions" / "dispatch-test.jsonl").read_text()
    assert history.count("duplicate_tool_call") == 1


def test_duplicate_receipt_does_not_replace_real_source_status():
    from trade_compass_agent.runtime.report_quality import assess_data_quality

    duplicate = json.dumps({"code": "duplicate_tool_call", "execution": "not_applied",
                            "tool": "web_search", "error": "repeat"})
    success = '{"results":[{"title":"fixture"}]}'
    failure = '{"error":"timeout"}'
    for first in (success, failure):
        receipt = ("web_search", first)
        original = assess_data_quality([receipt])
        assert bool(original.warnings) == (first == failure)
        for pair in ([receipt, ("web_search", duplicate)], [("web_search", duplicate), receipt]):
            assert assess_data_quality(pair).warnings == original.warnings
