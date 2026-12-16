from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from itertools import count
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING
from uuid import uuid4

from trade_compass_agent.config import AppConfig, load_app_config
from trade_compass_agent.runtime.exceptions import AttachmentInputError, AgentTurnError, LLMIncompleteResponseError, LLMOutputLimitError, TruncatedToolCallError, TurnInterruptedError
from trade_compass_agent.runtime.activity_events import (
    build_tool_end_payload,
    build_tool_start_payload,
    parse_tool_arguments,
)
from trade_compass_agent.llm.providers import (
    ChatMessage, LLMExecutionCancelled, create_chat_client, is_lmstudio_qwen, llm_tool_choice,
)
from trade_compass_agent.llm.usage import llm_usage_context
from trade_compass_agent.runtime.bootstrap import build_stable_system_prompt
from trade_compass_agent.runtime.context import SESSION_STATE_NAME, ContextBuilder, _sanitize_tool_calls, paper_order_key
from trade_compass_agent.runtime.compression.budget import TokenBudget
from trade_compass_agent.runtime.compression.summarizer import (
    latest_persisted_summary,
    summarize_middle_turns,
)
from trade_compass_agent.runtime.market_stack import MarketStack
from trade_compass_agent.data.network import run_with_timeout
from trade_compass_agent.runtime.session import SessionMessageRecord, SessionStore
from trade_compass_agent.runtime.session_title import suggest_session_title
from trade_compass_agent.runtime.skills import discover_skills, load_agent_skills_config
from trade_compass_agent.runtime.intake import enrich_user_message, parse_attachments
from trade_compass_agent.runtime.mcp.client import get_mcp_registry
from trade_compass_agent.runtime.tools.registry import PARALLEL_SAFE_TOOLS, ToolRegistry
from trade_compass_agent.runtime.types import TurnEvent, TurnResponse, TurnSection
from trade_compass_agent.runtime.turn_health import TurnHealth, current_turn_health
from trade_compass_agent.runtime.background_review import ReviewNudgeTracker, spawn_background_review, is_committed_mutation, resume_background_reviews
from trade_compass_agent.memory.memory_store import MemoryStore
from trade_compass_agent.memory.skill_store import SkillStore
from trade_compass_agent.memory.observation_store import ObservationStore
from trade_compass_agent.memory.capture_hooks import should_capture, extract_summary
from trade_compass_agent.memory.session_summary_store import SessionSummaryStore
from trade_compass_agent.memory.consolidation import ConsolidationWorker, shared_consolidation_worker


import logging
import re

if TYPE_CHECKING:
    from trade_compass_agent.runtime.review_period import ReviewPeriod

logger = logging.getLogger(__name__)

_MAX_PARALLEL_WORKERS = 6
_PARALLEL_TOOL_TIMEOUT_SECONDS = 15.0
_BATCH_TOOL_TIMEOUT_SECONDS = 60.0
_SEARCH_TOOL_TIMEOUT_SECONDS = 40.0
_PREPARE_REPLY = "prepare_chat_reply"
_PREPARE_REPLY_SCHEMA = {"type": "function", "function": {
    "name": _PREPARE_REPLY,
    "description": "仅在已收集足够依据、不再需要调用其他工具时，单独调用此工具，下一步会直接书写最终答复。"
                   "本轮工具返回的图表会随最终答复一并交付。不要在同一轮附带答复正文。",
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
}}
_CHART_OPTION = {
    "get_bars": {
        "type": "boolean", "default": False,
        "description": "是否把此调用返回的该标的、该周期的 K 线图附在最终答复中。"
                       "用户要求附图时，对要展示的每组标的和周期传 true。仅用于分析时省略。",
    },
    "kline_forecast": {
        "type": "boolean", "default": True,
        "description": "是否把本次预测图附在最终答复中。用户要求只给文字或不要图时传 false。",
    },
}
_CHART_REPLY_INSTRUCTION = (
    "已请求的图表由工具结果随最终答复附上。正文用文字解释结果和限制，"
    "不要在正文中生成 Markdown 或 HTML 图片，也不要编码或输出图像字节。"
)
_BATCH_REPORT_GUIDANCE = (
    "批量回执中的证券是取数范围。按原任务选择报告对象和指定的对照对象，保留各自代码。"
    "简称只用任务或回执明确提供的内容。若某个标的只有代码，就只写代码并省略该标的的简称。"
    "若已足够作答，只交付要求的结果、相关依据和必要缺口。"
    "引用本次批量行情用 [batch_get_bars]。除非任务明确要求，不另附查询说明、取数代码列表或区间。"
    "最后按原约定单独写完整的 <task-report-status>...</task-report-status> 状态行。"
)
_REPLY_INSTRUCTION = (
    "资料收集完成。直接用已有工具结果和原任务要求撰写发给用户的最终答复。"
    "如有缺口请如实说明。此阶段没有可用工具，也不要在正文里写出工具调用。"
    + _CHART_REPLY_INSTRUCTION
)

TOOL_ROUND_LIMIT_MESSAGE = "已达到分析轮次上限，基于已获取数据总结如下：请查看上方工具输出。"

_DSML_BLOCK_RE = re.compile(
    r"<[｜|]{2}DSML[｜|]{2}tool_calls>.*?</[｜|]{2}DSML[｜|]{2}tool_calls>",
    re.DOTALL,
)
_DSML_CALL_RE = re.compile(
    r'<[｜|]{2}DSML[｜|]{2}invoke\s+name="([^"]+)">'
    r'(.*?)'
    r'</[｜|]{2}DSML[｜|]{2}invoke>',
    re.DOTALL,
)
_DSML_PARAM_RE = re.compile(
    r'<[｜|]{2}DSML[｜|]{2}parameter\s+name="([^"]+)"[^>]*>'
    r'(.*?)'
    r'<[｜|]{2}DSML[｜|]{2}parameter>',
    re.DOTALL,
)


def _parse_dsml_tool_calls(text: str) -> tuple[str, list]:
    """Extract DSML-formatted tool calls from text and return cleaned text + ToolCalls.

    DeepSeek sometimes emits its internal tool call tokens as raw text.
    This function attempts to parse them into structured ToolCall objects
    and strips the DSML blocks from the text.
    """
    from trade_compass_agent.llm.providers import ToolCall

    blocks = list(_DSML_BLOCK_RE.finditer(text))
    if not blocks:
        return text, []

    calls = []
    for block in blocks:
        for m in _DSML_CALL_RE.finditer(block.group()):
            fn_name = m.group(1)
            body = m.group(2)
            args = {}
            for pm in _DSML_PARAM_RE.finditer(body):
                args[pm.group(1)] = pm.group(2).strip()
            call_id = f"dsml_{fn_name}_{len(calls)}"
            calls.append(ToolCall(id=call_id, name=fn_name, arguments=json.dumps(args, ensure_ascii=False)))

    cleaned = _DSML_BLOCK_RE.sub("", text).strip()
    if calls:
        logger.info("Parsed %d DSML tool call(s) from content: %s", len(calls), [c.name for c in calls])
    return cleaned, calls


def _bind_order_identity(call):
    if call.name != "place_paper_trade":
        return call
    try:
        arguments = json.loads(call.arguments)
    except (TypeError, ValueError):
        return call
    if not isinstance(arguments, dict) or arguments.get("trade_id"):
        return call
    arguments["trade_id"] = uuid4().hex[:16]
    return replace(call, arguments=json.dumps(arguments, ensure_ascii=False))


def _recover_pending_order_receipts(config, store, session) -> None:
    """Reconcile open order intents even if a prior lookup could not read the ledger."""
    from trade_compass_agent.runtime.tools.portfolio import revoke_and_reconcile_paper_trade

    receipt_unconfirmed: dict[tuple[str, str], bool | None] = {}
    current_orders: dict[str, tuple[str, str]] = {}
    for message in session.messages:
        if message.role == "user" and message.name != SESSION_STATE_NAME:
            current_orders.clear()
        for call in message.tool_calls:
            if key := paper_order_key(call):
                receipt_unconfirmed.setdefault(key, None)
                current_orders[key[0]] = key
        if message.role == "tool" and message.name == "place_paper_trade" and message.tool_call_id:
            try:
                result = json.loads(message.content)
            except (TypeError, ValueError):
                continue
            if not isinstance(result, dict):
                continue
            if trade_id := result.get("trade_id"):
                key = (message.tool_call_id, str(trade_id))
            else:
                key = current_orders.get(message.tool_call_id)
            if key is not None and key in receipt_unconfirmed and receipt_unconfirmed[key] is not False:
                receipt_unconfirmed[key] = result.get("execution_unconfirmed") is True
    for (call_id, trade_id), unconfirmed in receipt_unconfirmed.items():
        if unconfirmed is False:
            continue
        receipt = revoke_and_reconcile_paper_trade(
            config.data_dir, config.trading_costs, trade_id, sync_projections=False, blocking=False,
        )
        if unconfirmed and not receipt:
            continue
        result = json.loads(receipt) if receipt else {
            "error": "未能核实先前订单的结果，请核对原记录。", "execution_unconfirmed": True, "trade_id": trade_id,
        }
        store.append(session, SessionMessageRecord(role="tool", name="place_paper_trade", tool_call_id=call_id,
            content=json.dumps({**result, "historical": True}, ensure_ascii=False), timestamp=datetime.now()))


