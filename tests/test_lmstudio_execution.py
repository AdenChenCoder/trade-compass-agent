from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
import json
import time
import threading
import sqlite3
from types import SimpleNamespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from trade_compass_agent.config import AppConfig, LLMConfig
from trade_compass_agent.llm.providers import (
    ChatMessage, LLMRequest, OpenAIChatClient, create_llm_provider, llm_maintenance_mode, llm_request_deadline,
    _remaining_request_time, LLMExecutionCancelled,
)
from trade_compass_agent.ops.job_definition import JobDefinition, JobRegistry, StepOutput
from trade_compass_agent.ops.job_executor import JobExecutor
from trade_compass_agent.ops.run_store import SqliteRunStore
from trade_compass_agent.runtime.exceptions import AgentTurnError
from trade_compass_agent.runtime.tools import builtin_operations
from trade_compass_agent.runtime.workflows import engine


@pytest.fixture(autouse=True)
def mocked_loaded_window(monkeypatch):
    # Model transports below are mocked; never discover a real desktop model.
    monkeypatch.setattr("trade_compass_agent.llm.providers._lmstudio_loaded_context_window",
                        lambda *_args, **_kwargs: 131072)


def _sse(*choices):
    return "".join("data: " + json.dumps({"id": "test", "model": "qwen3.5-35b-a3b", "choices": [choice]})
                   + "\n\n" for choice in choices) + "data: [DONE]\n\n"


@pytest.mark.parametrize(("plan", "expected"), [
    ({"call": {"name": "get_bars", "arguments_json": '{"symbol":"002415","timeframe":"1d"}'}}, "get_bars"),
    ({"call": None}, None),
    ({"call": {"name": "place_paper_trade", "arguments_json": '{"symbol":"002415"}'}}, None),
    ({"call": {"name": "get_bars", "arguments_json": '{"timeframe":"1d"}'}}, None),
    ({"call": {"name": "get_bars", "arguments_json": '{"symbol":"002415","unrecognized":5}'}}, None),
])
def test_scheduled_report_planner_only_proposes_approved_reads(plan, expected):
    from trade_compass_agent.llm.providers import ChatCompletion, _maintenance_mode, _response_output_limit
    from trade_compass_agent.runtime.loop import _plan_report_read
    from trade_compass_agent.runtime.tools.registry import BASE_TOOL_SCHEMAS

    def complete(messages, *, tools, is_cancelled):
        assert tools is None and _maintenance_mode.get() and _response_output_limit.get() == 768
        names = {row["name"] for row in json.loads(messages[1].content)["available_reads"]}
        assert names == {"get_bars"}
        return ChatCompletion(content=json.dumps(plan))

    schemas = [item for item in BASE_TOOL_SCHEMAS
               if item["function"]["name"] in {"get_bars", "place_paper_trade"}]
    result = _plan_report_read(SimpleNamespace(stream_complete=complete), "查002415收盘价", schemas, None)
    assert (result.tool_calls[0].name if result else None) == expected
    assert _plan_report_read(
        SimpleNamespace(), "查002415收盘价", schemas, None, existing_reads={"get_bars"},
    ) is None
    assert not _maintenance_mode.get()


@pytest.mark.parametrize("journal", [False, True])
def test_scheduled_report_first_read_keeps_authoritative_tool_receipt(tmp_path, monkeypatch, journal):
    from trade_compass_agent.config import AgentConfig
    from trade_compass_agent.llm.providers import ChatCompletion, ToolCall, _maintenance_mode
    from trade_compass_agent.ops.agent_session import ScheduledAgentSession
    from trade_compass_agent.runtime import loop
    from trade_compass_agent.runtime.session import SessionStore
    from trade_compass_agent.runtime.tools.registry import ToolRegistry

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="lmstudio", model="qwen3.8-27b"),
                       agent=AgentConfig(max_tool_rounds=2, llm_session_titles=False))
    calls = []
    receipt = json.dumps({"symbol": "002415", "bars": [{"timestamp": "2026-11-26", "close": 10}]})
    fundamentals = json.dumps({"symbol": "002415", "has_real_fundamentals": True})
    tool = "analyze_portfolio" if journal else "get_bars"

    def complete(messages, **kwargs):
        calls.append(_maintenance_mode.get())
        if journal and _maintenance_mode.get():
            assert not kwargs.get("tools")
            packet = json.loads(messages[-1].content)
            if "numeric_sections" in packet:
                content = '{"price_multiples":[],"position_pnl":[],"trade_intervals":[],"trade_facts":[]}'
            elif "reflection_source" in packet:
                content = '{"review":[],"lessons":[],"sources":[]}'
            else:
                content = json.dumps({key: [[] for _ in rows] for key, rows in packet["sentences"].items()})
            return ChatCompletion(content=content)
        if not journal and len(calls) == 1:
            assert not kwargs.get("tools")
            return ChatCompletion(content='{"call":{"name":"get_bars","arguments_json":"{\\"symbol\\":\\"002415\\"}"}}')
        if not journal and len(calls) == 2:
            assert messages[-1].name == "get_bars" and messages[-1].content == receipt
            return ChatCompletion(content=None, tool_calls=[ToolCall("fundamentals", "get_fundamentals", '{"symbol":"002415"}')])
        if not journal:
            assert messages[-1].name == "get_fundamentals" and messages[-1].content == fundamentals
            return ChatCompletion(content="行情已查询。")
        assert messages[-1].role == "tool" and messages[-1].content == receipt
        return ChatCompletion(content="## 持仓与复盘\n行情已查询。\n\n## 教训与待核实\n区分历史和当前数据。",
                              reasoning_content="private final reasoning")

    def execute(_, name, args):
        if not journal and name == "get_fundamentals":
            assert json.loads(args) == {"symbol": "002415"}
            return fundamentals
        assert name == tool and json.loads(args) == ({} if journal else {"symbol": "002415"})
        return receipt

    monkeypatch.setattr(loop, "create_chat_client", lambda _: SimpleNamespace(
        name="lmstudio", model="qwen3.8-27b", stream_complete=complete,
    ))
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    monkeypatch.setattr(loop.AgentLoop, "_maybe_background_review", lambda *a, **kw: None)
    monkeypatch.setattr(ToolRegistry, "execute", execute)
    step = ScheduledAgentSession(config, job_id="postmarket" if journal else "prompt-test",
                                 step_id="agent_daily_journal-test" if journal else None,
                                 tool_whitelist={tool} if journal else {tool, "get_fundamentals"},
                                 initial_evidence=[("task_run_ledger", "{}")])
    assert "行情已查询" in step.run("查询002415的收盘价")
    history = SessionStore(config.data_dir / "agent_sessions").load(step.session_id)
    assert [row.content for row in history.messages if row.role == "tool"] == ([receipt] if journal else [receipt, fundamentals])
    assert calls == ([False, True, True, True] if journal else [True, False, False])


