from __future__ import annotations

from dataclasses import replace
import sys
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock

import httpx
import pytest

import trade_compass_agent.runtime.intake  # noqa: F401 — prime import graph
from trade_compass_agent.config import AgentConfig, AppConfig, LLMConfig
from trade_compass_agent.llm.providers import (
    ChatMessage,
    DEEPSEEK_BASE_URL,
    OpenAIChatClient,
    create_chat_client,
    create_llm_provider,
    create_vision_client,
    is_vision_capable,
)
from trade_compass_agent.runtime.exceptions import AgentTurnError
from trade_compass_agent.runtime.intake import enrich_user_message


@pytest.fixture()
def deepseek_config() -> AppConfig:
    return AppConfig(
        agent=AgentConfig(require_llm=True, multimodal=True),
        llm=LLMConfig(
            provider="deepseek",
            model="deepseek-chat",
            api_key_env="DEEPSEEK_API_KEY",
        ),
    )


@pytest.fixture()
def mock_openai_client(monkeypatch):
    mock_openai_cls = MagicMock()
    mock_module = MagicMock()
    mock_module.OpenAI = mock_openai_cls
    monkeypatch.setitem(sys.modules, "openai", mock_module)
    return mock_openai_cls


def test_create_chat_client_deepseek(
    deepseek_config: AppConfig, monkeypatch, mock_openai_client: MagicMock
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    mock_openai_client.return_value = MagicMock()

    client = create_chat_client(deepseek_config)

    mock_openai_client.assert_called_once_with(
        api_key="test-key", timeout=deepseek_config.llm.timeout, max_retries=2,
        base_url=DEEPSEEK_BASE_URL, http_client=ANY,
    )
    assert client.name == "deepseek"
    assert client.model == "deepseek-chat"


def test_create_llm_provider_deepseek(monkeypatch, mock_openai_client: MagicMock) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    mock_openai_client.return_value = MagicMock()

    provider = create_llm_provider(
        provider="deepseek",
        model="deepseek-chat",
        api_key_env="DEEPSEEK_API_KEY",
        enabled=True,
    )

    mock_openai_client.assert_called_once_with(api_key="test-key", base_url=DEEPSEEK_BASE_URL)
    assert provider.name == "deepseek"
    assert provider.model == "deepseek-chat"


@pytest.mark.parametrize("thinking", [False, True])
def test_deepseek_resumes_saved_tool_result_without_reasoning_history(
    thinking, deepseek_config, monkeypatch, mock_openai_client,
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    config = replace(deepseek_config, llm=replace(deepseek_config.llm, model="deepseek-flash", thinking=thinking))
    api = mock_openai_client.return_value

    def respond(**request):
        assert request["extra_body"]["thinking"] == {"type": "disabled"}
        assert "reasoning_content" not in request["messages"][1]
        assert request["messages"][2]["tool_call_id"] == "recorded-call"
        delta = SimpleNamespace(content="已读取回执", tool_calls=None)
        return iter([SimpleNamespace(choices=[SimpleNamespace(delta=delta)])])

    api.chat.completions.create.side_effect = respond
    client = create_chat_client(config)
    messages = [
        ChatMessage(role="user", content="用已保存的回执完成核对"),
        ChatMessage(role="assistant", tool_calls=[{
            "id": "recorded-call", "type": "function",
            "function": {"name": "read_note", "arguments": "{}"},
        }]),
        ChatMessage(role="tool", tool_call_id="recorded-call", content="已核对"),
    ]
    assert client.stream_complete(messages).content == "已读取回执"


@pytest.mark.parametrize("tool_setup", ["fresh", "prior_reply", "live_tool", "none"])
def test_deepseek_thinking_applies_to_independent_requests(tool_setup, mock_openai_client):
    client = OpenAIChatClient(model="deepseek-flash", api_key="test-key", name="deepseek", thinking=True)
    api = mock_openai_client.return_value
    delta = SimpleNamespace(content="完成核对", tool_calls=None)
    api.chat.completions.create.return_value = iter([SimpleNamespace(choices=[SimpleNamespace(delta=delta)])])
    tools = None if tool_setup == "none" else [{"type": "function", "function": {"name": "read_note"}}]
    messages = [ChatMessage(role="user", content="核对回执支持的结论")]
    if tool_setup in {"prior_reply", "none"}:
        messages.append(ChatMessage(role="assistant", content="已有答复"))
    if tool_setup == "live_tool":
        messages.extend([
            ChatMessage(role="assistant", reasoning_content="transient", tool_calls=[{
                "id": "live-call", "type": "function", "function": {"name": "read_note", "arguments": "{}"},
            }]),
            ChatMessage(role="tool", content="回执", tool_call_id="live-call"),
        ])
    assert client.stream_complete(messages, tools=tools).content == "完成核对"
    request = api.chat.completions.create.call_args.kwargs
    mode = request["extra_body"]["thinking"]["type"]
    assert mode == ("disabled" if tool_setup == "prior_reply" else "enabled")
    if tool_setup == "live_tool":
        assert request["messages"][1]["reasoning_content"] == "transient"


def test_deepseek_does_not_return_unfinished_private_reasoning(mock_openai_client):
    client = OpenAIChatClient(model="deepseek-flash", api_key="test-key", name="deepseek", thinking=True)
    api = mock_openai_client.return_value
    message = SimpleNamespace(content=None, tool_calls=None, reasoning_content="private")
    api.chat.completions.create.return_value = SimpleNamespace(choices=[SimpleNamespace(message=message)])
    result = client.complete([ChatMessage(role="user", content="审核原文")])
    assert result.content is None
    assert not result.reasoning_content


def test_deepseek_flash_is_vision_capable() -> None:
    assert is_vision_capable("deepseek-flash") is True


def test_create_vision_client_uses_deepseek_flash(
    monkeypatch, mock_openai_client: MagicMock
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    mock_openai_client.return_value = MagicMock()
    config = AppConfig(
        llm=LLMConfig(
            provider="deepseek",
            model="deepseek-flash",
            api_key_env="DEEPSEEK_API_KEY",
            vision_model="deepseek-flash",
            vision_provider="deepseek",
            vision_api_key_env="DEEPSEEK_API_KEY",
        )
    )

    client = create_vision_client(config)

    mock_openai_client.assert_called_once_with(
        api_key="test-key", timeout=config.llm.timeout, max_retries=2,
        base_url=DEEPSEEK_BASE_URL, http_client=ANY,
    )
    assert client is not None
    assert client.name == "deepseek-vision"
    assert client.model == "deepseek-flash"


def test_stream_complete_retries_read_timeout_before_first_delta(
    mock_openai_client: MagicMock,
) -> None:
    request = httpx.Request("POST", DEEPSEEK_BASE_URL)

    class TimeoutStream:
        def __iter__(self):
            return self

        def __next__(self):
            raise httpx.ReadTimeout("slow response", request=request)

    chunk = SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(tool_calls=None, content="最终计划"))]
    )
    api = MagicMock()
    api.chat.completions.create.side_effect = [TimeoutStream(), iter([chunk])]
    mock_openai_client.return_value = api
    client = OpenAIChatClient(
        model="deepseek-chat",
        api_key="test-key",
        base_url=DEEPSEEK_BASE_URL,
        timeout=180.0,
        max_retries=1,
    )

    result = client.stream_complete([])

    assert result.content == "最终计划"
    assert api.chat.completions.create.call_count == 2