def _execute_tool_calls(
    tool_calls,
    tools: ToolRegistry,
    is_cancelled: Callable[[], bool] | None,
    prior_tool_results=(),
    reference_date=None,
    memory_report=None,
    *,
    on_start=None,
    on_result=None,
) -> dict[str, str]:
    """Execute tool calls with selective parallelism.

    Tier A (PARALLEL_SAFE_TOOLS) run concurrently via a thread pool.
    All other tools run sequentially in their original order, after
    the parallel batch completes.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from contextvars import copy_context

    results: dict[str, str] = {}

    parallel = [(i, tc) for i, tc in enumerate(tool_calls) if tc.name in PARALLEL_SAFE_TOOLS]
    sequential = [(i, tc) for i, tc in enumerate(tool_calls) if tc.name not in PARALLEL_SAFE_TOOLS]

    def start(tc):
        started = time.monotonic()
        if on_start is not None:
            on_start(tc)
        return started

    def finish(tc, started, result):
        if on_result is not None:
            on_result(tc, started, result)
        return result

    def _run_parallel(tc):
        started = start(tc)
        try:
            result = run_with_timeout(
                lambda: tools.execute(tc.name, tc.arguments),
                timeout=_SEARCH_TOOL_TIMEOUT_SECONDS if tc.name in {"web_search", "search_x", "search_x_kol"} else _PARALLEL_TOOL_TIMEOUT_SECONDS,
                description=f"tool:{tc.name}", is_cancelled=is_cancelled,
            )
        except TimeoutError as exc:
            # The wait wrapper also stops waiting on cooperative cancellation.
            # Without a result, there is no timeout receipt to publish.
            if is_cancelled and is_cancelled():
                raise TurnInterruptedError() from exc
            result = json.dumps({"error": str(exc), "timed_out": True}, ensure_ascii=False)
        return tc.id, finish(tc, started, result)

    if len(parallel) > 1:
        workers = min(_MAX_PARALLEL_WORKERS, len(parallel))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tool_par") as pool:
            futures = {pool.submit(copy_context().run, _run_parallel, tc): tc for _, tc in parallel}
            for future in as_completed(futures):
                if is_cancelled and is_cancelled():
                    pool.shutdown(wait=False, cancel_futures=True)
                    break
                tc_id, result = future.result()
                results[tc_id] = result
    else:
        for _, tc in parallel:
            if is_cancelled and is_cancelled():
                break
            tc_id, result = _run_parallel(tc)
            results[tc_id] = result

    for _, tc in sequential:
        if is_cancelled and is_cancelled():
            break
        started = start(tc)
        execution_arguments = tc.arguments
        memory_verification = None
        if tc.name == "write_memory" and memory_report is not None:
            try:
                arguments = json.loads(tc.arguments) if isinstance(tc.arguments, str) else dict(tc.arguments)
            except (ValueError, TypeError):
                arguments = {}
            if not isinstance(arguments, dict) or not isinstance(arguments.get("content"), str) or not arguments["content"].strip():
                results[tc.id] = json.dumps({"error": "笔记内容必须为非空文本，未保存"}, ensure_ascii=False)
                finish(tc, started, results[tc.id])
                continue
            evidence = [*prior_tool_results, *((call.name, results[call.id]) for call in tool_calls if call.id in results)]
            if getattr(memory_report, "_accepts_scope", False):
                publication = memory_report(
                    arguments["content"], evidence, scope=str(arguments.get("scope", ""))
                )
            else:
                publication = memory_report(arguments["content"], evidence)
            memory_verification = publication.verification
            if memory_verification["status"] != "complete":
                results[tc.id] = json.dumps({"error": "记忆尚未通过核验，未保存", "fact_check_failed": True,
                    "scope": arguments.get("scope", ""), "verification": memory_verification,
                    "issues": [row["message"] for row in memory_verification["findings"]]}, ensure_ascii=False)
                finish(tc, started, results[tc.id])
                continue
            execution_arguments = json.dumps({**arguments, "content": publication.text}, ensure_ascii=False)
        elif tc.name == "write_memory":
            from trade_compass_agent.runtime.report_quality import report_issues
            try:
                arguments = json.loads(tc.arguments) if isinstance(tc.arguments, str) else tc.arguments
                content = arguments.get("content", "") if isinstance(arguments, dict) else ""
                evidence = [*prior_tool_results, *((call.name, results[call.id]) for call in tool_calls if call.id in results)]
                issues = report_issues(content, evidence, reference_date=reference_date) if isinstance(content, str) else []
            except (ValueError, TypeError):
                issues = []  # Normal tool argument validation owns malformed arguments.
            if issues:
                results[tc.id] = json.dumps({"error": "记忆内容与本轮事实不一致，未保存；请修正后再提交",
                    "scope": arguments.get("scope", ""), "fact_check_failed": True, "issues": issues}, ensure_ascii=False)
                finish(tc, started, results[tc.id])
                continue
        if tc.name in {"batch_get_bars", "batch_get_fundamentals", "batch_search_news"}:
            try:
                results[tc.id] = run_with_timeout(
                    lambda tc=tc: tools.execute(tc.name, tc.arguments),
                    _BATCH_TOOL_TIMEOUT_SECONDS, f"tool:{tc.name}", is_cancelled=is_cancelled,
                )
            except TimeoutError as exc:
                if is_cancelled and is_cancelled():
                    raise TurnInterruptedError() from exc
                results[tc.id] = json.dumps({"error": str(exc), "timed_out": True}, ensure_ascii=False)
        else:
            results[tc.id] = tools.execute(tc.name, execution_arguments)
            if memory_verification:
                try:
                    receipt = json.loads(results[tc.id])
                    if isinstance(receipt, dict):
                        results[tc.id] = json.dumps({**receipt, "verification": memory_verification}, ensure_ascii=False)
                except (ValueError, TypeError):
                    pass
        finish(tc, started, results[tc.id])

    for tc in tool_calls:
        if tc.id not in results:
            results[tc.id] = json.dumps({"error": "cancelled"}, ensure_ascii=False)

    return results


@dataclass
class AgentLoop:
    config: AppConfig
    stack: MarketStack
    session_store: SessionStore
    on_event: Callable[[TurnEvent], None] | None = None
    activity_snapshot: Callable[[str, bool], dict | None] | None = field(default=None, kw_only=True)
    memory_actor: str = "agent"
    skill_actor: str = "agent"
    report_date: str | None = None
    planning_reference_date: str | None = None
    initial_portfolio: dict | None = None
    verify_report_grounding: bool = False
    output_issues: Callable[[str], list[str]] | None = None
    structured_result: str | None = field(default=None, init=False)
    capture_task_report_completion: bool = False
    report_task: str | None = None
    initial_tool_messages: list[ChatMessage] = field(default_factory=list)
    initial_evidence: list[tuple[str, str]] = field(default_factory=list)
    initial_findings: list[dict] = field(default_factory=list)
    report_run_id: str = ""
    report_appendix: str = ""
    review_period: ReviewPeriod | None = None
    bot_context: object | None = None
    _tools: ToolRegistry = field(init=False)
    _event_seq: int = field(init=False, default=0)
    _nudge: ReviewNudgeTracker = field(init=False)
    _memory_store: MemoryStore = field(init=False)
    _skill_store: SkillStore = field(init=False)
    _obs_store: ObservationStore = field(init=False)
    _session_summaries: SessionSummaryStore = field(init=False)
    _consolidation: ConsolidationWorker = field(init=False)

    def __post_init__(self) -> None:
        mcp = get_mcp_registry()
        memory_root = self.bot_context.private_memory_root if self.bot_context else self.config.memory_dir
        private_data = self.bot_context.private_data_root if self.bot_context else self.config.data_dir
        self._skill_store = SkillStore(memory_root / "skills")
        from trade_compass_agent.memory.write_gate import SemanticWriteGate
        self._write_gate = SemanticWriteGate(skill_store=self._skill_store)
        self._memory_store = MemoryStore(
            memory_root,
            write_gate=self._write_gate,
            min_inject_confidence=self.config.memory.governance.min_inject_confidence,
        )
        self._obs_store = ObservationStore(private_data / "observations.db")
        self._session_summaries = SessionSummaryStore(private_data / "sessions.db")

        def _consolidation_llm(system_prompt: str, user_content: str) -> str:
            from trade_compass_agent.llm.providers import llm_maintenance_mode

            with llm_usage_context(job_id="memory-consolidation"), llm_maintenance_mode():
                client = create_chat_client(self.config)
                msgs = [
                    ChatMessage(role="system", content=system_prompt),
                    ChatMessage(role="user", content=user_content),
                ]
                return client.complete(msgs).content or ""

        self._consolidation = shared_consolidation_worker(
            obs_store=self._obs_store,
            session_store=self._session_summaries,
            memory_store=self._memory_store,
            llm_call=_consolidation_llm,
        )
        self._tools = ToolRegistry(
            self.stack,
            on_event=self.on_event,
            mcp_registry=mcp,
            memory_store=self._memory_store,
            skill_store=self._skill_store,
            session_summary_store=self._session_summaries,
            observation_store=self._obs_store,
            memory_actor=self.memory_actor,
            skill_actor=self.skill_actor,
            bot_context=self.bot_context,
        )
        self._event_seq = 0
        self._event_lock = threading.Lock()
        self._nudge = ReviewNudgeTracker()

    @classmethod
    def from_config(cls, config: AppConfig | None = None, **kwargs) -> AgentLoop:
        app_config = config or load_app_config()
        return cls(
            config=app_config,
            stack=MarketStack.from_config(app_config),
            session_store=SessionStore(app_config.data_dir / "agent_sessions"),
            **kwargs,
        )

    def _emit(self, event: str, data: dict) -> None:
        if not self.on_event:
            return
        with self._event_lock:
            self._event_seq += 1
            self.on_event(
                TurnEvent(
                    event=event,
                    data=data,
                    id=f"evt-{self._event_seq}",
                )
            )

    def _maybe_background_review(self, messages: list, *, source_session_id="", source_turn_id="") -> None:
        """Check nudge thresholds and spawn background review if needed."""
        if self.bot_context or self.memory_actor == "background_review":
            return
        if not self.config.allow_external_llm_memory:
            return
        resume_background_reviews(self.config)
        review_memory, review_skills = self._nudge.should_review()
        maintenance_due = self._memory_store.review_due()
        if not review_memory and not review_skills and not maintenance_due:
            return

        def llm_call(system_prompt: str, msgs: list) -> str:
            client = create_chat_client(self.config)
            chat_msgs = [ChatMessage(role="system", content=system_prompt)]
            for m in msgs[-10:]:
                if isinstance(m, ChatMessage):
                    chat_msgs.append(m)
                elif isinstance(m, dict):
                    chat_msgs.append(ChatMessage(role=m.get("role", "user"), content=m.get("content", "")))
            completion = client.complete(chat_msgs)
            return completion.content or ""

        def memory_write(action, content, target):
            from trade_compass_agent.runtime.tools.self_improve import tool_memory_write
            return tool_memory_write(
                self._memory_store,
                action,
                content,
                target,
                actor="background_review",
                governance=self.config.memory.governance,
            )

        def skill_manage(action, kwargs):
            from trade_compass_agent.runtime.tools.self_improve import tool_skill_manage
            kwargs.pop("actor", None)
            return tool_skill_manage(self._skill_store, action, actor="background_review", **kwargs)

        # Keep this turn's original user request and final decision plus actual tool
        # receipts. Full source transcript remains addressable by session/turn ID.
        start = max((i for i, m in enumerate(messages) if getattr(m, "role", "") == "user"), default=0)
        snapshot = [{"role": getattr(m, "role", "user"), "content": getattr(m, "content", "") or "",
                     "name": getattr(m, "name", None), "tool_call_id": getattr(m, "tool_call_id", None),
                     "tool_calls": getattr(m, "tool_calls", [])}
                    for m in messages[start:]]

        if maintenance_due:
            review_snapshot = self._memory_store.background_review_snapshot()
            spawn_background_review(
                messages_snapshot=snapshot,
                review_memory=True,
                review_skills=False,
                llm_call=llm_call,
                memory_write=memory_write,
                skill_manage=skill_manage,
                memory_store=self._memory_store,
                config=self.config, source_session_id=source_session_id, source_turn_id=source_turn_id,
                maintenance_fingerprint=review_snapshot["fingerprint"],
                maintenance_entry_ids=review_snapshot["entry_ids"],
                maintenance_snapshot=review_snapshot,
            )
        if review_memory or review_skills:
            spawn_background_review(
                messages_snapshot=snapshot,
                review_memory=review_memory,
                review_skills=review_skills,
                llm_call=llm_call,
                memory_write=memory_write,
                skill_manage=skill_manage,
                memory_store=self._memory_store,
                config=self.config, source_session_id=source_session_id, source_turn_id=source_turn_id,
            )
            # The durable request owns retries, even when this AgentLoop exits.
            self._nudge.reset_after_review(review_memory, review_skills)

    def _update_session_summary(
        self,
        session,
        tool_calls_log: list[tuple[str, str]],
        final_text: str,
    ) -> None:
        """Update episodic session summary (lightweight, no LLM call)."""
        import re as _re

        tools_used = list(dict.fromkeys(t[0] for t in tool_calls_log))
        # Extract stock symbols (6-digit codes)
        all_text = final_text + " ".join(r for _, r in tool_calls_log[:10])
        symbols = list(dict.fromkeys(_re.findall(r"\b[036]\d{5}\b", all_text)))[:20]
        turn_count = sum(1 for m in session.messages if m.role == "user" and m.name != SESSION_STATE_NAME)
        preview = final_text[:300] if final_text else ""

        self._session_summaries.upsert(
            session_id=session.session_id,
            summary=preview,
            title=session.title,
            turn_count=turn_count,
            tools_used=tools_used,
            symbols=symbols,
            started_at=session.created_at.isoformat() if session.created_at else None,
        )

    def run_turn(
        self,
        message: str,
        *,
        session_id: str | None = None,
        attachments: list[dict] | None = None,
        turn_id: str | None = None,
        resume_output: bool = False,
        is_cancelled: Callable[[], bool] | None = None,
        report_task: str | None = None,
        fresh_context: bool = False,
    ) -> TurnResponse:
        from trade_compass_agent.llm.native_session import native_session_guard
        from trade_compass_agent.runtime.tool_dispatch_guard import tool_dispatch_scope
        from trade_compass_agent.llm.providers import _request_cancelled, llm_request_deadline

        if session_id:
            from trade_compass_agent.bots.ownership import bot_sessions
            bot_id = bot_sessions(self.config.data_dir).get(session_id)
            if bot_id and (self.bot_context is None or self.bot_context.claim["bot"]["id"] != bot_id or self.bot_context.claim["session_id"] != session_id):
                raise AgentTurnError("请从对应 Bot 的对话入口继续，保留它的工作范围和历史。", status_code=409)
        resolved_session = self.session_store.get_or_create(session_id)
        health = TurnHealth(self.config.data_dir, turn_id=turn_id or uuid4().hex,
                            session_id=resolved_session.session_id, provider=self.config.llm.provider,
                            model=self.config.llm.model, idle=self.config.llm.timeout)
        parent_cancelled = _request_cancelled.get()

        def cancelled() -> bool:
            return health.cancelled() or bool((is_cancelled and is_cancelled())
                                              or (parent_cancelled and parent_cancelled()))

        with native_session_guard(self.config.data_dir, resolved_session.session_id), health.observe(), \
                llm_request_deadline(None, is_cancelled=cancelled), \
                tool_dispatch_scope(), llm_usage_context(session_id=resolved_session.session_id):
            self._nudge.bind_session(self.config.data_dir, resolved_session.session_id)
            return self._run_turn(
                message,
                session_id=resolved_session.session_id,
                attachments=attachments,
                turn_id=turn_id, resume_output=resume_output,
                is_cancelled=cancelled,
                report_task=report_task,
                fresh_context=fresh_context,
            )

    def _run_turn(
        self,
        message: str,
        *,
        session_id: str | None = None,
        attachments: list[dict] | None = None,
        turn_id: str | None = None,
        resume_output: bool = False,
        is_cancelled: Callable[[], bool] | None = None,
        report_task: str | None = None,
        fresh_context: bool = False,
    ) -> TurnResponse:
        from trade_compass_agent.llm.native import NativeAgentClient

        def _check_cancelled() -> None:
            if is_cancelled and is_cancelled():
                raise TurnInterruptedError(final_text)

        health = current_turn_health()
        client = create_chat_client(self.config)
        self._nudge.reset_turn_flags()
        skills_cfg = load_agent_skills_config()
        if self.bot_context:
            from trade_compass_agent.runtime.skills import AgentSkillsConfig
            skills_cfg = AgentSkillsConfig(enabled_skills=frozenset({"bot-notes-research"}) if self.bot_context.claim["purpose"] == "work" else frozenset())
        skills = discover_skills(memory_dir=self.bot_context.private_memory_root if self.bot_context else self.config.memory_dir, skills_config=skills_cfg)
        from trade_compass_agent.portfolio.trading_policy import AutonomousTradingStore
        from trade_compass_agent.runtime.bootstrap import build_trading_policy

        autonomous_trading_enabled = AutonomousTradingStore(self.config.data_dir).read()
        replay = self.review_period is not None and self.review_period.replay_sources is not None
        trading_policy = ("本轮仅分析原运行已保存的模拟交易资料。此次重跑的环境状态不提供任何原期授权、委托或资金事实。"
                          if replay else build_trading_policy(autonomous_trading_enabled,
                                                             interactive=self.memory_actor == "agent"))
        session = self.session_store.get_or_create(session_id)
        _recover_pending_order_receipts(self.config, self.session_store, session)
        if self.bot_context:
            frozen_system = self.bot_context.coordination_system(self.config)
            tool_schemas = self._tools.schemas
            trading_policy = "本 Bot 仅有研究权限，不具备交易授权。"
        else:
            frozen_system, tool_schemas = self.session_store.frozen_prompt_prefix(
                session.session_id,
                system=build_stable_system_prompt(),
                tools=self._tools.schemas,
            )
        if self.memory_actor == "scheduler":
            # Existing sessions may have frozen the older tool description.
            tool_schemas = [
                {**schema, "function": {**schema["function"], "description": (
                    "定时任务笔记：计划、复盘和行情观察写入 market-notes。"
                    "trade-log 仅归档本轮已确认的模拟成交，正文由程序根据回执生成，"
                    "content 传入归档请求即可。无成交请勿请求归档。"
                )}} if schema.get("function", {}).get("name") == "write_memory" else schema
                for schema in tool_schemas
            ]
        context = ContextBuilder(
            memory_dir=self.config.memory_dir,
            skills=skills,
            skills_config=skills_cfg,
            memory_store=self._memory_store,
            rules_enabled=self.config.rules.enabled,
            rules_char_limit=self.config.rules.char_limit,
            compression_config=self.config.context_compression,
            trading_policy=trading_policy,
            frozen_system=frozen_system,
            scoped_memory_dir=self.bot_context.private_memory_root if self.bot_context else None,
        )
        context_start = len(session.messages)
        report_run_id = self.report_run_id or uuid4().hex
        from trade_compass_agent.llm.native_session import NativeConversation
        native_conversation = None
        buffer_report = session.session_id.startswith("scheduler-") or self.verify_report_grounding
        show_turn_activity = self.activity_snapshot is not None
        deliver_tool_charts = show_turn_activity and not buffer_report
        streamable_reply = (deliver_tool_charts
                            and is_lmstudio_qwen(getattr(client, "name", ""), getattr(client, "model", "")))
        if deliver_tool_charts:
            # Apply current presentation options to existing conversations too.
            tool_schemas = [_with_reply_chart_option(schema) for schema in tool_schemas]
        if streamable_reply:
            # A turn-local presentation control must not alter the frozen tool registry.
            tool_schemas = [*tool_schemas, _PREPARE_REPLY_SCHEMA]
        if turn_id:
            self._emit(
                "turn_started",
                {"turn_id": turn_id, "session_id": session.session_id},
            )
        parsed_attachments = parse_attachments(attachments)
        native_images = ([att for att in parsed_attachments if att.type == "image"]
                         if isinstance(client, NativeAgentClient) else [])
        enriched = enrich_user_message(
            message,
            [att for att in parsed_attachments if att not in native_images],
            config=self.config,
            memory_dir=self.config.memory_dir,
        )
        if native_images:
            enriched += "\n\n" + "\n".join(f"[附件·图片 {i + 1}]" for i in range(len(native_images)))
        # Scheduled executions own their evidence and decisions. Keep the full
        # transcript for readers, but do not let a previous run satisfy this one.
        model_history = [] if fresh_context else self.session_store.load_context(session)
        from hashlib import sha256
        from trade_compass_agent.runtime.output_recovery import OutputCheckpoint, TextContinuation

        continuation = TextContinuation()
        receipts = []
        checkpoint = None
        if (turn_id and not report_task and not buffer_report and not self.bot_context and not fresh_context
                and not attachments and not isinstance(client, NativeAgentClient)
                and not self.capture_task_report_completion):
            checkpoint = OutputCheckpoint.scoped(self.config.data_dir, f"{session.session_id}:{turn_id}",
                                                 sha256(enriched.encode()).hexdigest())
        if resume_output:
            latest = next((m for m in reversed(session.messages) if m.displayable
                           and not (m.role == "assistant" and m.tool_calls)), None)
            if (not checkpoint or not latest or latest.role != "user" or latest.turn_id != turn_id
                    or latest.content != enriched or not (prefix := checkpoint.load())):
                raise AgentTurnError("此轮回复已结束或无法继续", status_code=409)
            continuation.text = prefix
            receipts = [m for m in session.messages[session.messages.index(latest)+1:]
                        if m.role == "tool" or (m.role == "assistant" and m.tool_calls)]
            model_history = list(model_history)
            for i, record in enumerate(model_history):
                if record.role == "user" and record.turn_id == turn_id:
                    model_history = model_history[:i]
                    break
        history = [m.to_chat_message() for m in model_history]
        if not isinstance(client, NativeAgentClient):
            # A provider switch must retain access to native-uploaded evidence
            # through the existing vision tools, including text-only backends.
            history = [replace(m, content=m.content + "\n\n" + "\n".join(
                f"[附件·图片保存于 {path}，可使用image_analyze读取]" for path in m.image_paths))
                if m.image_paths else m for m in history]
        self._tools.set_trade_context(
            message, attachments=enriched[len(message.strip()):].strip() if attachments else "",
            previous_reply=next((m.content for m in reversed(history) if m.role == "assistant" and m.content), ""),
        )
        model_request = enriched
        if deliver_tool_charts:
            model_request += "\n\n" + _CHART_REPLY_INSTRUCTION
        answer_request = model_request
        if streamable_reply and not resume_output:
            model_request += ("\n\n[回复方式] 查询现况或最新行情时先取得本轮工具回执，"
                              "历史对话里的数值不能当成本轮结果。资料足够时单独调用 "
                              "prepare_chat_reply。即使这轮无需查询也一样，之后再写给用户的正文。")
        if self.capture_task_report_completion:
            from trade_compass_agent.runtime.report_publication import TASK_REPORT_STATUS_INSTRUCTION
            model_request += TASK_REPORT_STATUS_INSTRUCTION
        messages = context.build_messages(
            history, model_request, session_state=context.current_session_state(),
        )

        messages.extend(m.to_chat_message() for m in receipts)
        messages.extend(self.initial_tool_messages)

        # Phase 0: token budget check — Phase 1 trim (in ContextBuilder) + Phase 2 summarize
        window = getattr(client, "context_window", None)
        reserve = getattr(client, "response_token_limit", 0)
        _budget = TokenBudget(self.config, context_window=window,
                              output_reserve=reserve if type(reserve) is int else 0)
        def compact_context(*, in_turn, request_tools, suffix=()):
            nonlocal messages
            if _budget.enabled:
                inputs = [*messages, *suffix] if suffix else messages
                measured = None
                if str(getattr(client, "name", "")).startswith("lmstudio"):
                    counter = getattr(client, "measure_input_tokens", None)
                    if callable(counter):
                        measured = counter(inputs, tools=request_tools)
                _est_tokens = measured.input_tokens if measured is not None else _budget.estimate(
                    inputs, tools_schemas=request_tools,
                )
                source_counts = dict(zip(map(id, messages), measured.public_message_tokens)) if measured is not None else {}
                source_counter = (lambda item: source_counts[id(item)]) if len(source_counts) == len(messages) else None
                _usage = _budget.usage_pct(_est_tokens)
                if _budget.should_summarize(_est_tokens):
                    logger.info(
                        "context: ~%s tokens (%.0f%% of %s budget) — triggering Phase 2 summarization",
                        f"{_est_tokens:,}", _usage * 100, f"{_budget.context_budget:,}",
                    )
                    self._emit("status", {"text": "🗜️ 上下文过长，生成摘要中…", "phase": "context"})
                    try:
                        def _summarize_llm(sys_prompt: str, user_prompt: str) -> str:
                            msgs = [
                                ChatMessage(role="system", content=sys_prompt),
                                ChatMessage(role="user", content=user_prompt),
                            ]
                            from trade_compass_agent.llm.providers import llm_maintenance_mode
                            with llm_maintenance_mode():
                                return client.complete(msgs).content or ""

                        compressed, _summary_text, summarized, saved = summarize_middle_turns(
                            messages,
                            llm_call=_summarize_llm,
                            protect_recent_count=_budget.protect_recent_count,
                            protect_recent_tokens=_budget.protect_recent_tokens,
                            previous_summary=latest_persisted_summary(messages),
                            message_token_counter=source_counter,
                        )
                        if summarized > 0:
                            compacted_messages = _sanitize_tool_calls(compressed)
                            if not compacted_messages or compacted_messages[-1] != messages[-1]:
                                raise RuntimeError("compacted context lost the current user message")
                            durable_history = [
                                SessionMessageRecord(
                                    role=item.role,
                                    content=item.content or "",
                                    timestamp=datetime.now(),
                                    tool_call_id=item.tool_call_id,
                                    name=item.name,
                                    tool_calls=list(item.tool_calls or []),
                                    image_paths=list(item.image_paths),
                                    reasoning_content=item.reasoning_content,
                                )
                                for item in (compacted_messages[1:] if in_turn else compacted_messages[1:-1])
                            ]
                            archive_path = self.session_store.replace_context(
                                session,
                                durable_history,
                            )
                            messages = compacted_messages
                            _pre_chars = sum(len(m.content or "") for m in messages) + saved
                            _savings_ratio = saved / max(_pre_chars, 1)
                            logger.info(
                                "summarization: %d messages → durable summary, ~%d chars saved "
                                "(%.1f%% reduction, archive=%s)",
                                summarized, saved, _savings_ratio * 100, archive_path,
                            )
                            self._emit(
                                "status",
                                {"text": f"🗜️ 已压缩并保存 {summarized} 条历史消息"},
                            )
                    except TimeoutError:
                        raise
                    except Exception as _sum_err:
                        logger.error("Phase 2 summarization failed: %s", _sum_err)
                elif _budget.is_emergency(_est_tokens):
                    logger.warning(
                        "context: ~%s tokens (%.0f%% of %s budget) — emergency zone",
                        f"{_est_tokens:,}", _usage * 100, f"{_budget.context_budget:,}",
                    )
                elif _budget.should_trim(_est_tokens):
                    logger.debug(
                        "context: ~%s tokens (%.0f%% of %s budget) — trim applied in build_messages",
                        f"{_est_tokens:,}", _usage * 100, f"{_budget.context_budget:,}",
                    )

        user_record = SessionMessageRecord(role="user", content=enriched, timestamp=datetime.now(),
                                           turn_id=turn_id if checkpoint else None,
                                           autonomous_trading_enabled=autonomous_trading_enabled)

        sections: list[TurnSection] = []
        final_text = ""
        final_reasoning = ""
        published_response = None
        max_rounds = None if self.bot_context else self.config.agent.max_tool_rounds
        incomplete_reason = ""
        tool_calls_log: list[tuple[str, str]] = [(m.name, m.content) for m in receipts if m.role == "tool"]
        write_reply = False

        def record_tool_effects(name: str, arguments: str, result: str) -> None:
            nonlocal incomplete_reason
            try:
                payload = json.loads(result)
                candidates = [payload]
                if name in {"dispatch_specialists", "dispatch_subagents"} and isinstance(payload, dict):
                    for item in payload.get("results", []):
                        try:
                            candidates.append(json.loads(item.get("output", "")))
                        except (ValueError, TypeError, AttributeError):
                            continue
                for candidate in candidates:
                    if isinstance(candidate, dict) and candidate.get("incomplete_reason"):
                        incomplete_reason = str(candidate["incomplete_reason"])
            except (ValueError, TypeError):
                pass
            self._nudge.on_tool_iteration()
            if should_capture(name, result):
                summary = extract_summary(name, result)
                from trade_compass_agent.memory.observation_store import estimate_importance, extract_concepts
                self._obs_store.append(
                    session_id=session.session_id,
                    tool_name=name,
                    summary=summary,
                    raw_preview=result[:2000],
                    importance=estimate_importance(name, summary),
                    concepts=extract_concepts(summary),
                )
            if name == "write_knowledge" and is_committed_mutation(name, arguments, result):
                self._nudge.on_memory_write()
            elif name == "skill_manage" and is_committed_mutation(name, arguments, result):
                self._nudge.on_skill_write()
            if deliver_tool_charts and (chart := _reply_chart(name, arguments, result)):
                sections.append(chart)

        stream_partial_answer = not buffer_report
        streamed_answer = False

        def answer_delta(chunk: str) -> None:
            nonlocal streamed_answer
            if chunk and stream_partial_answer:
                streamed_answer = True
                self._emit("delta", {"text": chunk})

        def native_delta(chunk: str) -> None:
            nonlocal final_text
            if not show_turn_activity:
                final_text += chunk
                answer_delta(chunk)

        def activity_receipt(outcome: str, data_insufficient: bool = False) -> dict | None:
            if self.activity_snapshot is not None:
                return self.activity_snapshot(outcome, data_insufficient)
            return None

        def emit_tool_start(tc, activity_id: str) -> None:
            self._emit("tool_start", {**build_tool_start_payload(tc.name, tc.arguments), "activity_id": activity_id})

        def emit_tool_end(tc, started: float, result: str, activity_id: str) -> None:
            payload = build_tool_end_payload(tc.name, started, result)
            if section := _section_from_tool(tc.name, result):
                if section.symbols:
                    payload["symbols"] = section.symbols
                if deliver_tool_charts:
                    payload["result_summary"] = section.content
            self._emit("tool_end", {**payload, "activity_id": activity_id})

        def emit_legacy_section(name: str, result: str) -> None:
            if not show_turn_activity and not buffer_report and (section := _section_from_tool(name, result)):
                sections.append(section)
                self._emit("section", _section_to_dict(section))

        native_tool_started = {}

        def read_only_report_call(system, user):
            _check_cancelled()
            review_messages = [ChatMessage(role="system", content=system), ChatMessage(role="user", content=user)]
            report_budget, measured = _budget, None
            if str(getattr(client, 'name', '')).startswith('lmstudio'):
                from trade_compass_agent.llm.providers import llm_response_token_limit
                report_budget = TokenBudget(self.config, context_window=window,
                    output_reserve=llm_response_token_limit(reserve))
                counter = getattr(client, 'measure_input_tokens', None)
                if callable(counter):
                    measured = counter(review_messages, tools=None)
            tokens = measured.input_tokens if measured is not None else report_budget.estimate(review_messages)
            if tokens > report_budget.context_budget:
                from trade_compass_agent.runtime.exceptions import LLMContextBudgetError
                raise LLMContextBudgetError("报告核验所需依据超出本轮上下文预算")
            if isinstance(client, NativeAgentClient):
                def reject_review_tool(_tc):
                    raise AgentTurnError("报告复核阶段不能执行工具")
                reviewed = client.run_agent(review_messages, tools=[], execute_tool=reject_review_tool,
                    on_delta=lambda _chunk: None, is_cancelled=is_cancelled, max_calls=1)
            else:
                reviewed = client.stream_complete(review_messages, tools=None,
                    on_delta=lambda _chunk: None, is_cancelled=is_cancelled)
            return reviewed.content or ""

        def validate_durable_memory(content, evidence, *, scope=""):
            from trade_compass_agent.llm.providers import check_execution_active, create_local_report_fact_check
            from trade_compass_agent.runtime.report_contract import Finding, verification_result
            from trade_compass_agent.runtime.report_publication import (
                Publication,
                persist_publication,
                review_durable_content,
            )
            from trade_compass_agent.runtime.report_quality import report_issues, review_report_evidence

            def active():
                _check_cancelled()
                check_execution_active()

            initial_pf = (
                [("analyze_portfolio", json.dumps(self.initial_portfolio, ensure_ascii=False))]
                if self.initial_portfolio is not None
                else []
            )
            full_evidence = [*self.initial_evidence, *initial_pf, *evidence]
            normalized_scope = scope.strip().lower().replace(" ", "_")
            if normalized_scope not in {"trade-log", "market-notes"}:
                factual_report_call = create_local_report_fact_check(self.config, is_cancelled=is_cancelled)
                publication = review_durable_content(
                    task="仅保留拟保存记忆的含义和必要依据，不扩展结论范围：\n" + content,
                    draft=content,
                    tool_results=full_evidence,
                    current_tool_results=[],
                    reader_prose=False,
                    run_scope=f"{session.session_id}:memory:{uuid4().hex}",
                    run_id=report_run_id,
                    call=read_only_report_call,
                    check_active=active,
                    fact_review_call=factual_report_call,
                    reference_date=self.report_date,
                    reference_timezone=self.config.scheduler.timezone,
                )
                publication.verification.update(
                    persist_publication(self.config.data_dir, publication, check_active=active)
                )
                return publication

            # The destination, never an interpretation of prose, selects the
            # receipt-only record. Never publish a rejected draft as a fill.
            execution_note = normalized_scope == "trade-log"
            if execution_note:
                from trade_compass_agent.runtime.report_execution import execution_evidence

                receipts = execution_evidence([
                    (name, raw) for name, raw in evidence
                    if name in {"place_paper_trade", "batch_paper_trades"}
                ])
                fills = [row["message"] for row in receipts.records if row["status"] == "executed"]
                issues = [] if fills else ["本轮没有已确认的成交回执。计划和观察请写入 market-notes。"]
                content = "\n".join(fills)
            else:
                issues = list(report_issues(content, full_evidence, reference_date=self.report_date))
            review_failure = None
            review_status = "completed"
            if not execution_note and not issues and self.config.llm.provider != "disabled":
                review_task = (
                    f"核对定时任务拟归档笔记（基准日：{self.report_date or '未指定'}）中的客观事实是否与本轮回执一致；"
                    "计划止损价、目标价与观察条件允许保留，但现状行情数值、比较方向、均线排列、快照时点、主体行为与成交结果必须与回执一致。"
                )
                try:
                    issues.extend(review_report_evidence(content, review_task, full_evidence, read_only_report_call))
                except TurnInterruptedError:
                    raise
                except Exception as exc:
                    # A failed auxiliary review must not bypass a parent cancellation or deadline.
                    active()
                    logger.warning("Scheduled memory review failed (%s)", type(exc).__name__)
                    review_failure = Finding("memory", "review_unavailable", "事实复核未完成，本次笔记未保存")
                    review_status = "unavailable"
            findings = [Finding("memory", "insufficient_support", item) for item in dict.fromkeys(issues)]
            if review_failure is not None:
                findings.append(review_failure)
            verification = verification_result(findings, review_status=review_status)
            publication = Publication(
                content,
                verification,
                {
                    "schema_version": 1,
                    "run_id": report_run_id,
                    "reader_body": content,
                    "published_text": content,
                    "verification": verification,
                },
            )
            publication.verification.update(persist_publication(self.config.data_dir, publication, check_active=active))
            return publication

        validate_durable_memory._accepts_scope = True  # type: ignore[attr-defined]
        memory_report = validate_durable_memory if self.memory_actor == "scheduler" else None

        def native_tool_result(tc, result):
            activity_id, started = native_tool_started.pop(tc.id)
            emit_tool_end(tc, started, result, activity_id)
            if self.bot_context and self.bot_context.claim.get("close_review") and tc.name not in {"bot_decide", "bot_close_observations"}:
                self.bot_context.close_receipts.append((tc.name, result))
            tool_calls_log.append((tc.name, result))
            messages.append(ChatMessage(role="tool", content=result, tool_call_id=tc.id, name=tc.name))
            self.session_store.append(session, SessionMessageRecord(
                role="tool", content=result, timestamp=datetime.now(), tool_call_id=tc.id, name=tc.name))
            if self.bot_context and self.bot_context.claim.get("delegation"):
                self.bot_context.save_read_progress(tool_calls_log)
            record_tool_effects(tc.name, tc.arguments, result)
            if self.bot_context and self.bot_context.conversation_input:
                self.bot_context.save_read_progress(tool_calls_log)
            emit_legacy_section(tc.name, result)

        def native_tool(tc) -> str:
            _check_cancelled()
            tc = _bind_order_identity(tc)
            assistant = ChatMessage(role="assistant", tool_calls=[{
                "id": tc.id, "type": "function",
                "function": {"name": tc.name, "arguments": tc.arguments},
            }])
            messages.append(assistant)
            self.session_store.append(session, SessionMessageRecord(
                role="assistant", content="", timestamp=datetime.now(), tool_calls=assistant.tool_calls,
                context_only=show_turn_activity))
            activity_id = uuid4().hex
            native_tool_started[tc.id] = activity_id, time.monotonic()
            emit_tool_start(tc, activity_id)
            try:
                result = _execute_tool_calls([tc], self._tools, is_cancelled, tool_calls_log, self.report_date, memory_report)[tc.id]
            except (TimeoutError, LLMExecutionCancelled):
                if tc.name == "place_paper_trade" and not (is_cancelled and is_cancelled()):
                    reconciled = self._tools.reconcile_interrupted_trade()
                    if reconciled is not None:
                        native_tool_result(tc, reconciled)
                        return reconciled
                raise
            native_tool_result(tc, result)
            return result

        api_rounds_used = 0
        try:
            native = isinstance(client, NativeAgentClient)
            try:
                if native_images:
                    from trade_compass_agent.llm.native_images import save_image
                    user_record.image_paths = [save_image(att.content, att.url, self.config) for att in native_images]
                    messages[-1] = replace(messages[-1], image_paths=list(user_record.image_paths))
                pending_state = messages[-2] if len(messages) >= 2 and messages[-2].name == SESSION_STATE_NAME else None
                if not resume_output and pending_state is not None and not any(pending_state is item for item in history):
                    # Keep the public transcript and model checkpoint aligned so a
                    # legacy native cursor can resume. The chat API hides this record.
                    self.session_store.append(session, SessionMessageRecord(
                        role="user", content=pending_state.content, timestamp=datetime.now(),
                        name=SESSION_STATE_NAME,
                    ))
                compact_context(in_turn=False, request_tools=tool_schemas)
                if native:
                    # A rewritten application checkpoint must reach the next
                    # native turn instead of retaining stale vendor history.
                    native_conversation = NativeConversation(
                        self.config.data_dir, session.session_id, session.messages,
                        context=[] if fresh_context else self.session_store.load_context(session),
                    )
            finally:
                # Stopping preflight work must not discard the submitted question.
                if not resume_output:
                    self.session_store.append(session, user_record)
            _check_cancelled()
            if not resume_output and not session.title:
                user_count = sum(1 for item in session.messages if item.role == "user" and item.name != SESSION_STATE_NAME)
                if user_count == 1:
                    if self.config.agent.llm_session_titles:
                        self.session_store.set_title(session, suggest_session_title(message, self.config))
                    else:
                        self.session_store.maybe_set_title_from_first_message(session, message)
            if self.bot_context:
                from trade_compass_agent.llm.providers import ToolCall

                for name in self.bot_context.named_skills():
                    native_tool(ToolCall(
                        id=f"private-skill-{uuid4().hex}", name="bot_read_skill",
                        arguments=json.dumps({"name": name}),
                    ))
                    _check_cancelled()
            if native:
                stream_partial_answer = not buffer_report and not show_turn_activity
                if health is not None:
                    health.enter("model")
                self._emit("status", {"text": "思考中…", "phase": "model"})
                completion = client.run_agent(
                    messages, tools=tool_schemas, execute_tool=native_tool,
                    on_delta=native_delta, is_cancelled=is_cancelled,
                    on_tool_interrupted=native_tool_result,
                    conversation=native_conversation,
                    **({"timeout": self.config.llm.timeout} if self.bot_context else {}),
                )
                final_text = completion.content or ""
                incomplete_reason = completion.incomplete_reason or incomplete_reason
                if self.bot_context and self.bot_context.claim["purpose"] == "work" and (
                    (self.bot_context.action and not incomplete_reason) or getattr(self.bot_context, "pending_experiment", None)
                ):
                    from trade_compass_agent.bots.context import BotCheckpoint
                    raise BotCheckpoint(tool_calls_log, self.bot_context.action)
            rounds = () if native else count() if max_rounds is None else range(max_rounds)
            retried_truncated_batch = False
            text_retries = 0
            qwen = is_lmstudio_qwen(getattr(client, "name", ""), getattr(client, "model", ""))
            for _round in rounds:
                _check_cancelled()
                api_rounds_used += 1
                is_last_round = max_rounds is not None and _round == max_rounds - 1
                answer_only = bool(continuation.text) or write_reply or (is_last_round and streamable_reply)
                request_tools = None if answer_only else tool_schemas
                # Keep the scope reminder next to the large receipt for inference only.
                # Count it in the request budget without saving it as a user turn.
                # Once dispatch closes, the evidence-phase prompt must no longer
                # ask the model to invoke the now unavailable reply control.
                if answer_only and streamable_reply and answer_request != model_request:
                    messages = [replace(m, content=answer_request)
                                if m.role == "user" and m.content == model_request else m for m in messages]
                suffix = continuation.request() if continuation.text else []
                if answer_only and not continuation.text:
                    suffix.append(ChatMessage(role="user", content=_REPLY_INSTRUCTION))
                if (not answer_only and self.capture_task_report_completion and tool_calls_log
                        and tool_calls_log[-1][0] == "batch_get_bars"):
                    suffix.append(ChatMessage(role="user", content=_BATCH_REPORT_GUIDANCE))
                if _round or continuation.text:
                    compact_context(in_turn=True, request_tools=request_tools, suffix=suffix)
                    _check_cancelled()
                if health is not None:
                    health.enter("model")
                phase = "compose" if answer_only else "evidence" if tool_calls_log else "model"
                self._emit("status", {"text": "思考中…", "phase": phase})
                # A provider can send text before it identifies a tool call.
                # The completed response decides whether that text is an answer.
                stream_partial_answer = not buffer_report and not (
                    show_turn_activity and request_tools
                )

                pieces = []
                possible_marker = qwen
                def _on_delta(chunk: str) -> None:
                    nonlocal possible_marker, final_text
                    pieces.append(chunk)
                    if possible_marker and chunk.strip() and len(pieces) == 1:
                        possible_marker = chunk.lstrip().startswith("<")
                    if stream_partial_answer or not show_turn_activity:
                        final_text += chunk
                    if not continuation.text and not possible_marker:
                        answer_delta(chunk)

                try:
                    with llm_tool_choice("none" if is_last_round else None):
                        completion = client.stream_complete(
                            [*messages, *suffix] if suffix else messages,
                            tools=request_tools,
                            on_delta=_on_delta,
                            is_cancelled=is_cancelled,
                        )
                except TruncatedToolCallError:
                    # No call from this batch reached dispatch. Keep previous receipts and the parent budget.
                    if retried_truncated_batch or is_last_round or not request_tools or final_text:
                        raise
                    retried_truncated_batch = True
                    continue
                except LLMOutputLimitError:
                    _check_cancelled()
                    partial = "".join(pieces)
                    if (not checkpoint or not partial.strip() or "<tool_call" in partial
                            or "DSML" in partial or not continuation.add_cutoff(partial)):
                        raise
                    checkpoint.save(continuation.text)
                    if is_last_round or text_retries >= 2:
                        raise AgentTurnError("回复尚未完成，可继续回复")
                    text_retries += 1
                    final_text = ""
                    streamed_answer = False
                    continue
                except LLMIncompleteResponseError:
                    if continuation.text:
                        raise
                    final_text = ""
                    break
                _check_cancelled()
                effective_tool_calls = completion.tool_calls
                if qwen and not effective_tool_calls and re.fullmatch(
                        r"\s*<tool_call>\s*<function=prepare_chat_reply>\s*</function>\s*</tool_call>(?:\s*null)?\s*",
                        completion.content or ""):
                    if answer_only or is_last_round:
                        raise AgentTurnError("模型未返回可交付的回复")
                    final_text = ""
                    write_reply = True
                    continue
                if continuation.text:
                    if (effective_tool_calls or not (completion.content or "").strip()
                            or "<tool_call" in completion.content or _DSML_BLOCK_RE.search(completion.content)
                            or not continuation.add(completion.content)):
                        raise AgentTurnError("未收到续写正文，可继续回复")
                    completion = replace(completion, content=continuation.text)
                if not effective_tool_calls and completion.content and not is_last_round and not answer_only:
                    cleaned, dsml_calls = _parse_dsml_tool_calls(completion.content)
                    valid_names = {
                        s.get("function", s).get("name", "")
                        for s in self._tools.schemas
                    }
                    if streamable_reply:
                        valid_names.add(_PREPARE_REPLY)
                    dsml_calls = [c for c in dsml_calls if c.name in valid_names]
                    if dsml_calls:
                        effective_tool_calls = dsml_calls
                        completion = completion.__class__(
                            content=cleaned or None,
                            tool_calls=dsml_calls,
                            model=completion.model,
                            provider=completion.provider,
                            **({"reasoning_content": completion.reasoning_content}
                               if getattr(completion, "reasoning_content", "") else {}),
                        )
                if streamable_reply and not answer_only and not is_last_round:
                    reply_calls = [tc for tc in effective_tool_calls if tc.name == _PREPARE_REPLY]
                    effective_tool_calls = [tc for tc in effective_tool_calls if tc.name != _PREPARE_REPLY]
                    if reply_calls and not effective_tool_calls:
                        write_reply = True
                        continue
                if effective_tool_calls and not is_last_round and not answer_only:
                    effective_tool_calls = [_bind_order_identity(tc) for tc in effective_tool_calls]
                    assistant_tool_calls = [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {"name": tc.name, "arguments": tc.arguments},
                        }
                        for tc in effective_tool_calls
                    ]
                    assistant_tc_msg = ChatMessage(
                        role="assistant",
                        content=completion.content or "",
                        tool_calls=assistant_tool_calls,
                        reasoning_content=getattr(completion, "reasoning_content", ""),
                    )
                    messages.append(assistant_tc_msg)
                    self.session_store.append(
                        session,
                        SessionMessageRecord(
                            role="assistant",
                            content=completion.content or "",
                            timestamp=datetime.now(),
                            tool_calls=assistant_tool_calls,
                            reasoning_content=getattr(completion, "reasoning_content", "") or "",
                            context_only=show_turn_activity,
                        ),
                    )
                    final_text = ""
                    if health is not None:
                        health.enter("tools")
                    activity_ids = {tc.id: uuid4().hex for tc in effective_tool_calls}

                    def tool_started(tc):
                        emit_tool_start(tc, activity_ids[tc.id])

                    def tool_finished(tc, started, result):
                        if health is not None:
                            health.tool_result(tc.name, tc.arguments, result)
                        emit_tool_end(tc, started, result, activity_ids[tc.id])

                    results_by_id = _execute_tool_calls(
                        effective_tool_calls,
                        self._tools,
                        is_cancelled,
                        tool_calls_log,
                        self.report_date,
                        memory_report,
                        on_start=tool_started,
                        on_result=tool_finished,
                    )
                    for tc in effective_tool_calls:
                        result = results_by_id[tc.id]
                        if self.bot_context and self.bot_context.claim.get("close_review") and tc.name not in {"bot_decide", "bot_close_observations"}:
                            self.bot_context.close_receipts.append((tc.name, result))
                        tool_calls_log.append((tc.name, result))
                        tool_msg = ChatMessage(
                            role="tool",
                            content=result,
                            tool_call_id=tc.id,
                            name=tc.name,
                        )
                        messages.append(tool_msg)
                        self.session_store.append(
                            session,
                            SessionMessageRecord(
                                role="tool",
                                content=result,
                                timestamp=datetime.now(),
                                tool_call_id=tc.id,
                                name=tc.name,
                            ),
                        )
                        record_tool_effects(tc.name, tc.arguments, result)
                        emit_legacy_section(tc.name, result)
                    if self.bot_context and (self.bot_context.conversation_input or self.bot_context.claim.get("delegation")):
                        self.bot_context.save_read_progress(tool_calls_log)
                    if self.bot_context and self.bot_context.claim["purpose"] == "work":
                        from trade_compass_agent.bots.context import BotCheckpoint
                        raise BotCheckpoint(tool_calls_log, self.bot_context.action)
                    if self.bot_context and self.bot_context.action and self.bot_context.action.text:
                        final_text = self.bot_context.action.text
                        break
                    continue

                if (is_last_round or answer_only) and effective_tool_calls:
                    incomplete_reason = "达到分析轮次上限，最后一轮请求的工具未执行。"
                    if show_turn_activity:
                        final_text = ""
                        break
                raw_final = (completion.content or "").strip()
                final_text, _leftover = _parse_dsml_tool_calls(raw_final)
                final_reasoning = getattr(completion, "reasoning_content", "") or ""
                if _leftover:
                    logger.warning("Stripped %d unparsable DSML tool call(s) from final text", len(_leftover))
                break

            agent_has_draft = bool(final_text)
            if not final_text and (native or max_rounds is None or api_rounds_used < max_rounds):
                _check_cancelled()
                if not native:
                    api_rounds_used += 1
                if health is not None:
                    health.enter("summary")
                self._emit("status", {"text": "整理已有工具结果…", "phase": "summary"})
                stream_partial_answer = not buffer_report and not (show_turn_activity and (native or tool_schemas))
                force_prompt = ChatMessage(
                    role="user",
                    content=(
                        "本轮工具阶段已经结束。不要再调用工具。"
                        "请只基于本轮用户问题、已有上下文和上方所有 tool 结果，直接输出最终结论。"
                        "必须给出可读的总结，不要写“请查看上方工具输出”。"
                    ),
                )
                forced_text = ""

                def _on_forced_delta(chunk: str) -> None:
                    nonlocal forced_text
                    forced_text += chunk
                    answer_delta(chunk)

                try:
                    if is_lmstudio_qwen(getattr(client, "name", ""), getattr(client, "model", "")):
                        from trade_compass_agent.runtime.report_quality import report_portfolio_facts
                        force_prompt = ChatMessage(role="user", content=(
                            "你是执行报告整理器。仅依据已有上下文和真实工具结果生成最终报告。"
                            "没有成交回执时必须明确本轮未成交，不得编造工具调用、交易或trade_id。"
                            "分别报告账户本金和当前可用现金；可用现金合计以portfolio_facts.total_available_cash为准，不得用本金额度替代。"
                            "该现金合计为null时须标注未确认，不能填零或其他确定金额。"
                            "数据不足则明确缺口；遵守原系统规则。\n"
                            + json.dumps({
                                "task": message,
                                "portfolio_facts": report_portfolio_facts(tool_calls_log),
                                "instruction": force_prompt.content,
                            }, ensure_ascii=False)
                        ))
                    with llm_tool_choice(None if native else "none"):
                        completion = client.stream_complete(
                            [*messages, force_prompt], tools=None if native else tool_schemas,
                            on_delta=_on_forced_delta, is_cancelled=is_cancelled,
                        )
                    _check_cancelled()
                    raw_forced = (completion.content or forced_text).strip()
                    final_text, _leftover = _parse_dsml_tool_calls(raw_forced)
                    final_reasoning = getattr(completion, "reasoning_content", "") or ""
                    if _leftover:
                        logger.warning(
                            "Stripped %d unparsable DSML tool call(s) from forced final text",
                            len(_leftover),
                        )
                except Exception:
                    logger.exception("Forced final summary failed after tool round limit")

            if not final_text:
                final_text = TOOL_ROUND_LIMIT_MESSAGE
                if not incomplete_reason:
                    incomplete_reason = ("已达到分析轮次上限，尚未生成完整答复。"
                                         if not native and max_rounds is not None and api_rounds_used >= max_rounds else "尚未生成完整答复，已有记录已保留。")

            from trade_compass_agent.runtime.report_quality import assess_data_quality
            from trade_compass_agent.runtime.report_publication import publish_task_report
            from trade_compass_agent.llm.providers import check_execution_active

            def publication_active():
                _check_cancelled()
                check_execution_active()

            stock_review = getattr(self._tools, "short_stock_review", None)
            if stock_review is not None:
                from trade_compass_agent.runtime.tools.short_stock_review import TOOL, short_stock_report_text

                pending = stock_review.pending_symbols()
                review_tools = [schema for schema in self._tools.schemas
                                if schema.get("function", schema).get("name") == TOOL]
                can_continue = native or max_rounds is None or api_rounds_used < max_rounds - 1
                if pending and review_tools and agent_has_draft and not incomplete_reason and not can_continue:
                    incomplete_reason = "剩余轮次仅用于整理，部分候选判断尚未补交。"
                    if health is not None:
                        health.record("round_limit", used=api_rounds_used, limit=max_rounds, outcome="incomplete")
                if pending and review_tools and agent_has_draft and not incomplete_reason:
                    feedback = ChatMessage(role="user", content=(
                        f"本轮候选仍缺少已接受的判断：{'、'.join(pending)}。"
                        "仅使用本轮已有的行情和晨间计划，逐只核对后调用候选评估记录工具提交。"
                        "证据不足时如实记录，不能确认的判断保持待定。"
                        "只能补交上述标的的判断，无需重写报告或提交订单。"
                    ))
                    submission_messages = [*messages, ChatMessage(role="assistant", content=final_text), feedback]

                    def submit_candidate(tc):
                        check_execution_active()
                        try:
                            arguments = json.loads(tc.arguments)
                        except (TypeError, ValueError):
                            arguments = None
                        if (tc.name != TOOL or not isinstance(arguments, dict)
                                or arguments.get("symbol") not in stock_review.pending_symbols()):
                            return json.dumps({"error": "只能补交本轮尚无判断的候选"}, ensure_ascii=False)
                        return native_tool(tc)

                    try:
                        if native:
                            client.run_agent(
                                submission_messages, tools=review_tools, execute_tool=submit_candidate,
                                is_cancelled=is_cancelled, max_calls=len(pending),
                            )
                        else:
                            api_rounds_used += 1
                            completion = client.stream_complete(
                                submission_messages, tools=review_tools, is_cancelled=is_cancelled,
                            )
                            calls = completion.tool_calls
                            if not calls:
                                _, calls = _parse_dsml_tool_calls(completion.content or "")
                            for tc in calls:
                                submit_candidate(tc)
                    except TurnInterruptedError:
                        raise
                    except (LLMExecutionCancelled, Exception) as exc:
                        publication_active()
                        logger.warning("Stock review submission ended (%s)", type(exc).__name__)
                final_text = short_stock_report_text(final_text)
            if health is not None:
                health.enter("publication")
            if show_turn_activity:
                self._emit("status", {"phase": "saving"})
            period_status, period_finding, period_draft = None, None, None
            if self.review_period is not None:
                from trade_compass_agent.runtime.report_contract import Finding

                period_draft = final_text
                try:
                    period_status, period_finding = self.review_period.check_analysis(final_text, read_only_report_call)
                except Exception as exc:
                    publication_active()
                    logger.warning("Trading review scope check failed (%s)", type(exc).__name__)
                    period_status = "unavailable"
                    period_finding = Finding("report", "period_scope_unconfirmed", "正文的复盘范围核对未完成。")
                base = self.review_period.render()
                if period_finding is None:
                    final_text = self.review_period.with_ledger(final_text)
                elif period_finding.category == "data":
                    final_text = f"## 复盘账本 · {self.review_period.day}\n\n{base}"
                else:
                    final_text = (f"## 复盘账本 · {self.review_period.day}\n\n{base}\n\n"
                                  f"{period_finding.message} 本次保留已核对的账本结果。")
            if health is not None:
                health.enter("publication")
            # Only the scoped research workflow supplies a schema validator.
            # Correct the draft once without tools, never replaying a mutation.
            if self.output_issues and not incomplete_reason:
                issues = self.output_issues(final_text)
                if issues:
                    final_text = read_only_report_call(
                        "只修正结构化研究结果的格式与引用，保留真实资料缺口，不补造证据。",
                        json.dumps({"task": message, "document": final_text, "issues": issues,
                                    "receipts": tool_calls_log}, ensure_ascii=False),
                    )
                # Save the JSON separately. Session history still needs execution
                # receipts and data warnings, which are not part of the schema.
                self.structured_result = final_text
            bot_work = self.bot_context is not None and self.bot_context.claim["purpose"] == "work"
            if bot_work:
                from trade_compass_agent.runtime.bot_report_publication import portfolio_account_labels, publish_report

                evidence = [*self.initial_evidence, *tool_calls_log]
                publication = publish_report(
                    task=self.report_task or message, draft=final_text, tool_results=evidence,
                    run_scope=f"{session.session_id}:{turn_id or uuid4().hex}",
                    run_id=report_run_id, current_tool_results=tool_calls_log,
                    call=read_only_report_call, check_active=publication_active,
                    portfolio_account_names=portfolio_account_labels(self.config.data_dir, evidence),
                )
            else:
                publication = publish_task_report(
                    task=message if report_task is None else report_task,
                    draft=final_text, tool_results=[*self.initial_evidence, *tool_calls_log],
                    run_scope=f"{session.session_id}:{turn_id or uuid4().hex}",
                    run_id=report_run_id, current_tool_results=tool_calls_log,
                    check_active=publication_active, reference_date=self.report_date,
                    reference_timezone=self.config.scheduler.timezone,
                    capture_completion=self.capture_task_report_completion,
                )
            if period_status is not None:
                publication.artifact["period_scope_review"] = {"status": period_status, "original_analysis": period_draft}
            footer = _build_provenance_footer(
                tool_calls_log, include_tool_names=not show_turn_activity and self.bot_context is None,
            )
            final_text = publication.text + self.report_appendix
            if not (self.bot_context and self.bot_context.conversation_input and final_text.rstrip().endswith(footer)):
                final_text += footer
            verification = publication.verification
            initial_data = ([("analyze_portfolio", json.dumps(self.initial_portfolio))]
                            if self.initial_portfolio is not None else [])
            data_tool_calls = tool_calls_log
            if stock_review is not None:
                from trade_compass_agent.runtime.tools.short_stock_review import TOOL

                data_tool_calls = [(name, receipt) for name, receipt in tool_calls_log if name != TOOL]
            aux_scopes = (
                frozenset({"trade-log", "market-notes"})
                if self.memory_actor == "scheduler" and not session.session_id.startswith("scheduler-prompt-")
                else frozenset()
            )
            quality = assess_data_quality(
                [*initial_data, *data_tool_calls],
                planning_reference_date=self.planning_reference_date,
                auxiliary_memory_scopes=aux_scopes,
            )
            data_warnings = list(quality.warnings)
            stock_findings = []
            if stock_review is not None:
                stock_section, stock_findings = stock_review.report_section()
                final_text += stock_section
            if publication is not None:
                from trade_compass_agent.runtime.report_contract import Finding, incomplete, verification_result
                findings = [*verification["findings"], *self.initial_findings]
                findings.extend(quality.findings)
                findings.extend(asdict(finding) for finding in stock_findings)
                if period_finding is not None:
                    findings.append(asdict(period_finding))
                if incomplete_reason:
                    findings.append(asdict(Finding("execution", "execution_incomplete", incomplete_reason)))
                verification = verification_result(
                    findings,
                    report="partial" if period_finding or any(f.category == "report" for f in stock_findings)
                    else verification["report"],
                    review_status=verification["review_status"],
                    execution="incomplete" if incomplete_reason or any(f.category == "execution" for f in stock_findings)
                    else verification["execution"],
                    data="insufficient" if quality.degraded or verification["data"] != "available"
                    or (period_finding is not None and period_finding.category == "data")
                    or any(f.category == "data" for f in stock_findings) else "available",
                )
                quality.degraded |= incomplete(verification)
                publication.verification = verification
                publication.artifact["verification"] = verification
                quality.warnings = list(dict.fromkeys([*quality.warnings, *(f["message"] for f in findings)]))
            if data_warnings:
                final_text += "\n\n数据可用性：\n" + "\n".join(f"- {w}" for w in data_warnings)
            if self.initial_findings and publication is not None:
                final_text += "\n\n待核实事项：\n" + "\n".join(f"- {f['message']}" for f in self.initial_findings)
            if incomplete_reason:
                quality.degraded = True
                quality.warnings.append(incomplete_reason)
                final_text += "\n\n" + incomplete_reason
            # Preserve exactly the text delivered, including real availability notices.
            if bot_work:
                from trade_compass_agent.runtime.bot_report_publication import persist_publication
            else:
                from trade_compass_agent.runtime.report_publication import persist_publication
            if not bot_work:
                publication.artifact["reader_body"] += final_text[len(publication.text):]
            publication.text = final_text
            publication.artifact["published_text"] = final_text
            verification.update(persist_publication(
                self.config.data_dir, publication, check_active=publication_active))
            section_payload = [_section_to_dict(s) for s in sections]
            _check_cancelled()
            check_execution_active()
            saved_activity = activity_receipt("partial" if quality.degraded else "done",
                                              verification.get("data") == "insufficient")
            self.session_store.append(
                session,
                SessionMessageRecord(
                    role="assistant",
                    content=final_text,
                    timestamp=datetime.now(),
                    sections=section_payload or None,
                    verification=verification or None,
                    reasoning_content=final_reasoning,
                    turn_id=turn_id,
                    activity=saved_activity,
                ),
            )
            if checkpoint and continuation.text:
                checkpoint.clear()
            if show_turn_activity:
                if not streamed_answer:
                    self._emit("delta", {"text": final_text, "final": True})
                self._emit("reply_saved", {"summary": final_text, "sections": section_payload,
                                           "activity": saved_activity})
            elif buffer_report:
                self._emit("delta", {"text": final_text})
            response = TurnResponse(
                session_id=session.session_id,
                summary=final_text,
                sections=sections,
                turn_id=turn_id,
                warnings=quality.warnings,
                degraded=quality.degraded,
                verification=verification,
            )
            published_response = response
            if health is not None:
                health.activity(progress=True)
                if not native and max_rounds is not None and api_rounds_used >= max_rounds:
                    health.record("round_limit", used=api_rounds_used, limit=max_rounds,
                                  outcome="incomplete" if quality.degraded else "completed")
            if native_conversation:
                # A fresh native execution saw only this turn. Do not label its
                # cursor as covering older visible history: an interactive
                # continuation must rebuild that full context before resuming.
                native_conversation.commit(session.messages, context=(
                    session.messages[context_start:] if fresh_context
                    else self.session_store.load_context(session)))
            self._nudge.on_user_turn()
            review_messages = messages + [ChatMessage(role="assistant", content=final_text)]
            try:
                if not quality.degraded:
                    self._maybe_background_review(review_messages, source_session_id=session.session_id, source_turn_id=turn_id)
            except Exception:
                logger.exception("Analysis completed; background review dispatch failed")
            self._update_session_summary(session, tool_calls_log, final_text)
            self._emit(
                "done",
                {
                    "session_id": response.session_id,
                    "summary": response.summary,
                    "sections": section_payload,
                    "ok": True,
                    "turn_id": turn_id,
                    "warnings": quality.warnings,
                    "degraded": quality.degraded,
                    "verification": verification,
                },
            )
            return response
        except (TurnInterruptedError, LLMExecutionCancelled, TimeoutError) as exc:
            if checkpoint and continuation.text:
                if is_cancelled and is_cancelled() and not (health and health.stalled.is_set()):
                    checkpoint.clear()
                else:
                    raise AgentTurnError("回复中断，可继续回复", status_code=504) from exc
            if isinstance(exc, TimeoutError) or (health is not None and health.stalled.is_set()):
                summary = "任务等待超时，已有记录已保留。"
                if published_response is None:
                    self.session_store.append(session, SessionMessageRecord(
                        role="assistant", content=summary, timestamp=datetime.now(),
                        turn_id=turn_id, activity=activity_receipt("failed")))
                raise AgentTurnError(summary, status_code=504) from exc
            if isinstance(exc, LLMExecutionCancelled) and not (is_cancelled and is_cancelled()):
                if published_response is None:
                    self.session_store.append(session, SessionMessageRecord(
                        role="assistant", content="任务已超时或停止，已有记录已保留。", timestamp=datetime.now(),
                        turn_id=turn_id, activity=activity_receipt("failed")))
                raise
            if show_turn_activity and published_response is None:
                sections = []
            section_payload = [_section_to_dict(s) for s in sections]
            if published_response is not None:
                # The main answer already exists in history and its native cursor.
                # Preserve the original reply if cancellation races with finalization.
                response = replace(published_response, interrupted=True)
                self._update_session_summary(session, tool_calls_log, final_text)
            else:
                partial = getattr(exc, "partial", "") if stream_partial_answer or not show_turn_activity else ""
                summary = _interrupt_summary(partial or final_text)
                self.session_store.append(
                    session,
                    SessionMessageRecord(
                        role="assistant",
                        content=summary,
                        timestamp=datetime.now(),
                        sections=section_payload or None,
                        turn_id=turn_id,
                        activity=activity_receipt("stopped"),
                    ),
                )
                response = TurnResponse(
                    session_id=session.session_id,
                    summary=summary,
                    sections=sections,
                    turn_id=turn_id,
                    interrupted=True,
                )
            self._emit(
                "interrupted",
                {
                    "session_id": response.session_id,
                    "summary": response.summary,
                    "sections": section_payload,
                    "ok": False,
                    "turn_id": turn_id,
                },
            )
            return response
        except Exception as exc:
            if checkpoint and continuation.text:
                raise
            if self.bot_context:
                from trade_compass_agent.bots.context import BotCheckpoint
                from trade_compass_agent.runtime.exceptions import ModelRateLimited
                if isinstance(exc, (BotCheckpoint, ModelRateLimited)):
                    raise
            error_summary = str(exc) if isinstance(exc, AttachmentInputError) else f"分析过程中出现错误：{type(exc).__name__}"
            self.session_store.append(
                session,
                SessionMessageRecord(
                    role="assistant",
                    content=error_summary,
                    timestamp=datetime.now(),
                    turn_id=turn_id,
                    activity=activity_receipt("failed"),
                ),
            )
            raise
        finally:
            if health is not None and max_rounds is not None and api_rounds_used >= max_rounds:
                # A final-round model or publication failure still consumed the round.
                health.record("round_limit", used=api_rounds_used, limit=max_rounds, outcome="failed")


INTERRUPT_PLACEHOLDER = "[已停止]"


def _interrupt_summary(partial: str) -> str:
    text = partial.strip()
    if not text:
        return INTERRUPT_PLACEHOLDER
    if text.endswith("（已停止）"):
        return text
    return f"{text}\n\n（已停止）"


def _section_to_dict(section: TurnSection) -> dict:
    d: dict = {
        "title": section.title,
        "content": section.content,
        "specialist": section.specialist,
        "symbols": list(section.symbols),
        "kind": section.kind,
    }
    if section.forecast_data:
        d["forecast_data"] = section.forecast_data
    if section.chart_data:
        d["chart_data"] = section.chart_data
    return d


def _with_reply_chart_option(schema: dict) -> dict:
    function = schema.get("function") or {}
    option = _CHART_OPTION.get(function.get("name"))
    if option is None:
        return schema
    parameters = function["parameters"]
    properties = {**parameters["properties"], "include_chart": option}
    return {**schema, "function": {**function, "parameters": {**parameters, "properties": properties}}}


def _reply_chart(name: str, arguments: str, result: str) -> TurnSection | None:
    option = _CHART_OPTION.get(name)
    if option is None or parse_tool_arguments(arguments).get("include_chart", option["default"]) is not True:
        return None
    section = _section_from_tool(name, result, chart_data=True)
    if section is None or not section.symbols or not section.chart_data:
        return None
    if section.forecast_data is not None and not section.forecast_data.get("forecast_bars"):
        return None
    return replace(section, kind="chart", content="")


def _section_from_tool(tool_name: str, result: str, *, chart_data: bool = False) -> TurnSection | None:
    if tool_name == "get_bars":
        return _compact_bars_summary(result, chart_data=chart_data)
    if tool_name == "get_market_pulse":
        return _compact_pulse_summary(result)
    if tool_name == "kline_forecast":
        return _compact_forecast_summary(result, chart_data=chart_data)
    return None


def _compact_bars_summary(result: str, *, chart_data: bool = False) -> TurnSection | None:
    try:
        payload = json.loads(result)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("error"):
        return None
    symbol = str(payload.get("symbol") or "")
    timeframe = str(payload.get("timeframe") or "1d")
    count = payload.get("count")
    bars = payload.get("bars") or []
    if not isinstance(bars, list) or not bars or not isinstance(bars[-1], dict):
        return None
    latest = bars[-1]
    close = latest.get("close")
    if close is None:
        return None
    count_text = f"{count} 根" if isinstance(count, int) else f"{len(bars)} 根"
    period = "日线" if timeframe == "1d" else timeframe
    title = f"{symbol} 行情" if symbol else "行情"
    if chart_data and symbol:
        title = f"{symbol} {period} 行情"
    return TurnSection(
        title=title,
        content=f"{symbol} {period} {count_text}，最新收盘 {close}",
        symbols=[symbol] if symbol else [],
        kind="summary",
        chart_data=_saved_chart_data(timeframe, bars) if chart_data else None,
    )


def _compact_pulse_summary(result: str) -> TurnSection | None:
    try:
        payload = json.loads(result)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("error"):
        return None
    parts: list[str] = []
    limit_up = payload.get("limit_up") or {}
    count = limit_up.get("count") if isinstance(limit_up, dict) else None
    if isinstance(count, int):
        parts.append(f"涨停 {count} 家")
    sectors = payload.get("sectors") or []
    if isinstance(sectors, list) and sectors and isinstance(sectors[0], dict):
        top = sectors[0]
        name = top.get("name")
        change = top.get("change_pct")
        if isinstance(name, str) and type(change) in (float, int):
            parts.append(f"领涨 {name} {change:+.2f}%")
    if not parts:
        return None
    return TurnSection(title="市场脉搏", content="，".join(parts), kind="summary")


def _saved_chart_data(timeframe: str, bars: object) -> dict | None:
    import math

    if not isinstance(bars, list) or not bars or not all(
        isinstance(bar, dict) and isinstance(bar.get("timestamp"), str)
        and all(type(bar.get(field)) in (int, float) and math.isfinite(bar[field])
                for field in ("open", "high", "low", "close", "volume"))
        for bar in bars
    ):
        return None
    return {"timeframe": timeframe, "bars": bars}


def _compact_forecast_summary(result: str, *, chart_data: bool = False) -> TurnSection | None:
    try:
        payload = json.loads(result)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("error"):
        return None
    symbol = str(payload.get("symbol") or "")
    if not symbol:
        return None
    summary = payload.get("forecast_summary") or {}
    if not isinstance(summary, dict) or type(summary.get("change_pct")) not in (float, int):
        return None
    change_pct = summary["change_pct"]
    direction = str(summary.get("direction") or "")
    direction_cn = {"up": "看涨", "down": "看跌", "sideways": "横盘"}.get(direction, direction)
    horizon = payload.get("horizon_bars", "?")
    content = f"{symbol} K线预测 {change_pct:+.2f}% {direction_cn}，预测 {horizon} 根"
    forecast_data = {
        "symbol": symbol,
        "forecast_bars": payload.get("forecast_bars") or [],
        "confidence_band": payload.get("confidence_band") or {},
        "model": payload.get("model") or "",
        "quality_status": payload.get("quality_status") or "experimental",
        "parameters": payload.get("parameters") or {},
    }
    return TurnSection(
        title=f"{symbol} K线预测",
        content=content,
        symbols=[symbol],
        kind="summary",
        forecast_data=forecast_data,
        chart_data=_saved_chart_data("1d", payload.get("historical_bars")) if chart_data else None,
    )


_DIRECTIONAL_PATTERN = re.compile(
    r"(买入|卖出|加仓|减仓|建仓|清仓|做多|做空|追涨|抄底|建议介入|可以买|适合买|建议卖)",
)
_ADVICE_CONTEXT_PATTERN = re.compile(
    r"建议|应该|应当|可以|适合|计划|待执行|待成交|尚未成交|若|如果|后续|下一步|接下来|明日|明天|将|考虑|拟",
)
_SYMBOL_PATTERN = re.compile(r"(?<![A-Za-z0-9_.])(\d{6})(?![A-Za-z0-9_]|\.\d)")


def _instrument_mentions(text: str) -> set[str]:
    """Keep instrument codes while excluding explicitly labelled model budgets."""
    numbers = r"\d+(?:\s*[/、,，]\s*\d+)*(?:\s*(?:逐轮)?(?:增至|至)\s*\d+)?"
    budgets = [rf"{numbers}\s*(?:输入\s*)?(?:tokens?|字符|窗口)",
               rf"(?:估算输入|输入\s*tokens?|输出预留|已加载窗口|上下文窗口|窗口上限|窗口)"
               rf"\s*(?:tokens?\s*)?(?:分别为|固定为?|为|从|[:：=])?\s*{numbers}"]
    for pattern in budgets:
        text = re.sub(pattern, lambda match: re.sub(r"\d", " ", match[0]), text, flags=re.IGNORECASE)
    return set(_SYMBOL_PATTERN.findall(text))


def build_report_evidence(analysis_text: str, tool_calls_log: list[tuple[str, str]]) -> list[str]:
    """Check the selected analysis before adding factual receipts to its text."""
    from trade_compass_agent.runtime.verifier import trade_receipt_section
    return [part for part in (trade_receipt_section(tool_calls_log),
            _check_data_gap(analysis_text, tool_calls_log), _build_provenance_footer(tool_calls_log)) if part]


def _has_directional_advice(text: str) -> bool:
    """Exclude explicit execution facts, without exempting nearby new advice."""
    receipt_id_column = None
    fact_columns = []
    section_context = ""
    was_table = False
    for line in text.splitlines():
        plain = re.sub(r"[*`]", "", line)
        if plain.strip().startswith("|"):
            was_table = True
            cells = [cell.strip() for cell in plain.strip().strip("|").split("|")]
            for index, cell in enumerate(cells):
                if re.fullmatch(r"成交\s*(?:ID|编号)", cell, re.IGNORECASE):
                    receipt_id_column = index
                    fact_columns = [i for i, label in enumerate(cells)
                                    if ("成交" in label or label == "方向")
                                    and not re.search(r"计划|建议|预计|目标|下一步", label)]
            if receipt_id_column is not None and receipt_id_column < len(cells):
                identity = cells[receipt_id_column]
                planned = _ADVICE_CONTEXT_PATTERN.search(section_context)
                if not planned and re.fullmatch(r"(?:[0-9a-f]{16}|legacy-[\w-]+)", identity):
                    # Receipt cells may combine direction, quantity and price.
                    # Keep any additional prose or advice, including other cells.
                    for index in fact_columns:
                        if index < len(cells) and re.fullmatch(r"(?:买入|卖出)[\d\s,.，元股份手/@￥¥×+−-]*", cells[index]):
                            cells[index] = ""
                    plain = "|".join(cells)
        else:
            receipt_id_column = None
            if plain.strip():
                if was_table or re.match(r"^\s*#{1,6}\s", plain):
                    section_context = ""
                section_context += "\n" + re.sub(
                    r"(?:不|未|没有)(?:提供|给出|包含|作出|作)?(?:任何)?(?:买卖|投资|交易)?建议", "", plain,
                )
                was_table = False
        # A completed submission can follow its sole order description rather
        # than precede it. Future advice still wins over this factual predicate.
        if (len(_DIRECTIONAL_PATTERN.findall(plain)) == 1
                and re.search(r"已(?:按原参数)?提交(?:一次)?", plain)
                and not _ADVICE_CONTEXT_PATTERN.search(plain)
                and not _ADVICE_CONTEXT_PATTERN.search(section_context)):
            continue
        for clause in re.split(r"[。；;，,]", plain):
            for match in _DIRECTIONAL_PATTERN.finditer(clause):
                if _ADVICE_CONTEXT_PATTERN.search(clause):
                    return True
                if re.match(r"(?:手续费|费用|成本|数量超过持仓)", clause[match.end():]):
                    continue
                prefix = clause[:match.start()]
                if re.search(r"(?:已(?:经)?(?:成功)?(?:执行)?|实际|未(?:曾|先行|先|再|执行)?|没有|不曾)\s*$", prefix):
                    continue
                if (not _DIRECTIONAL_PATTERN.search(prefix)
                        and re.search(r"(?:尝试同步|已(?:按原参数)?提交(?:一次)?)[^。；;，,]{0,80}$", prefix)):
                    continue
                return True
    return False


def _check_data_gap(final_text: str, tool_calls_log: list[tuple[str, str]]) -> str | None:
    """If directional advice is given without supporting get_bars data, return a warning."""
    if not _has_directional_advice(final_text):
        return None
    symbols_mentioned = _instrument_mentions(final_text)
    if not symbols_mentioned:
        return None
    symbols_with_bars = set()
    for tool_name, result in tool_calls_log:
        if tool_name in ("get_bars", "kline_forecast", "batch_get_bars"):
            try:
                payload = json.loads(result)
                if not isinstance(payload, dict) or payload.get("error") or payload.get("ok") is False:
                    continue
                if tool_name == "batch_get_bars":
                    for sym, item in (payload.get("results") or {}).items():
                        if sym not in (payload.get("errors") or {}) and _has_bar_evidence(item):
                            symbols_with_bars.add(str(sym).strip())
                else:
                    sym = str(payload.get("symbol", "")).strip()
                    if sym and (_has_bar_evidence(payload) or (
                        tool_name == "kline_forecast" and payload.get("forecast_bars")
                    )):
                        symbols_with_bars.add(sym)
            except (json.JSONDecodeError, AttributeError, TypeError):
                pass
        elif tool_name == "dispatch_subagents":
            from trade_compass_agent.runtime.tool_receipts import dispatched_receipts

            try:
                payload = json.loads(result)
                if isinstance(payload, dict):
                    for name, raw in dispatched_receipts(payload):
                        if name == "get_bars":
                            bars = json.loads(raw)
                            if _has_bar_evidence(bars):
                                symbols_with_bars.add(str(bars.get("symbol", "")).strip())
            except (ValueError, TypeError):
                pass
        elif tool_name == "dispatch_specialists":
            # Specialists internally fetch bars; extract covered symbols from output
            symbols_with_bars.update(_extract_symbols_from_specialist_result(result))
    ungrounded = symbols_mentioned - symbols_with_bars
    if ungrounded:
        return (
            f"\n\n⚠️ 数据覆盖不足：以下标的未获取到 K 线数据，"
            f"上述方向性建议仅供参考：{'、'.join(sorted(ungrounded))}"
        )
    return None


def _has_bar_evidence(payload: object) -> bool:
    if not isinstance(payload, dict) or payload.get("error") or payload.get("ok") is False:
        return False
    if payload.get("bars_count", payload.get("count")) == 0:
        return False
    bars = payload.get("bars")
    if isinstance(bars, list):
        return bool(bars) and all(isinstance(b, dict) and _positive_price(b.get("close", b.get("C"))) for b in bars)
    count = payload.get("bars_count", 0)
    return isinstance(count, int) and count > 0 and _positive_price(payload.get("close"))


def _positive_price(value: object) -> bool:
    import math
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def _extract_symbols_from_specialist_result(result: str) -> set[str]:
    """Extract stock symbols covered by specialist sub-calls."""
    covered: set[str] = set()
    try:
        payload = json.loads(result)
    except (json.JSONDecodeError, TypeError):
        return covered
    results_list = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results_list, list):
        return covered
    for item in results_list:
        if not isinstance(item, dict):
            continue
        output = item.get("output", "")
        task = item.get("task", "")
        # Symbols mentioned in task are considered covered if the specialist succeeded
        if output and '"error"' not in output[:200]:
            covered.update(_SYMBOL_PATTERN.findall(task))
            # Also extract from structured signal outputs
            try:
                out_parsed = json.loads(output)
                if isinstance(out_parsed, dict):
                    signals = out_parsed.get("signals", [])
                    if isinstance(signals, list):
                        for sig in signals:
                            if isinstance(sig, dict):
                                sym = sig.get("symbol", "")
                                if sym:
                                    covered.add(str(sym).strip())
            except (json.JSONDecodeError, TypeError):
                # Markdown report — extract 6-digit codes from output
                covered.update(_SYMBOL_PATTERN.findall(output[:5000]))
    return covered


def _build_provenance_footer(tool_calls_log: list[tuple[str, str]], *, include_tool_names: bool = True) -> str:
    """Build a data-provenance footer from tool calls made during this turn."""
    if not tool_calls_log:
        return ""
    tools_used = []
    providers = set()
    latest_ts = None
    from trade_compass_agent.runtime.tools.short_stock_review import TOOL as STOCK_REVIEW_TOOL

    for tool_name, result in tool_calls_log:
        if tool_name == STOCK_REVIEW_TOOL:
            continue
        if tool_name not in tools_used:
            tools_used.append(tool_name)
        try:
            payload = json.loads(result)
            if isinstance(payload, dict):
                if tool_name == "batch_get_bars":
                    for item in (payload.get("results") or {}).values():
                        if _has_bar_evidence(item):
                            if item.get("source"):
                                providers.add(str(item["source"]))
                            ts = item.get("as_of")
                            if ts and (latest_ts is None or str(ts) > latest_ts):
                                latest_ts = str(ts)
                prov = payload.get("provider") or payload.get("provider_name")
                if prov:
                    providers.add(str(prov))
                ts = payload.get("timestamp")
                if ts and (latest_ts is None or str(ts) > latest_ts):
                    latest_ts = str(ts)
        except (json.JSONDecodeError, AttributeError):
            pass
    if not tools_used:
        return ""
    parts = []
    if providers:
        parts.append(f"数据来源：{', '.join(sorted(providers))}")
    if latest_ts:
        parts.append(f"数据时间：{latest_ts[:16]}")
    if include_tool_names:
        parts.append(f"工具：{', '.join(tools_used)}")
    return "\n\n---\n" + " | ".join(parts) if parts else ""