@pytest.mark.parametrize("model", ["qwen3.5-35b-a3b", "qwen3.6-35b-a3b", "qwen3.8-27b"])
def test_maintenance_uses_closed_thinking_template_in_raw_endpoint(monkeypatch, tmp_path, model):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, text=_sse(
            {"index": 0, "text": "[1,3,5]", "finish_reason": "stop"},
        ), headers={"content-type": "text/event-stream"})

    # A real SDK transport verifies serialization, rather than just inspecting a mock call.
    monkeypatch.setattr("trade_compass_agent.llm.providers._usage_http_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    client = OpenAIChatClient(model=model, api_key="lmstudio", name="lmstudio",
                              base_url="http://localhost:1234/v1", usage_db_path=tmp_path / "usage.db")
    with llm_maintenance_mode():
        result = client.complete([ChatMessage(role="system", content="整理"), ChatMessage(role="user", content="记录")])
    assert json.loads(result.content) == [1, 3, 5]
    assert requests[0].url.path == "/v1/completions"
    body = json.loads(requests[0].content)
    assert body["prompt"].endswith("<|im_start|>assistant\n<think>\n\n</think>\n\n")
    assert "<|im_start|>system\n整理<|im_end|>" in body["prompt"]
    assert body["stream"] is True and body["max_tokens"] == 4096


@pytest.mark.parametrize("model", ["qwen3.6-35b-a3b", "qwen3.8-27b"])
def test_schema_maintenance_preserves_closed_thinking_template_and_enforces_grammar(monkeypatch, tmp_path, model):
    from trade_compass_agent.runtime.report_contract import ReportContentDocument
    requests = []
    value = '{"schema_version":1,"items":[{"id":"p","section":"market","type":"fact","ref":"e1"}]}'
    def handler(request):
        requests.append(request)
        return httpx.Response(200, text=_sse({"index": 0, "text": value, "finish_reason": "stop"}),
                              headers={"content-type": "text/event-stream"})
    monkeypatch.setattr("trade_compass_agent.llm.providers._usage_http_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    client = OpenAIChatClient(model=model, api_key="lmstudio", name="lmstudio",
                             base_url="http://localhost:1234/v1", usage_db_path=tmp_path / "usage.db")
    with llm_maintenance_mode(max_tokens=16384, response_schema=ReportContentDocument.model_json_schema()):
        result = client.complete([ChatMessage(role="user", content="报告")])
    assert result.content == value
    assert requests[0].url.path == "/v1/completions"
    body = json.loads(requests[0].content)
    assert body["response_format"]["json_schema"]["schema"] == ReportContentDocument.model_json_schema()
    assert body["max_tokens"] == 16384 and body["prompt"].endswith("</think>\n\n")
    from trade_compass_agent.llm.providers import _response_schema
    assert _response_schema.get() is None


@pytest.mark.parametrize("model", ["qwen3.6-35b-a3b", "qwen3.8-27b"])
@pytest.mark.parametrize("parent_limit", [8192, 32768])
@pytest.mark.parametrize('precise', [False, True])
def test_bounded_natural_writing_keeps_reasoning_private_without_raw_template(monkeypatch, tmp_path, model, parent_limit, precise):
    from trade_compass_agent.llm.providers import llm_response_contract, _response_output_limit, _precise_response
    requests = []
    value = '{"schema_version":1,"items":[]}'
    def handler(request):
        requests.append(request)
        return httpx.Response(200, text=_sse(
            {"index": 0, "delta": {"reasoning_content": "private planning"}, "finish_reason": None},
            {"index": 0, "delta": {"content": value}, "finish_reason": "stop"},
        ), headers={"content-type": "text/event-stream"})
    monkeypatch.setattr("trade_compass_agent.llm.providers._usage_http_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    client = OpenAIChatClient(model=model, api_key="lmstudio", name="lmstudio",
                             base_url="http://localhost:1234/v1", usage_db_path=tmp_path / "usage.db")
    deltas = []
    with llm_response_contract(max_tokens=parent_limit, precise=precise):
        with llm_response_contract(max_tokens=16384):
            assert _precise_response.get() is precise
            result = client.stream_complete([ChatMessage(role="user", content="组织报告正文")], on_delta=deltas.append)
        assert _response_output_limit.get() == parent_limit
    assert requests[0].url.path == "/v1/chat/completions"
    body = json.loads(requests[0].content)
    assert "prompt" not in body and "response_format" not in body and "tools" not in body
    assert body["max_tokens"] == min(parent_limit, 16384)
    assert body['temperature'] == (0.6 if precise and '3.6' in model else 1.0)
    assert body['presence_penalty'] == (0.0 if precise or '3.8' in model else 1.5)
    assert result.content == "".join(deltas) == value
    assert _response_output_limit.get() is None
    assert not _precise_response.get()


