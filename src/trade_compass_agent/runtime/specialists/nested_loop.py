from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from trade_compass_agent.llm.providers import (
    ChatClient,
    ChatMessage,
    check_execution_active,
    is_lmstudio_qwen,
    llm_maintenance_mode,
    llm_response_contract,
    llm_tool_choice,
)
from trade_compass_agent.runtime.activity_events import (
    build_tool_end_payload,
    build_tool_start_payload,
)
from trade_compass_agent.runtime.exceptions import LLMIncompleteResponseError, TurnInterruptedError


def run_react_loop(
    *,
    client: ChatClient,
    messages: list[ChatMessage],
    tool_schemas: list[dict[str, Any]],
    execute_tool: Callable[[str, dict[str, Any]], str],
    max_rounds: int = 6,
    on_tool_event: Callable[[str, dict[str, Any]], None] | None = None,
    final_schema: dict[str, Any] | None = None,
) -> str:
    from trade_compass_agent.llm.native import NativeAgentClient

    tool_started: dict[str, tuple[str, float]] = {}

    def finish_tool(tc, result):
        activity = tool_started.pop(tc.id, None)
        if activity and on_tool_event:
            activity_id, started = activity
            on_tool_event("tool_end", {
                **build_tool_end_payload(tc.name, started, result), "activity_id": activity_id})

    def execute(tc):
        if on_tool_event:
            activity_id = uuid4().hex
            tool_started[tc.id] = activity_id, time.monotonic()
            on_tool_event("tool_start", {
                **build_tool_start_payload(tc.name, tc.arguments), "activity_id": activity_id})
        try:
            args = json.loads(tc.arguments) if tc.arguments and tc.arguments.strip() else {}
            if not isinstance(args, dict):
                raise ValueError("Tool arguments must be a JSON object")
            result = execute_tool(tc.name, args)
        except TurnInterruptedError:
            raise
        except Exception as exc:
            check_execution_active()
            result = json.dumps(
                {"error": f"{type(exc).__name__}: {exc}", "tool": tc.name},
                ensure_ascii=False,
            )
        finish_tool(tc, result)
        return result

    if isinstance(client, NativeAgentClient):
        completion = client.run_agent(messages, tools=tool_schemas, execute_tool=execute,
                                      on_tool_interrupted=finish_tool)
        if completion.incomplete_reason:
            return json.dumps({
                "error": completion.incomplete_reason,
                "incomplete_reason": completion.incomplete_reason,
                "report_markdown": completion.content or "",
                "warnings": [completion.incomplete_reason],
            }, ensure_ascii=False)
        return completion.content or ""

    for _round in range(max_rounds):
        try:
            is_last = (_round == max_rounds - 1)
            if final_schema is not None and is_last:
                receipts = [{"tool": msg.name, "result": msg.content} for msg in messages if msg.role == "tool"]
                final_request = ChatMessage(
                    role="user",
                    content="取证阶段已结束。使用下方回执，直接按约定 JSON 返回完整结果。"
                    "逐只覆盖候选；无法判断时给出带证据缺口的观望评级。\n"
                    + json.dumps(receipts, ensure_ascii=False),
                )
                # The final call has no tool definitions. Send prior tool
                # returns as plain evidence so templates cannot resume a tool round.
                final_messages = [msg for msg in messages if msg.role in {"system", "user"}] + [final_request]
                with llm_response_contract(max_tokens=8192, response_schema=final_schema, precise=True):
                    try:
                        completion = client.complete(final_messages)
                    except LLMIncompleteResponseError:
                        if not is_lmstudio_qwen(getattr(client, "name", ""), getattr(client, "model", "")):
                            raise
                        check_execution_active()
                        # The structured recovery can only use the receipts already collected.
                        with llm_maintenance_mode(max_tokens=8192, response_schema=final_schema):
                            completion = client.complete(final_messages)
            else:
                with llm_tool_choice("none" if is_last else None):
                    completion = client.complete(messages, tools=tool_schemas)
        except TurnInterruptedError:
            raise
        except Exception as exc:
            check_execution_active()
            return json.dumps(
                {"error": f"LLM call failed: {type(exc).__name__}: {exc}"},
                ensure_ascii=False,
            )
        if completion.tool_calls and not is_last:
            assistant_tool_calls = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": tc.arguments},
                }
                for tc in completion.tool_calls
            ]
            messages.append(
                ChatMessage(
                    role="assistant",
                    content=completion.content or "",
                    tool_calls=assistant_tool_calls,
                    reasoning_content=getattr(completion, "reasoning_content", "") or "",
                )
            )
            for tc in completion.tool_calls:
                result = execute(tc)
                messages.append(
                    ChatMessage(
                        role="tool",
                        content=result,
                        tool_call_id=tc.id,
                        name=tc.name,
                    )
                )
            continue

        text = (completion.content or "").strip()
        if final_schema is not None and completion.incomplete_reason:
            return json.dumps({"incomplete_reason": completion.incomplete_reason}, ensure_ascii=False)
        if final_schema is not None and is_last and text and not completion.tool_calls:
            from trade_compass_agent.runtime.schema_validator import validate_schema

            try:
                validate_schema(json.loads(text), final_schema)
            except ValueError as exc:
                return json.dumps({"incomplete_reason": f"候选复核最终评级不符合输出约定：{exc}"},
                                  ensure_ascii=False)
            return text
        if text and not (final_schema is not None and is_last):
            return text

    if final_schema is not None:
        return json.dumps({"incomplete_reason": "候选复核达到轮次上限，未形成最终评级"}, ensure_ascii=False)
    return "已达到嵌套工具轮次上限，请根据已获取数据给出简要结论。"