def test_stream_complete_does_not_retry_after_partial_delta(
    mock_openai_client: MagicMock,
) -> None:
    request = httpx.Request("POST", DEEPSEEK_BASE_URL)
    chunk = SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(tool_calls=None, content="部分内容"))]
    )

    def partial_stream():
        yield chunk
        raise httpx.ReadTimeout("stream interrupted", request=request)

    api = MagicMock()
    api.chat.completions.create.return_value = partial_stream()
    mock_openai_client.return_value = api
    client = OpenAIChatClient(
        model="deepseek-chat",
        api_key="test-key",
        base_url=DEEPSEEK_BASE_URL,
        timeout=180.0,
        max_retries=1,
    )

    with pytest.raises(AgentTurnError, match="stream interrupted"):
        client.stream_complete([])

    api.chat.completions.create.assert_called_once()


def test_deepseek_image_attachment_skips_vision(tmp_path) -> None:
    config = AppConfig(
        memory_dir=tmp_path / "memory",
        data_dir=tmp_path / "data",
        agent=AgentConfig(multimodal=True),
        llm=LLMConfig(provider="deepseek"),
    )
    import base64
    valid_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 50).decode()
    enriched = enrich_user_message(
        "看图",
        [{"type": "image", "content": valid_b64, "mime": "image/png"}],
        config=config,
        memory_dir=config.memory_dir,
    )
    assert "附件·图片" in enriched
    assert "image_ocr" in enriched or "image_analyze" in enriched