@pytest.mark.parametrize("model", ["qwen3.6-35b-a3b", "qwen3.8-27b"])
@pytest.mark.parametrize("parent_limit", [4096, 32768])
@pytest.mark.parametrize("complete", [True, False])
def test_local_semantic_review_uses_private_reasoning_inside_formatting_context(
    monkeypatch, tmp_path, model, parent_limit, complete,
):
    from trade_compass_agent.llm import providers
    from trade_compass_agent.runtime.exceptions import LLMIncompleteResponseError
    requests = []
    value = '{"assessments":[]}'
    def handler(request):
        requests.append(request)
        choices = [{"index": 0, "delta": {"reasoning_content": "private evidence comparison"}, "finish_reason": None}]
        choices.append({"index": 0, "delta": {"content": value} if complete else {},
                        "finish_reason": "stop" if complete else "length"})
        return httpx.Response(200, text=_sse(*choices), headers={"content-type": "text/event-stream"})
    monkeypatch.setattr(providers, "_usage_http_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(providers, "_measure_lmstudio_context",
                        lambda *args, **kwargs: providers.ContextMeasurement(64, 131072))
    config = AppConfig(data_dir=tmp_path/"data", memory_dir=tmp_path/"memory",
        llm=LLMConfig(provider="disabled", local_report_review_model=model))
    callback = providers.create_local_report_fact_check(config)
    outer_schema = {"type": "object", "properties": {"formatting": {"type": "string"}}}
    with llm_request_deadline(time.monotonic()+30):
        with llm_maintenance_mode(max_tokens=parent_limit, response_schema=outer_schema):
            if complete:
                assert callback("Assess supplied assertions.", "{}") == value
            else:
                with pytest.raises(LLMIncompleteResponseError):
                    callback("Assess supplied assertions.", "{}")
            assert providers._maintenance_mode.get()
            assert providers._response_output_limit.get() == parent_limit
            assert providers._response_schema.get() is outer_schema
            assert not providers._precise_response.get()
    assert not providers._maintenance_mode.get() and providers._response_output_limit.get() is None
    assert len(requests) == 1  # No retry or second verdict after reasoning exhaustion.
    assert requests[0].url.host == "localhost" and requests[0].url.path == "/v1/chat/completions"
    body = json.loads(requests[0].content)
    assert body["model"] == model and body["max_tokens"] == min(parent_limit, 16384)
    assert body['temperature'] == (0.6 if '3.6' in model else 1.0) and body['presence_penalty'] == 0.0
    assert "prompt" not in body and "response_format" not in body and "tools" not in body
    assert "private evidence comparison" not in json.dumps(body)


@pytest.mark.parametrize('model,summary_temperature,summary_penalty', [
    ('qwen3.6-35b-a3b', 0.7, 1.5), ('qwen3.5-35b-a3b', 0.3, None),
])
def test_precise_sampling_does_not_leak_to_chat_or_raw_maintenance_after_failure(
    monkeypatch, tmp_path, model, summary_temperature, summary_penalty,
):
    from trade_compass_agent.llm.providers import llm_response_contract, _precise_response
    requests = []
    def handler(request):
        requests.append(json.loads(request.content))
        choice = ({'index': 0, 'text': 'summary', 'finish_reason': 'stop'}
                  if request.url.path == '/v1/completions' else
                  {'index': 0, 'delta': {'content': '{}'}, 'finish_reason': 'stop'})
        return httpx.Response(200, text=_sse(choice), headers={'content-type': 'text/event-stream'})
    monkeypatch.setattr('trade_compass_agent.llm.providers._usage_http_client',
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    client = OpenAIChatClient(model=model, api_key='local', name='lmstudio',
        base_url='http://localhost:1234/v1', usage_db_path=tmp_path/'usage.db')
    messages = [ChatMessage(role='user', content='{}')]
    client.stream_complete(messages)
    with pytest.raises(RuntimeError, match='scoped failure'):
        with llm_response_contract(max_tokens=256, precise=True):
            with llm_response_contract(max_tokens=4096):
                client.stream_complete(messages)
            with llm_maintenance_mode(max_tokens=128):
                assert client.stream_complete(messages).content == 'summary'
            assert _precise_response.get()
            raise RuntimeError('scoped failure')
    assert not _precise_response.get()
    client.stream_complete(messages)
    assert len(requests) == 4
    assert [(r['temperature'], r.get('presence_penalty')) for r in requests] == [
        (1.0, 1.5), (0.6, 0.0), (summary_temperature, summary_penalty), (1.0, 1.5)]
    assert requests[1]['max_tokens'] == 256 and requests[2]['max_tokens'] == 128
    assert all('tools' not in row for row in requests)


def test_concurrent_chat_does_not_inherit_another_reports_precision_scope(monkeypatch, tmp_path):
    from trade_compass_agent.llm.providers import llm_response_contract
    requests, errors = [], []
    entered, release = threading.Event(), threading.Event()
    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, text=_sse(
            {'index': 0, 'delta': {'content': '{}'}, 'finish_reason': 'stop'}),
            headers={'content-type': 'text/event-stream'})
    monkeypatch.setattr('trade_compass_agent.llm.providers._usage_http_client',
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    client = OpenAIChatClient(model='qwen3.6-35b-a3b', api_key='local', name='lmstudio',
        base_url='http://localhost:1234/v1', usage_db_path=tmp_path/'usage.db')
    def report():
        try:
            with llm_response_contract(max_tokens=256, precise=True):
                entered.set()
                assert release.wait(2)
                client.stream_complete([ChatMessage(role='user', content='report')])
        except BaseException as exc:
            errors.append(exc)
    worker = threading.Thread(target=report)
    worker.start()
    try:
        assert entered.wait(2)
        client.stream_complete([ChatMessage(role='user', content='ordinary chat')])
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive() and not errors and len(requests) == 2
    assert [(r['temperature'], r['presence_penalty']) for r in requests] == [(1.0, 1.5), (0.6, 0.0)]


@pytest.mark.parametrize("value,finish", [("unstructured output", "stop"), ('{"items":[]}', "stop"),
                                        ('{"schema_version":1,"items":[]}', "length")])
def test_report_still_rejects_nonconforming_or_truncated_provider_output(monkeypatch, tmp_path, value, finish):
    from trade_compass_agent.runtime.report_publication import publish_report
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, text=_sse({"index": 0, "delta": {"content": value}, "finish_reason": finish}),
                              headers={"content-type": "text/event-stream"})
    monkeypatch.setattr("trade_compass_agent.llm.providers._usage_http_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    client = OpenAIChatClient(model="qwen3.6-35b-a3b", api_key="lmstudio", name="lmstudio", max_retries=2,
                             base_url="http://localhost:1234/v1", usage_db_path=tmp_path / "usage.db")
    def call(system, user):
        return client.complete([ChatMessage(role="system", content=system), ChatMessage(role="user", content=user)]).content
    result = publish_report(task="报告价格", draft="", tool_results=[], run_scope="invalid", call=call)
    assert result.verification["report"] == "unavailable"
    assert len(calls) == (1 if finish == "length" else 3)
    assert all("tools" not in json.loads(request.content) for request in calls)


