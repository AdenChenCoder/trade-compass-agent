from __future__ import annotations

import json
import time
from collections.abc import Callable
from itertools import count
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
from trade_compass_agent.runtime.exceptions import (
    LLMIncompleteResponseError, ModelRateLimited, TruncatedToolCallError, TurnInterruptedError,
)


def run_react_loop(
    *,
    client: ChatClient,
    messages: list[ChatMessage],
    tool_schemas: list[dict[str, Any]],
    execute_tool: Callable[[str, dict[str, Any]], str],
    max_rounds: int | None = 6,
    idle_timeout: float | None = None,
    on_tool_event: Callable[[str, dict[str, Any]], None] | None = None,
    final_schema: dict[str, Any] | None = None,
    delivery_schema: dict[str, Any] | None = None,
) -> str:
    from trade_compass_agent.llm.native import NativeAgentClient

    tool_started: dict[str, tuple[str, float]] = {}
    delivery = delivery_schema["function"] if delivery_schema is not None else None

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
            if delivery is not None and tc.name == delivery["name"]:
                result = json.dumps({"error": "请单独调用报告交付工具并填写完整参数"}, ensure_ascii=False)
            else:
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
        if delivery is not None:
            check_execution_active()
        completion = client.run_agent(messages, tools=tool_schemas, execute_tool=execute,
                                      on_tool_interrupted=finish_tool)
        if delivery is not None:
            check_execution_active()
        if completion.incomplete_reason:
            return json.dumps({
                "error": completion.incomplete_reason,
                "incomplete_reason": completion.incomplete_reason,
                "report_markdown": completion.content or "",
                "warnings": [completion.incomplete_reason],
            }, ensure_ascii=False)
        return completion.content or ""

    if delivery_schema is not None:
        tool_schemas = [*tool_schemas, delivery_schema]
    from trade_compass_agent.runtime.turn_health import ToolProgress

    progress = ToolProgress(idle_timeout) if idle_timeout is not None and max_rounds is None else None
    saved_draft = ""
    retried_truncated_batch = False
    for round_index in count() if max_rounds is None else range(max_rounds):
        if delivery is not None:
            check_execution_active()
        if progress and progress.stalled():
            return json.dumps({"incomplete_reason": "持续查询未取得新结果", "report_markdown": saved_draft},
                              ensure_ascii=False)
        try:
            is_last = max_rounds is not None and round_index == max_rounds - 1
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
                offered_tools = [delivery_schema] if saved_draft else tool_schemas
                with llm_tool_choice("none" if is_last and not saved_draft else None):
                    completion = client.complete(messages, tools=offered_tools)
        except TurnInterruptedError:
            raise
        except Exception as exc:
            check_execution_active()
            if delivery is not None:
                if isinstance(exc, ModelRateLimited):
                    raise
                if isinstance(exc, TruncatedToolCallError):
                    if not retried_truncated_batch and not is_last and not saved_draft:
                        retried_truncated_batch = True
                        continue
                    return json.dumps({"incomplete_reason": "子任务的工具请求输出不完整，已有取证回执已保留",
                                       "report_markdown": saved_draft}, ensure_ascii=False)
                return json.dumps({"incomplete_reason": f"子任务模型调用失败：{type(exc).__name__}",
                                   "report_markdown": saved_draft}, ensure_ascii=False)
            return json.dumps(
                {"error": f"LLM call failed: {type(exc).__name__}: {exc}"},
                ensure_ascii=False,
            )
        if delivery is not None:
            check_execution_active()
            if reason := getattr(completion, "incomplete_reason", None):
                return json.dumps({"incomplete_reason": reason, "report_markdown": saved_draft or completion.content or ""},
                                  ensure_ascii=False)
            from trade_compass_agent.runtime.schema_validator import validate_schema

            text = (completion.content or "").strip()
            args = None
            if len(completion.tool_calls) == 1 and completion.tool_calls[0].name == delivery["name"]:
                args = completion.tool_calls[0].arguments
            elif not completion.tool_calls:
                args = text
            if args:
                try:
                    report = json.loads(args)
                    validate_schema(report, delivery["parameters"])
                except (TypeError, ValueError):
                    pass
                else:
                    return json.dumps(report, ensure_ascii=False)
            if saved_draft:
                return saved_draft
            if text and not completion.tool_calls and not is_last:
                saved_draft = text
                messages.extend([
                    ChatMessage(role="assistant", content=saved_draft,
                                reasoning_content=getattr(completion, "reasoning_content", "") or ""),
                    ChatMessage(role="user", content=(
                        "请用 submit_subagent_result 提交上一条正文，并明确本子任务是否有阻碍结论的证据缺项。"
                        "保留正文、证据范围与缺项。只补交结果，无需重新读取资料。"
                    )),
                ])
                continue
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
                if progress:
                    progress.observe(tc.name, tc.arguments, result)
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

    if delivery is not None:
        return json.dumps({"incomplete_reason": "子任务尚未形成最终报告"}, ensure_ascii=False)
    if final_schema is not None:
        return json.dumps({"incomplete_reason": "候选复核达到轮次上限，未形成最终评级"}, ensure_ascii=False)
    return "已达到嵌套工具轮次上限，请根据已获取数据给出简要结论。"