@pytest.mark.parametrize("model", ["qwen3.5-35b-a3b", "qwen3.8-27b"])
def test_local_timeout_is_not_replayed_by_sdk(monkeypatch, tmp_path, model):
    requests = []

    def handler(request):
        requests.append(request)
        raise httpx.ReadTimeout("model stalled", request=request)

    monkeypatch.setattr("trade_compass_agent.llm.providers._usage_http_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    client = OpenAIChatClient(model=model, api_key="lmstudio", name="lmstudio",
                              base_url="http://localhost:1234/v1", max_retries=2,
                              usage_db_path=tmp_path / "usage.db")
    with pytest.raises(AgentTurnError, match="timed out"):
        client.complete([ChatMessage(role="user", content="test")])
    assert len(requests) == 1


def test_background_summary_also_uses_non_thinking_mode(monkeypatch, tmp_path):
    from trade_compass_agent.runtime import loop

    captured = {}
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **kwargs: captured.update(kwargs))
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, text=_sse(
            {"index": 0, "text": '{"session_summary":"summary"}', "finish_reason": "stop"},
        ), headers={"content-type": "text/event-stream"})

    monkeypatch.setattr("trade_compass_agent.llm.providers._usage_http_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="lmstudio", model="qwen3.5-35b-a3b"))
    loop.AgentLoop.from_config(config)
    assert json.loads(captured["llm_call"]("summarize", "records"))["session_summary"] == "summary"
    assert calls[0].url.path == "/v1/completions"


def test_legacy_learning_provider_preserves_thinking(monkeypatch, tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, text=_sse(
            {"index": 0, "delta": {"reasoning_content": "private judgment"}, "finish_reason": None},
            {"index": 0, "delta": {"content": "summary"}, "finish_reason": "stop"},
        ), headers={"content-type": "text/event-stream"})

    monkeypatch.setattr("trade_compass_agent.llm.providers._usage_http_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    provider = create_llm_provider(provider="lmstudio", model="qwen3.5-35b-a3b", enabled=True, data_dir=tmp_path)
    assert provider.complete(LLMRequest(prompt="summarize", purpose="memory_compaction")).text == "summary"
    assert requests[0].url.path == "/v1/chat/completions" and len(requests) == 1


@pytest.mark.parametrize("model,penalty", [("qwen3.5-35b-a3b", 1.5), ("qwen3.6-35b-a3b", 1.5), ("qwen3.8-27b", 0.0)])
def test_memory_judgment_thinks_and_only_explicit_summary_disables_thinking(monkeypatch, tmp_path, model, penalty):
    requests = []

    def handler(request):
        requests.append(request)
        choices = ({"index": 0, "text": "summary", "finish_reason": "stop"},) if request.url.path == "/v1/completions" else (
            {"index": 0, "delta": {"reasoning_content": "private judgment"}, "finish_reason": None},
            {"index": 0, "delta": {"content": "judgment"}, "finish_reason": "stop"},
        )
        return httpx.Response(200, text=_sse(*choices), headers={"content-type": "text/event-stream"})

    monkeypatch.setattr("trade_compass_agent.llm.providers._usage_http_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="lmstudio", model=model))
    assert builtin_operations._memory_llm_call(config, "评估证据", "records") == "judgment"
    assert builtin_operations._summary_llm_call(config, "压缩已知事实", "records") == "summary"
    assert builtin_operations._memory_llm_call(config, "提炼经验", "records") == "judgment"
    assert [r.url.path for r in requests] == ["/v1/chat/completions", "/v1/completions", "/v1/chat/completions"]
    thinking = json.loads(requests[0].content)
    assert thinking["temperature"] == 1.0 and thinking["top_p"] == .95
    assert thinking["presence_penalty"] == penalty and thinking["top_k"] == 20 and thinking["repeat_penalty"] == 1.0
    summary = json.loads(requests[1].content)
    if "3.8" in model or "3.6" in model:
        assert summary["temperature"] == .7 and summary["presence_penalty"] == 1.5
        assert thinking["max_tokens"] == 32768
    else:
        assert summary["temperature"] == .3 and "presence_penalty" not in summary


@pytest.mark.parametrize("provider,model", [("lmstudio", "other-model"), ("openai", "qwen3.5-35b-a3b")])
def test_qwen_thinking_sampling_does_not_change_other_providers_or_models(monkeypatch, tmp_path, provider, model):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, text=_sse(
            {"index": 0, "delta": {"content": "answer"}, "finish_reason": "stop"},
        ), headers={"content-type": "text/event-stream"})

    monkeypatch.setattr("trade_compass_agent.llm.providers._usage_http_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    client = OpenAIChatClient(model=model, api_key="test", name=provider,
                             base_url="http://localhost:1234/v1", usage_db_path=tmp_path / "usage.db")
    assert client.stream_complete([ChatMessage(role="user", content="question")]).content == "answer"
    body = json.loads(requests[0].content)
    assert body["temperature"] == .3 and "presence_penalty" not in body and "top_k" not in body


@pytest.mark.parametrize("weekly", [False, True])
def test_dream_diary_respects_configured_agent_budget(monkeypatch, tmp_path, weekly):
    from trade_compass_agent.memory.dream_diary import run_dream_diary

    captured = {}

    class Session:
        def __init__(self, config, *, job_id, **kwargs):
            captured["job_id"] = job_id

        def run(self, prompt, *, timeout):
            captured["timeout"] = timeout
            return "日记"

    monkeypatch.setattr("trade_compass_agent.ops.agent_session.ScheduledAgentSession", Session)
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory",
                       llm=LLMConfig(agent_timeout=3600))
    assert run_dream_diary(config, "observations", weekly=weekly) == "日记"
    assert captured == {"job_id": "dreaming-weekly-diary" if weekly else "dreaming-diary", "timeout": 3600}


@pytest.mark.parametrize("weekly", [False, True])
def test_dreaming_routes_only_time_tree_compression_to_non_thinking(monkeypatch, tmp_path, weekly):
    from trade_compass_agent.llm.providers import _maintenance_mode
    from trade_compass_agent.memory.observation_store import ObservationStore
    from trade_compass_agent.memory.time_tree import TimeTree
    from trade_compass_agent.ops.job_definition import StepContext

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.scheduler.timezone)).date()
    calls = []
    ObservationStore(config.data_dir / "observations.db").append("source", "analyze", "已观察事实")

    def memory_call(_config, system, content):
        calls.append((system, _maintenance_mode.get()))
        return "事实摘要"

    def patterns(_observations, _decisions, llm_call, **_kwargs):
        llm_call("pattern judgment", "evidence")
        return []

    def promotions(_candidates, _memory, _observations, *, llm_call, **_kwargs):
        llm_call("promotion judgment", "evidence")
        return []

    monkeypatch.setattr(builtin_operations, "_memory_llm_call", memory_call)
    monkeypatch.setattr("trade_compass_agent.memory.patterns.discover_patterns", patterns)
    monkeypatch.setattr("trade_compass_agent.memory.promotion.apply_promotions", promotions)
    monkeypatch.setattr("trade_compass_agent.memory.dream_diary.run_dream_diary", lambda *_args, **_kwargs: "日记")
    if weekly:
        TimeTree(config.data_dir / "time_tree.db").seal_day(
            today.isoformat(), obs_summaries=["已观察事实"], session_summaries=[],
            concepts=[], symbols=[], obs_ids=[], session_ids=[],
        )
    operation = builtin_operations.run_weekly_dreaming if weekly else builtin_operations.run_dreaming
    asyncio.run(operation(StepContext(config=config, date=today, job_id="weekly" if weekly else "postmarket")))
    assert any(non_thinking for _, non_thinking in calls)
    assert ("pattern judgment", False) in calls and ("promotion judgment", False) in calls
    assert all(non_thinking for system, non_thinking in calls if "judgment" not in system)


def test_stream_keeps_reasoning_private_and_preserves_tool_calls(monkeypatch, tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, text=_sse(
            {"index": 0, "delta": {"reasoning_content": "private reasoning"}, "finish_reason": None},
            {"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                "function": {"name": "analyze_portfolio", "arguments": "{}"}}]}, "finish_reason": "tool_calls"},
        ), headers={"content-type": "text/event-stream"})

    monkeypatch.setattr("trade_compass_agent.llm.providers._usage_http_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    client = OpenAIChatClient(model="qwen3.5-35b-a3b", api_key="lmstudio", name="lmstudio",
                              base_url="http://localhost:1234/v1", usage_db_path=tmp_path / "usage.db")
    deltas = []
    with llm_maintenance_mode():
        result = client.stream_complete([ChatMessage(role="user", content="检查账户")], tools=[{
            "type": "function", "function": {"name": "analyze_portfolio", "parameters": {"type": "object"}},
        }], on_delta=deltas.append)
    assert requests[0].url.path == "/v1/chat/completions"
    assert result.content is None and deltas == []
    assert result.tool_calls[0].name == "analyze_portfolio"
    assert json.loads(result.tool_calls[0].arguments) == {}


def test_nested_agent_deadline_cannot_extend_workflow_budget():
    with llm_request_deadline(time.monotonic() + .1):
        with llm_request_deadline(time.monotonic() + 300):
            assert 0 < _remaining_request_time() <= .1


@pytest.mark.parametrize("parent_event", [False, True])
def test_scheduled_commit_guard_honors_parent_budget_and_cancellation(tmp_path, monkeypatch, parent_event):
    from concurrent.futures import ThreadPoolExecutor
    from trade_compass_agent.ops.agent_session import ScheduledAgentSession
    from trade_compass_agent.portfolio.trading_policy import TradeRejected

    cancelled = threading.Event()
    late_commit = tmp_path / "late-commit"

    class SlowAgent:
        _tools = SimpleNamespace(schemas=[])

        def run_turn(self, *_args, **_kwargs):
            time.sleep(.03)
            if parent_event:
                cancelled.set()
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(self._tools.trade_execution_guard).result()
            late_commit.touch()
            return SimpleNamespace(summary="committed", interrupted=False)

    monkeypatch.setattr("trade_compass_agent.runtime.loop.AgentLoop.from_config", lambda *_args, **_kwargs: SlowAgent())
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    with llm_request_deadline(time.monotonic() + (2 if parent_event else .01), is_cancelled=cancelled.is_set):
        with pytest.raises(TradeRejected if parent_event else TimeoutError):
            ScheduledAgentSession(config, job_id="postmarket").run("guard check", timeout=2)
    assert not late_commit.exists()


@pytest.mark.parametrize("model", ["qwen3.5-35b-a3b", "qwen3.8-27b"])
def test_deadline_interrupts_real_socket_read_without_waiting_for_read_timeout(tmp_path, model):
    released = threading.Event()
    requests = []

    class StalledHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.flush()
            released.wait(2)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), StalledHandler)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
    worker.start()
    client = OpenAIChatClient(model=model, api_key="lmstudio", name="lmstudio", timeout=900,
                              base_url=f"http://127.0.0.1:{server.server_port}/v1",
                              usage_db_path=tmp_path / "usage.db")
    started = time.monotonic()
    try:
        with pytest.raises(LLMExecutionCancelled):
            with llm_request_deadline(time.monotonic() + .15, is_cancelled=lambda: False):
                client.complete([ChatMessage(role="user", content="test")])
        assert time.monotonic() - started < .8
        assert requests == ["/v1/chat/completions"]
    finally:
        released.set()
        server.shutdown()
        server.server_close()
        worker.join(1)


@pytest.mark.parametrize("finish,delta,message", [
    ("length", {"content": "unfinished"}, "输出上限"),
    ("stop", {"reasoning_content": "private reasoning"}, "最终答案"),
])
def test_incomplete_generation_cannot_be_published_as_success(monkeypatch, tmp_path, finish, delta, message):
    monkeypatch.setattr("trade_compass_agent.llm.providers._usage_http_client", lambda: httpx.Client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, text=_sse(
            {"index": 0, "delta": delta, "finish_reason": finish},
        ), headers={"content-type": "text/event-stream"}))))
    client = OpenAIChatClient(model="qwen3.5-35b-a3b", api_key="lmstudio", name="lmstudio",
                              base_url="http://localhost:1234/v1", usage_db_path=tmp_path / "usage.db")
    with pytest.raises(AgentTurnError, match=message):
        client.complete([ChatMessage(role="user", content="test")])


def test_empty_final_response_keeps_available_usage_in_failure_audit(monkeypatch, tmp_path):
    body = _sse({"index": 0, "delta": {"reasoning_content": "unfinished reasoning"}, "finish_reason": "stop"})
    usage_chunk = 'data: ' + json.dumps({"id": "test", "model": "qwen3.5-35b-a3b", "choices": [],
        "usage": {"prompt_tokens": 2, "completion_tokens": 4, "total_tokens": 6}}) + '\n\n'
    body = body.replace('data: [DONE]\n\n', usage_chunk + 'data: [DONE]\n\n')
    monkeypatch.setattr("trade_compass_agent.llm.providers._usage_http_client", lambda: httpx.Client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, text=body,
            headers={"content-type": "text/event-stream"}))))
    client = OpenAIChatClient(model="qwen3.5-35b-a3b", api_key="lmstudio", name="lmstudio",
                              base_url="http://localhost:1234/v1", usage_db_path=tmp_path / "usage.db")
    with pytest.raises(AgentTurnError, match="最终答案"):
        client.complete([ChatMessage(role="user", content="test")])
    with sqlite3.connect(tmp_path / "usage.db") as connection:
        assert connection.execute("select status,completion_tokens,sdk_attempts from llm_usage_calls").fetchone() == (
            "failed", 4, 1)


def test_builtin_schedules_allow_slow_models_with_matching_workflow_budgets(tmp_path):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    registry = JobRegistry()
    registry.from_config(config)
    for job in registry.all():
        manifest = engine.load_workflow_asset(engine.BUILTIN_WORKFLOW_DIR / job.workflow_id / "workflow.yaml")
        expected = {"autonomous_trading": 1800, "postmarket": 14400, "weekly": 10800}.get(job.id, 3600)
        assert job.timeout_seconds == manifest.timeout_seconds == expected


@pytest.mark.parametrize("text,receipts,rejected", [
    ("已完成买入000001一百股，交易已记录", [], True),
    ("执行成功：short_stock账户已完成000001买入100股", [], True),
    ("已执行模拟买入交易：000001一百股", [], True),
    ("本轮未成交，建议等待；没有调用交易工具", [], False),
    ("如果买入成功，成交后应检查trade_id", [], False),
    ("执行成功：交易风险分析完成，继续观察", [], False),
    ("已完成市场分析并评估买入条件，当前资金净买入为零", [], False),
    ("今日已成交100股", [("analyze_portfolio", '{"recent_trades":[{"trade_id":"old"}]}')], False),
    ("本轮已成交100股", [("analyze_portfolio", '{"recent_trades":[{"trade_id":"old"}]}')], True),
    ("本轮已成交100股", [("place_paper_trade", '{"status":"executed","trade_id":"new"}')], False),
    ("本轮已成交100股", [("place_paper_trade", '{"error":"rejected"}')], True),
])
def test_execution_claim_requires_current_receipt(text, receipts, rejected):
    from trade_compass_agent.runtime.verifier import unverified_execution_claim
    assert unverified_execution_claim(text, receipts) is rejected


def test_unreviewed_answer_does_not_create_a_trade_or_a_verified_claim(tmp_path, monkeypatch):
    from trade_compass_agent.llm.providers import ChatCompletion
    from trade_compass_agent.ops.agent_session import ScheduledAgentSession
    from trade_compass_agent.portfolio.trading_policy import AutonomousTradingStore
    from trade_compass_agent.runtime import loop

    claim = "执行成功：short_stock账户已完成000001买入100股，交易已记录"
    def stream(*_args, on_delta=None, **_kwargs):
        if on_delta:
            on_delta(claim)
        return ChatCompletion(content=claim)
    client = SimpleNamespace(stream_complete=stream)
    monkeypatch.setattr(loop, "create_chat_client", lambda *_args: client)
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_kwargs: None)
    events = []
    monkeypatch.setattr(loop.AgentLoop, "_emit", lambda _self, event, data: events.append((event, data)))
    learned = []
    monkeypatch.setattr(loop, "curate_turn_insight", lambda **kwargs: learned.append(kwargs))
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    AutonomousTradingStore(config.data_dir).set_enabled(True)
    scheduled = ScheduledAgentSession(config, job_id="autonomous_trading")
    scheduled.run("检查并执行交易", timeout=5)
    assert not scheduled.degraded and scheduled.verification["status"] == "not_reviewed"
    assert not (config.data_dir / "paper_trades.jsonl").exists()
    assert all(row["response"].verification["status"] == "not_reviewed" for row in learned)
    session = next((config.data_dir / "agent_sessions").glob("*.jsonl"))
    assert claim in session.read_text()
    assert any(event == "delta" and claim in data.get("text", "") for event, data in events)
    artifact = json.loads((config.data_dir / "report_artifacts" /
                          (scheduled.verification["artifact_id"] + ".json")).read_text())
    assert artifact["execution_records"] == [] and not artifact["review_valid"]


@pytest.mark.parametrize("model", ["qwen3.5-35b-a3b", "qwen3.8-27b"])
@pytest.mark.parametrize("reasoning_finish", ["stop", "length"])
def test_reasoning_only_finish_uses_one_readonly_finalization_without_replaying_order(tmp_path, monkeypatch, model, reasoning_finish):
    from trade_compass_agent.ops.agent_session import ScheduledAgentSession
    from trade_compass_agent.portfolio.trading_policy import AutonomousTradingStore
    from trade_compass_agent.runtime import loop
    from trade_compass_agent.runtime.tools.registry import ToolRegistry

    requests = []
    orders = []

    def handler(request):
        requests.append(request)
        from report_contract_helpers import report_reply
        payload = json.loads(request.content)
        messages = [SimpleNamespace(content=message.get("content", "")) for message in payload.get("messages", [])]
        if "prompt" in payload:
            assert payload["max_tokens"] == (8192 if model.startswith("qwen3.5") else 16384)
            user_json = payload["prompt"].split("<|im_start|>user\n", 1)[1].split("<|im_end|>", 1)[0]
            messages = [SimpleNamespace(content=user_json)]
        publication = report_reply(messages) if messages else None
        if publication:
            if "prompt" in payload:
                body = 'data: ' + json.dumps({"choices": [{"text": publication.content, "finish_reason": "stop"}]}) + '\n\ndata: [DONE]\n\n'
                return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
            return httpx.Response(200, text=_sse({"index": 0, "delta": {"content": publication.content}, "finish_reason": "stop"}),
                                  headers={"content-type": "text/event-stream"})
        if len(requests) == 1:
            body = _sse({"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "order", "type": "function",
                "function": {"name": "place_paper_trade", "arguments": json.dumps({"symbol": "000001", "side": "buy",
                    "quantity": 100, "account": "short_stock", "price_source": "market_quote"})}}]}, "finish_reason": "tool_calls"})
        elif len(requests) == 2:
            body = _sse({"index": 0, "delta": {"reasoning_content": "private reasoning"}, "finish_reason": reasoning_finish})
        else:
            body = _sse(
                {"index": 0, "delta": {"reasoning_content": "private final judgment"}, "finish_reason": None},
                {"index": 0, "delta": {"content": "本轮已成交100股，成交ID actual-receipt"}, "finish_reason": "stop"},
            )
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    def execute(_self, name, args):
        assert name == "place_paper_trade"
        orders.append(args)
        return json.dumps({"status": "executed", "trade_id": "actual-receipt", "symbol": "000001",
                           "quantity": 100, "price": 10, "account": "short_stock", "side": "buy", "timestamp": "2026-11-10T10:00:00+08:00"})

    monkeypatch.setattr("trade_compass_agent.llm.providers._usage_http_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_kwargs: None)
    monkeypatch.setattr(ToolRegistry, "_execute", execute)
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="lmstudio", model=model))
    AutonomousTradingStore(config.data_dir).set_enabled(True)
    reply = ScheduledAgentSession(config, job_id="autonomous_trading").run("买入000001100股", timeout=5)
    assert len(orders) == 1 and "actual-receipt" in reply
    assert [r.url.path for r in requests] == ["/v1/chat/completions"] * 3
    previous = json.loads(requests[1].content)
    finalization = json.loads(requests[2].content)
    assert finalization["tools"] == previous["tools"]
    assert finalization["tool_choice"] == "none"
    assert finalization["messages"][:len(previous["messages"])] == previous["messages"]
    assert all("tools" not in json.loads(request.content) for request in requests[3:])
    final_messages = json.dumps(finalization["messages"])
    assert "actual-receipt" in final_messages
    assert "private reasoning" not in final_messages and "private" not in reply
    with sqlite3.connect(config.data_dir / "llm_usage.db") as connection:
        assert connection.execute("select max(sdk_attempts) from llm_usage_calls").fetchone() == (1,)


def test_prejob_reflection_is_inside_budget_and_does_not_block_scheduler(tmp_path):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    store = SqliteRunStore(config.data_dir / "scheduler.db")
    stopped = threading.Event()

    def resolve(*_args, **_kwargs):
        try:
            while True:
                _remaining_request_time()
                time.sleep(.005)
        finally:
            stopped.set()

    reflection = SimpleNamespace(resolve_pending=resolve, get_context=lambda *_args, **_kwargs: "")
    job = JobDefinition(id="probe", name="probe", description="", schedule="", workflow_id="postmarket_archive",
                        agent_session="probe", trading_day_only=False, timeout_seconds=.08)

    async def run():
        heartbeat = asyncio.create_task(asyncio.sleep(.02, result="alive"))
        result = await JobExecutor(config, store, reflection=reflection).execute(job, trigger="cli")
        assert heartbeat.done() and await heartbeat == "alive"
        return result

    result = asyncio.run(run())
    assert result.status == "timed_out" and stopped.is_set()


@pytest.mark.parametrize("stalled", [False, True])
@pytest.mark.parametrize("summary", [False, True])
def test_job_deadline_stops_current_llm_and_prevents_memory_fallback(tmp_path, monkeypatch, stalled, summary):
    requests = []
    closed = []
    stream_closed = threading.Event()

    class SlowStream(httpx.SyncByteStream):
        def __iter__(self):
            if stalled:
                assert stream_closed.wait(1), "deadline must interrupt a stalled response"
                return
            for _ in range(100):
                time.sleep(.01)
                delta = {"text": " "} if summary else {"delta": {"reasoning_content": "thinking"}}
                yield _sse({"index": 0, **delta, "finish_reason": None}).replace("data: [DONE]\n\n", "").encode()

        def close(self):
            closed.append(True)
            stream_closed.set()

    def handler(request):
        requests.append(request)
        return httpx.Response(200, stream=SlowStream(), headers={"content-type": "text/event-stream"})

    monkeypatch.setattr("trade_compass_agent.llm.providers._usage_http_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="lmstudio", model="qwen3.5-35b-a3b"))

    async def maintenance(ctx):
        try:
            call = builtin_operations._summary_llm_call if summary else builtin_operations._memory_llm_call
            call(ctx.config, "JSON", "records")
        except Exception:
            (tmp_path / "incorrect-fallback").touch()
        (tmp_path / "late-write").touch()
        return StepOutput("done")

    monkeypatch.setattr(builtin_operations, "run_dreaming", maintenance)
    manifest = replace(engine.load_workflow_asset(engine.BUILTIN_WORKFLOW_DIR / "postmarket_archive/workflow.yaml"),
                       steps=(engine.WorkflowStep(id="dreaming", type="tool", uses="tool:builtin.run_dreaming",
                           with_inputs={"job_id": "probe", "as_of": "2026-10-16"}),), timeout_seconds=30)
    stack = engine.MarketStack.from_config(config)
    monkeypatch.setattr(engine, "run_workflow_asset_by_id", lambda _id, inputs, **kwargs:
                        engine.run_workflow_asset(manifest, inputs, stack=stack, **kwargs))
    store = SqliteRunStore(config.data_dir / "scheduler.db")
    job = JobDefinition(id="probe", name="probe", description="", schedule="", workflow_id="postmarket_archive",
                        trading_day_only=False, timeout_seconds=.2)
    started = time.monotonic()
    run = asyncio.run(JobExecutor(config, store).execute(job, trigger="api"))
    assert time.monotonic() - started < .8
    assert run.status == "timed_out" and closed and len(requests) == 1
    assert not (tmp_path / "incorrect-fallback").exists()
    assert not (tmp_path / "late-write").exists()
    record = json.loads((config.data_dir / "workflow_runs" / run.id / "run.json").read_text())
    assert record["status"] == "timed_out"


def test_qwen38_vision_keeps_explicit_output_limit(monkeypatch, tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, text=_sse(
            {"index": 0, "delta": {"content": "图片中有三项"}, "finish_reason": "stop"},
        ), headers={"content-type": "text/event-stream"})

    monkeypatch.setattr("trade_compass_agent.llm.providers._usage_http_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    client = OpenAIChatClient(model="qwen3.8-27b", api_key="lmstudio", name="lmstudio",
                              base_url="http://localhost:1234/v1", usage_db_path=tmp_path / "usage.db")
    messages = [{"role": "user", "content": [{"type": "text", "text": "数出图片中的项目"}]}]
    with llm_request_deadline(time.monotonic() + 30):
        assert client.complete_raw(messages, max_tokens=128).content == "图片中有三项"
    body = json.loads(requests[0].content)
    assert body["model"] == "qwen3.8-27b" and body["messages"] == messages
    assert body["max_tokens"] == 128 and body["presence_penalty"] == 0


@pytest.mark.parametrize("provider", ["lmstudio", "ollama"])
def test_local_provider_health_does_not_require_remote_credentials(client, tmp_path, monkeypatch, provider):
    from trade_compass_agent.config import invalidate_config_cache

    path = tmp_path / "local-health.yaml"
    path.write_text(f"llm:\n  provider: {provider}\n  model: qwen3.8-27b\n")
    monkeypatch.setenv("TRADE_COMPASS_CONFIG", str(path))
    for key in ["DEEPSEEK_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DASHSCOPE_API_KEY"]:
        monkeypatch.setenv(key, "")
    (tmp_path / "data").mkdir(exist_ok=True)
    invalidate_config_cache()
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["checks"]["llm"] == "ok"
    assert response.json()["status"] == "ok"
