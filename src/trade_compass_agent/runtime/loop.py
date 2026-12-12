from __future__ import annotations

import json
import time
from datetime import datetime
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from uuid import uuid4

from trade_compass_agent.config import AppConfig, load_app_config
from trade_compass_agent.runtime.exceptions import AttachmentInputError, AgentTurnError, LLMIncompleteResponseError, ModelRateLimited, TurnInterruptedError
from trade_compass_agent.runtime.activity_events import (
    build_tool_end_payload,
    build_tool_start_payload,
)
from trade_compass_agent.llm.providers import ChatMessage, LLMExecutionCancelled, create_chat_client, is_lmstudio_qwen
from trade_compass_agent.llm.usage import llm_usage_context
from trade_compass_agent.runtime.context import ContextBuilder, _sanitize_tool_calls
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
from trade_compass_agent.runtime.learning import curate_turn_insight
from trade_compass_agent.runtime.mcp.client import get_mcp_registry
from trade_compass_agent.runtime.tools.registry import PARALLEL_SAFE_TOOLS, ToolRegistry
from trade_compass_agent.runtime.tools.research_tasks import RESEARCH_TASK_NAMES
from trade_compass_agent.runtime.types import TurnEvent, TurnResponse, TurnSection
from trade_compass_agent.runtime.background_review import ReviewNudgeTracker, spawn_background_review, is_committed_mutation, resume_background_reviews
from trade_compass_agent.memory.memory_store import MemoryStore
from trade_compass_agent.memory.skill_store import SkillStore
from trade_compass_agent.memory.observation_store import ObservationStore
from trade_compass_agent.memory.capture_hooks import should_capture, extract_summary
from trade_compass_agent.memory.session_summary_store import SessionSummaryStore
from trade_compass_agent.memory.consolidation import ConsolidationWorker, shared_consolidation_worker


import logging
import re

logger = logging.getLogger(__name__)

_MAX_PARALLEL_WORKERS = 6
_PARALLEL_TOOL_TIMEOUT_SECONDS = 15.0
_BATCH_TOOL_TIMEOUT_SECONDS = 60.0
_SEARCH_TOOL_TIMEOUT_SECONDS = 40.0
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


def _execute_tool_calls(
    tool_calls,
    tools: ToolRegistry,
    is_cancelled: Callable[[], bool] | None,
    prior_tool_results=(),
    reference_date=None,
    memory_report=None,
    on_receipt=None,
    *,
    on_start=None,
    on_finish=None,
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

    def _run_parallel(tc):
        if on_start:
            on_start(tc)
        try:
            result = run_with_timeout(
                lambda: tools.execute(tc.name, tc.arguments),
                timeout=_SEARCH_TOOL_TIMEOUT_SECONDS if tc.name in {"web_search", "search_x", "search_x_kol"} else _PARALLEL_TOOL_TIMEOUT_SECONDS,
                description=f"tool:{tc.name}",
            )
        except TimeoutError as exc:
            args = json.loads(tc.arguments) if isinstance(tc.arguments, str) else tc.arguments or {}
            result = json.dumps({"error": str(exc), "timed_out": True,
                **{k: args[k] for k in ("symbol", "query", "timeframe") if k in args}}, ensure_ascii=False)
        return tc.id, result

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
                if on_finish:
                    on_finish(futures[future], result)
    else:
        for _, tc in parallel:
            if is_cancelled and is_cancelled():
                break
            tc_id, result = _run_parallel(tc)
            results[tc_id] = result
            if on_finish:
                on_finish(tc, result)

    if on_receipt:
        for _, tc in parallel:
            if tc.id in results:
                on_receipt(tc, results[tc.id])

    for _, tc in sequential:
        if is_cancelled and is_cancelled():
            break
        if on_start:
            on_start(tc)
        execution_arguments = tc.arguments
        memory_verification = None
        if tc.name == "write_memory" and memory_report is not None:
            try:
                arguments = json.loads(tc.arguments) if isinstance(tc.arguments, str) else dict(tc.arguments)
            except (ValueError, TypeError):
                arguments = {}
            if isinstance(arguments.get("content"), str) and arguments["content"].strip():
                evidence = [*prior_tool_results, *((call.name, results[call.id]) for call in tool_calls if call.id in results)]
                publication = memory_report(arguments["content"], evidence)
                memory_verification = publication.verification
                if memory_verification["status"] != "complete":
                    results[tc.id] = json.dumps({"error": "记忆尚未通过核验，未保存", "fact_check_failed": True,
                        "scope": arguments.get("scope", ""), "verification": memory_verification,
                        "issues": [row["message"] for row in memory_verification["findings"]]}, ensure_ascii=False)
                    if on_receipt:
                        on_receipt(tc, results[tc.id])
                    if on_finish:
                        on_finish(tc, results[tc.id])
                    continue
                execution_arguments = json.dumps({**arguments, "content": publication.text}, ensure_ascii=False)
        if tc.name in {"batch_get_bars", "batch_get_fundamentals", "batch_search_news"}:
            try:
                results[tc.id] = run_with_timeout(
                    lambda tc=tc: tools.execute(tc.name, tc.arguments),
                    _BATCH_TOOL_TIMEOUT_SECONDS, f"tool:{tc.name}",
                )
            except TimeoutError as exc:
                results[tc.id] = json.dumps({"error": str(exc), "timed_out": True}, ensure_ascii=False)
            if on_receipt:
                on_receipt(tc, results[tc.id])
        else:
            try:
                results[tc.id] = tools.execute(tc.name, execution_arguments)
            except BaseException:
                if on_receipt and tc.name in {"place_paper_trade", "batch_paper_trades", "write_memory"}:
                    on_receipt(tc, json.dumps({"error": "操作中断，结果待核对", "execution_unconfirmed": True}))
                raise
            if memory_verification:
                try:
                    receipt = json.loads(results[tc.id])
                    if isinstance(receipt, dict):
                        results[tc.id] = json.dumps({**receipt, "verification": memory_verification}, ensure_ascii=False)
                except (ValueError, TypeError):
                    pass
            if on_receipt:
                on_receipt(tc, results[tc.id])
        if on_finish:
            on_finish(tc, results[tc.id])

    for tc in tool_calls:
        if tc.id not in results:
            results[tc.id] = json.dumps({"error": "cancelled", "status": "not_submitted", "execution_started": False}, ensure_ascii=False)

    return results


@dataclass
class AgentLoop:
    config: AppConfig
    stack: MarketStack
    session_store: SessionStore
    on_event: Callable[[TurnEvent], None] | None = None
    activity_snapshot: Callable[[str], dict | None] | None = field(default=None, kw_only=True)
    memory_actor: str = "agent"
    skill_actor: str = "agent"
    report_date: str | None = None
    planning_reference_date: str | None = None
    initial_portfolio: dict | None = None
    verify_report_grounding: bool = False
    initial_evidence: list[tuple[str, str]] = field(default_factory=list)
    initial_tool_messages: list[ChatMessage] = field(default_factory=list)
    initial_findings: list[dict] = field(default_factory=list)
    report_run_id: str = ""
    report_task: str | None = None
    capture_task_report_completion: bool = False
    premarket_report: bool = False
    premarket_timing: bool = False
    structured_output: bool = False
    output_issues: Callable[[str], list[str]] | None = None
    weekly_strategy_report: bool = False
    _tools: ToolRegistry = field(init=False)
    _event_seq: int = field(init=False, default=0)
    _nudge: ReviewNudgeTracker = field(init=False)
    _memory_store: MemoryStore = field(init=False)
    _skill_store: SkillStore = field(init=False)
    _obs_store: ObservationStore = field(init=False)
    _session_summaries: SessionSummaryStore = field(init=False)
    _consolidation: ConsolidationWorker = field(init=False)

    bot_context: object | None = None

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
        if self.on_event:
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
        turn_count = sum(1 for m in session.messages if m.role == "user")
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
        is_cancelled: Callable[[], bool] | None = None,
    ) -> TurnResponse:
        from contextlib import nullcontext
        from trade_compass_agent.llm.native_session import native_session_guard
        from trade_compass_agent.llm.providers import llm_request_deadline

        if session_id:
            from trade_compass_agent.bots.ownership import bot_sessions
            bot_id = bot_sessions(self.config.data_dir).get(session_id)
            if bot_id and (self.bot_context is None or self.bot_context.claim["bot"]["id"] != bot_id or self.bot_context.claim["session_id"] != session_id):
                raise AgentTurnError("请从对应 Bot 的对话入口继续，保留它的工作范围和历史。", status_code=409)
        resolved_session = self.session_store.get_or_create(session_id)
        guard = (native_session_guard(self.config.data_dir, resolved_session.session_id)
                 if self.config.llm.provider == "codex" else nullcontext())
        budget_guard = (llm_request_deadline(time.monotonic() + self.config.llm.agent_timeout,
                                             is_cancelled=is_cancelled)
                        if self.config.llm.provider == "codex" else nullcontext())
        with guard, budget_guard, llm_usage_context(session_id=resolved_session.session_id):
            self._nudge.bind_session(self.config.data_dir, resolved_session.session_id)
            return self._run_turn(
                message,
                session_id=resolved_session.session_id,
                attachments=attachments,
                turn_id=turn_id,
                is_cancelled=is_cancelled,
            )

    def _run_turn(
        self,
        message: str,
        *,
        session_id: str | None = None,
        attachments: list[dict] | None = None,
        turn_id: str | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> TurnResponse:
        from trade_compass_agent.llm.native import NativeAgentClient

        def _check_cancelled() -> None:
            if is_cancelled and is_cancelled():
                raise TurnInterruptedError(final_text)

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
        context = ContextBuilder(
            memory_dir=self.config.memory_dir,
            skills=skills,
            skills_config=skills_cfg,
            memory_store=self._memory_store,
            scoped_memory_dir=self.bot_context.private_memory_root if self.bot_context else None,
            system_override=self.bot_context.coordination_system(self.config) if self.bot_context else None,
            rules_enabled=self.config.rules.enabled,
            rules_char_limit=self.config.rules.char_limit,
            compression_config=self.config.context_compression,
            trading_policy="\n本 Bot 仅有研究权限，不具备交易授权。" if self.bot_context else build_trading_policy(
                autonomous_trading_enabled,
                interactive=self.memory_actor == "agent",
            ),
        )
        session = self.session_store.get_or_create(session_id)
        from trade_compass_agent.llm.native_session import NativeConversation
        native_conversation = None
        buffer_answer = session.session_id.startswith("scheduler-") or self.verify_report_grounding
        if turn_id:
            self._emit(
                "turn_started",
                {"turn_id": turn_id, "session_id": session.session_id},
            )
        parsed_attachments = parse_attachments(attachments)
        attachment_evidence = [("user_statement", json.dumps({"content": att.content}, ensure_ascii=False))
                               for att in parsed_attachments if att.type == "text" and isinstance(att.content, str)]
        buffer_answer |= bool(attachment_evidence)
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
        history = [m.to_chat_message() for m in self.session_store.load_context(session)]
        if not isinstance(client, NativeAgentClient):
            # A provider switch must retain access to native-uploaded evidence
            # through the existing vision tools, including text-only backends.
            history = [replace(m, content=m.content + "\n\n" + "\n".join(
                f"[附件·图片保存于 {path}，可使用image_analyze读取]" for path in m.image_paths))
                if m.image_paths else m for m in history]
        self._tools.set_trade_context(
            message, attachments=enriched[len(message.strip()):].strip() if attachments else "",
            previous_reply=next((m.content for m in reversed(history) if m.role == "assistant" and m.content), ""),
            request_id=turn_id,
        )
        model_request = enriched
        if self.capture_task_report_completion:
            from trade_compass_agent.runtime.report_publication import TASK_REPORT_STATUS_INSTRUCTION
            model_request += TASK_REPORT_STATUS_INSTRUCTION
        messages = context.build_messages(history, model_request)
        messages.extend(self.initial_tool_messages)

        # Phase 0: token budget check — Phase 1 trim (in ContextBuilder) + Phase 2 summarize
        window = getattr(client, "context_window", None)
        reserve = getattr(client, "response_token_limit", 0)
        _budget = TokenBudget(self.config, context_window=window,
                              output_reserve=reserve if type(reserve) is int else 0)
        def compact_context(*, in_turn, request_tools):
            nonlocal messages
            if _budget.enabled:
                measured = None
                if str(getattr(client, "name", "")).startswith("lmstudio"):
                    counter = getattr(client, "measure_input_tokens", None)
                    if callable(counter):
                        measured = counter(messages, tools=request_tools)
                _est_tokens = measured.input_tokens if measured is not None else _budget.estimate(
                    messages, tools_schemas=request_tools,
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
                                           autonomous_trading_enabled=autonomous_trading_enabled)

        sections: list[TurnSection] = []
        final_text = ""
        published_response = None
        max_rounds = self.config.agent.max_tool_rounds
        incomplete_reason = ""
        tool_calls_log: list[tuple[str, str]] = []

        def record_tool_effects(name: str, arguments: str, result: str) -> None:
            nonlocal incomplete_reason
            try:
                payload = json.loads(result)
                candidates = [payload]
                if name == "dispatch_specialists" and isinstance(payload, dict):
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
            section = _section_from_tool(name, result)
            if section and not buffer_answer:
                sections.append(section)
                self._emit("section", _section_to_dict(section))

        def native_delta(chunk: str) -> None:
            nonlocal final_text
            final_text += chunk
            if not buffer_answer:
                self._emit("delta", {"text": chunk})

        tool_started: dict[str, tuple[str, float]] = {}

        def start_tool(tc):
            activity_id = uuid4().hex
            tool_started[tc.id] = activity_id, time.monotonic()
            self._emit("tool_start", {
                **build_tool_start_payload(tc.name, tc.arguments),
                "activity_id": activity_id,
            })

        def finish_tool(tc, result):
            activity_id, started = tool_started.pop(tc.id)
            self._emit("tool_end", {
                **build_tool_end_payload(tc.name, started, result),
                "activity_id": activity_id,
            })

        def activity_metadata(outcome: str) -> dict:
            if not self.activity_snapshot:
                return {}
            snapshot = self.activity_snapshot(outcome)
            return {"turn_id": turn_id, **({"turn_activity": snapshot} if snapshot else {})}

        def read_only_report_call(system, user):
            _check_cancelled()
            review_messages = [ChatMessage(role="system", content=system), ChatMessage(role="user", content=user)]
            counter = getattr(client, "measure_input_tokens", None)
            measured = counter(review_messages) if callable(counter) else None
            tokens = measured.input_tokens if measured is not None else _budget.estimate(review_messages)
            limit = _budget.context_budget
            if measured is not None and measured.context_window > 0:
                limit = min(limit, max(0, measured.context_window - (reserve if type(reserve) is int else 0)))
            if tokens > limit:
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

        def validate_memory(content, evidence):
            from trade_compass_agent.llm.providers import check_execution_active
            from trade_compass_agent.runtime.report_publication import publish_report, persist_publication
            def active():
                _check_cancelled()
                check_execution_active()
            # Scheduling instructions are not evidence. Only this turn's trade
            # tools can supply execution records, never the draft or a ledger read.
            scheduled = self.memory_actor == "scheduler"
            sources = evidence if scheduled else [("user_statement", json.dumps({"content": message})), *evidence]
            operations = [(name, raw) for name, raw in evidence
                          if name in {"place_paper_trade", "batch_paper_trades"}] if scheduled else []
            publication = publish_report(task="仅保留拟保存记忆的含义和必要依据，不扩展结论范围：\n" + content,
                draft=content, tool_results=sources, current_tool_results=operations,
                run_scope=f"{session.session_id}:memory:{uuid4().hex}", run_id=self.report_run_id,
                call=read_only_report_call, check_active=active)
            publication.verification.update(persist_publication(self.config.data_dir, publication, check_active=active))
            return publication

        memory_report = validate_memory if self.memory_actor == "scheduler" or self.verify_report_grounding else None

        persisted_receipts = set()

        def persist_receipt(tc, result):
            if tc.id in persisted_receipts:
                return
            persisted_receipts.add(tc.id)
            tool_calls_log.append((tc.name, result))
            if self.bot_context and self.bot_context.claim.get("close_review") and tc.name not in {"bot_decide", "bot_close_observations"}:
                self.bot_context.close_receipts.append((tc.name, result))
            messages.append(ChatMessage(role="tool", content=result, tool_call_id=tc.id, name=tc.name))
            self.session_store.append(session, SessionMessageRecord(
                role="tool", content=result, timestamp=datetime.now(), tool_call_id=tc.id, name=tc.name))

        def terminal_execution():
            from trade_compass_agent.runtime.report_execution import execution_evidence
            from trade_compass_agent.runtime.report_contract import Finding, verification_result
            execution = execution_evidence(tool_calls_log)
            verified = verification_result([*execution.findings, Finding("report", "turn_incomplete", "报告未完成")],
                report="unavailable", execution="unknown" if execution.findings else "completed")
            verified["execution_records"] = execution.records
            return execution.render(), verified

        def native_tool_result(tc, result):
            persist_receipt(tc, result)
            finish_tool(tc, result)
            record_tool_effects(tc.name, tc.arguments, result)
            self._emit("status", {"text": "正在分析已取得的资料…", "phase": "evidence"})

        def requires_publication(name):
            from trade_compass_agent.runtime.report_contract import EVIDENCE_TOOLS, PORTFOLIO_OPERATIONS
            return name in EVIDENCE_TOOLS | PORTFOLIO_OPERATIONS | RESEARCH_TASK_NAMES | {
                "place_paper_trade", "batch_paper_trades", "write_memory", "dispatch_specialists", "task_run_ledger"}

        def native_tool(tc) -> str:
            nonlocal buffer_answer
            _check_cancelled()
            if requires_publication(tc.name):
                buffer_answer = True
            assistant = ChatMessage(role="assistant", tool_calls=[{
                "id": tc.id, "type": "function",
                "function": {"name": tc.name, "arguments": tc.arguments},
            }])
            messages.append(assistant)
            self.session_store.append(session, SessionMessageRecord(
                role="assistant", content="", timestamp=datetime.now(), tool_calls=assistant.tool_calls))
            start_tool(tc)
            result = _execute_tool_calls([tc], self._tools, is_cancelled, tool_calls_log, self.report_date, memory_report, persist_receipt)[tc.id]
            native_tool_result(tc, result)
            return result

        try:
            native = isinstance(client, NativeAgentClient)
            try:
                if native_images:
                    from trade_compass_agent.llm.native_images import save_image
                    user_record.image_paths = [save_image(att.content, att.url, self.config) for att in native_images]
                    messages[-1] = replace(messages[-1], image_paths=list(user_record.image_paths))
                compact_context(in_turn=False, request_tools=None if self.config.agent.max_tool_rounds == 1 else self._tools.schemas)
                if native:
                    # A rewritten application checkpoint must reach the next
                    # native turn instead of retaining stale vendor history.
                    native_conversation = NativeConversation(
                        self.config.data_dir, session.session_id, session.messages,
                        context=self.session_store.load_context(session),
                    )
            finally:
                # Stopping preflight work must not discard the submitted question.
                self.session_store.append(session, user_record)
            _check_cancelled()
            if not session.title:
                user_count = sum(1 for item in session.messages if item.role == "user")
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
            if self.memory_actor == "research" and self._tools.allowed_symbols:
                # Research identity is mandatory, not a model-selected step.
                # Use the existing bounded tool path and current-turn receipts
                # so both API and native models see the same actual evidence.
                from trade_compass_agent.llm.providers import ToolCall
                native_tool(ToolCall(
                    id=f"research-identity-{uuid4().hex}", name="sina_realtime_quote",
                    arguments=json.dumps({"symbols": ",".join(sorted(self._tools.allowed_symbols))}),
                ))
                _check_cancelled()
            if native:
                self._emit("status", {"text": "思考中…", "phase": "model"})
                completion = client.run_agent(
                    messages, tools=self._tools.schemas, execute_tool=native_tool,
                    on_delta=native_delta, is_cancelled=is_cancelled,
                    on_tool_interrupted=native_tool_result,
                    conversation=native_conversation,
                )
                final_text = completion.content or ""
                incomplete_reason = completion.incomplete_reason or incomplete_reason
                if self.bot_context and self.bot_context.claim["purpose"] == "work" and (
                    (self.bot_context.action and not incomplete_reason)
                    or getattr(self.bot_context, "pending_experiment", None)
                ):
                    from trade_compass_agent.bots.context import BotCheckpoint
                    raise BotCheckpoint(tool_calls_log, self.bot_context.action)
            for _round in range(0 if native else max_rounds):
                _check_cancelled()
                is_last_round = (_round == max_rounds - 1)
                if _round:
                    compact_context(in_turn=True, request_tools=None if is_last_round else self._tools.schemas)
                    _check_cancelled()
                self._emit("status", {"text": "思考中…", "phase": "evidence" if tool_calls_log else "model"})

                def _on_delta(chunk: str) -> None:
                    nonlocal final_text
                    final_text += chunk
                    if not buffer_answer:
                        self._emit("delta", {"text": chunk})

                try:
                    completion = client.stream_complete(
                        messages,
                        tools=None if is_last_round else self._tools.schemas,
                        on_delta=_on_delta,
                        is_cancelled=is_cancelled,
                    )
                except LLMIncompleteResponseError:
                    final_text = ""
                    break
                _check_cancelled()
                effective_tool_calls = completion.tool_calls
                if not effective_tool_calls and completion.content and not is_last_round:
                    cleaned, dsml_calls = _parse_dsml_tool_calls(completion.content)
                    valid_names = {
                        s.get("function", s).get("name", "")
                        for s in self._tools.schemas
                    }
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
                if effective_tool_calls:
                    if any(requires_publication(tc.name) for tc in effective_tool_calls):
                        buffer_answer = True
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
                        ),
                    )
                    final_text = ""
                    results_by_id = _execute_tool_calls(
                        completion.tool_calls,
                        self._tools,
                        is_cancelled,
                        tool_calls_log,
                        self.report_date,
                        memory_report,
                        persist_receipt,
                        on_start=start_tool,
                        on_finish=finish_tool,
                    )
                    tool_batch_timed_out = False
                    for tc in completion.tool_calls:
                        result = results_by_id[tc.id]
                        try:
                            tool_batch_timed_out = tool_batch_timed_out or bool(
                                json.loads(result).get("timed_out")
                            )
                        except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
                            pass
                        persist_receipt(tc, result)
                        record_tool_effects(tc.name, tc.arguments, result)
                    if self.bot_context and self.bot_context.claim["purpose"] == "work":
                        from trade_compass_agent.bots.context import BotCheckpoint
                        raise BotCheckpoint(tool_calls_log, self.bot_context.action)
                    if self.bot_context and self.bot_context.action and self.bot_context.action.text:
                        final_text = self.bot_context.action.text
                        break
                    if tool_batch_timed_out:
                        self._emit("status", {"text": "部分数据源超时，基于已有结果整理结论…", "phase": "summary"})
                        break
                    continue

                raw_final = (completion.content or "").strip()
                if (_round == 0 and max_rounds >= 3 and session.session_id.startswith("scheduler-")
                        and any(m.role == "tool" for m in session.messages) and not tool_calls_log and not self.initial_evidence):
                    # A repeated scheduled run has no current execution record.
                    # Reconsider once inside the existing round/deadline budget.
                    # No tool has run, so this cannot replay this turn's writes.
                    messages.extend([ChatMessage(role="assistant", content=raw_final), ChatMessage(role="system", content=(
                        "本次独立执行尚无任何工具记录。先前会话的取数与成交只代表历史运行。"
                        "请重新判断当前任务是否需要本轮取数或检查；需要则调用相应工具，不能把旧报告作为本次执行结果。"
                        "不要重放历史写操作；若本次任务确实无需工具，可直接回答。"))])
                    final_text = ""
                    continue
                final_text, _leftover = _parse_dsml_tool_calls(raw_final)
                if _leftover:
                    logger.warning("Stripped %d unparsable DSML tool call(s) from final text", len(_leftover))
                break

            if not final_text:
                _check_cancelled()
                self._emit("status", {"text": "整理已有工具结果…", "phase": "summary"})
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
                    if not buffer_answer:
                        self._emit("delta", {"text": chunk})

                try:
                    if is_lmstudio_qwen(getattr(client, "name", ""), getattr(client, "model", "")):
                        from trade_compass_agent.runtime.report_quality import report_portfolio_facts
                        summary_messages = [
                            ChatMessage(role="system", content=(
                                "你是执行报告整理器。仅依据给定任务和真实工具结果生成最终报告。"
                                "没有成交回执时必须明确本轮未成交，不得编造工具调用、交易或trade_id。"
                                "分别报告账户本金和当前可用现金；可用现金合计以portfolio_facts.total_available_cash为准，不得用本金额度替代。"
                                "该现金合计为null时须标注未确认，不能填零或其他确定金额。"
                                "数据不足则明确缺口；遵守原系统规则。\n" + messages[0].content
                            )),
                            ChatMessage(role="user", content=json.dumps({
                                "task": message, "tool_results": tool_calls_log,
                                "portfolio_facts": report_portfolio_facts(tool_calls_log),
                                "instruction": force_prompt.content,
                            }, ensure_ascii=False)),
                        ]
                        completion = client.stream_complete(
                            summary_messages, tools=None, on_delta=_on_forced_delta, is_cancelled=is_cancelled,
                        )
                    else:
                        completion = client.stream_complete(
                            [*messages, force_prompt], tools=None,
                            on_delta=_on_forced_delta, is_cancelled=is_cancelled,
                        )
                    _check_cancelled()
                    raw_forced = (completion.content or forced_text).strip()
                    final_text, _leftover = _parse_dsml_tool_calls(raw_forced)
                    if _leftover:
                        logger.warning(
                            "Stripped %d unparsable DSML tool call(s) from forced final text",
                            len(_leftover),
                        )
                except Exception as exc:
                    if self.bot_context and isinstance(exc, ModelRateLimited):
                        raise
                    logger.exception("Forced final summary failed after tool round limit")

            if not final_text:
                incomplete_reason = incomplete_reason or "未生成最终答复"
                final_text = TOOL_ROUND_LIMIT_MESSAGE

            from trade_compass_agent.runtime.report_quality import assess_data_quality
            def review_call(system, user):
                return read_only_report_call(system, user)

            publication = None
            verification = {}
            report_evidence = [*self.initial_evidence, *attachment_evidence, *tool_calls_log]
            gold_has_gaps = False
            if self.bot_context and (self.bot_context.action is None
                    or self.bot_context.action.kind in {"reply", "finish_work"}):
                from trade_compass_agent.bots.gold_report import finish_gold_review

                rendered, gold_has_gaps = finish_gold_review(
                    final_text, report_evidence, read_only_report_call, _check_cancelled,
                )
                self.bot_context.gold_review_delivered = rendered != final_text
                final_text = rendered
            from trade_compass_agent.llm.providers import check_execution_active

            def publication_active():
                _check_cancelled()
                check_execution_active()

            if self.verify_report_grounding and not self.structured_output:
                self._emit("status", {"text": "正在核对报告与数据来源…", "phase": "verification"})
                from trade_compass_agent.runtime.report_publication import portfolio_account_labels, publish_report

                publication = publish_report(
                    task=self.report_task or message, draft=final_text, tool_results=report_evidence,
                    run_scope=f"{session.session_id}:{turn_id or uuid4().hex}",
                    run_id=self.report_run_id, current_tool_results=tool_calls_log,
                    call=review_call, check_active=publication_active,
                    premarket=self.premarket_report, weekly_strategy=self.weekly_strategy_report,
                    premarket_timing=self.premarket_timing,
                    portfolio_account_names=portfolio_account_labels(self.config.data_dir, report_evidence)
                    if self.bot_context else None,
                )
            elif not self.structured_output:
                from trade_compass_agent.runtime.report_publication import publish_task_report

                publication = publish_task_report(
                    draft=final_text, tool_results=report_evidence, run_scope=f"{session.session_id}:{turn_id or uuid4().hex}",
                    run_id=self.report_run_id, current_tool_results=tool_calls_log, check_active=publication_active,
                    capture_completion=self.capture_task_report_completion,
                )
            elif self.structured_output and self.output_issues:
                # Machine-readable specialist output belongs to its domain schema.
                # Never reinterpret its JSON strings as natural-language trade claims.
                for attempt in range(3):
                    issues = self.output_issues(final_text)
                    if not issues:
                        break
                    if attempt == 2:
                        raise AgentTurnError("结构化结果未通过数据契约校验：" + "; ".join(issues))
                    final_text = read_only_report_call(
                        "只修复所给结构化结果的契约错误，保留有效内容与真实缺口；不得执行操作或补造证据。",
                        json.dumps({"task": message, "document": final_text, "issues": issues,
                                    "receipts": report_evidence}, ensure_ascii=False))
            if publication is not None:
                final_text = publication.text
                verification = publication.verification
            initial_data = ([("analyze_portfolio", json.dumps(self.initial_portfolio))]
                            if self.initial_portfolio is not None else [])
            data_tool_calls = [(name, raw) for name, raw in tool_calls_log if name not in RESEARCH_TASK_NAMES and name != "bot_decide"]
            quality = assess_data_quality([*initial_data, *data_tool_calls], planning_reference_date=self.planning_reference_date)
            quality.degraded |= gold_has_gaps
            data_warnings = list(quality.warnings)
            if publication is not None:
                from trade_compass_agent.runtime.report_contract import Finding, incomplete, verification_result
                findings = [*verification["findings"], *self.initial_findings]
                findings.extend(quality.findings)
                if incomplete_reason:
                    findings.append(asdict(Finding("execution", "execution_incomplete", incomplete_reason)))
                verification = verification_result(
                    findings, report=verification["report"],
                    execution="incomplete" if incomplete_reason else verification["execution"],
                    data="insufficient" if (gold_has_gaps or quality.degraded or verification["data"] != "available"
                                            or any(finding["category"] == "data" for finding in self.initial_findings)) else "available",
                    review_status=verification["review_status"],
                    rejected_items=verification.get("rejected_items", ()),
                )
                verification["execution_records"] = publication.artifact["execution_records"]
                quality.degraded |= incomplete(verification)
                publication.verification = verification
                publication.artifact["verification"] = verification
                quality.warnings = list(dict.fromkeys([*quality.warnings, *(f["message"] for f in findings)]))
                data_warnings = [warning for warning in data_warnings if warning not in publication.data_warnings]
            if data_warnings and not self.structured_output:
                final_text += "\n\n数据可用性：\n" + "\n".join(f"- {w}" for w in data_warnings)
            if self.initial_findings and publication is not None:
                final_text += "\n\n待核实事项：\n" + "\n".join(f"- {f['message']}" for f in self.initial_findings)
            if quality.execution_warnings and not self.structured_output and publication is None:
                final_text += "\n\n未成交记录：\n" + "\n".join(f"- {w}" for w in quality.execution_warnings)
            if incomplete_reason:
                quality.degraded = True
                quality.warnings.append(incomplete_reason)
                if not self.structured_output:
                    final_text += "\n\n" + incomplete_reason
            if not self.structured_output and not self.verify_report_grounding:
                final_text += _build_provenance_footer(data_tool_calls) or ""
            if publication is not None:
                from trade_compass_agent.runtime.report_publication import persist_publication

                publication.artifact["published_text"] = final_text
                verification.update(persist_publication(
                    self.config.data_dir, publication, check_active=publication_active))
            if buffer_answer:
                self._emit("delta", {"text": final_text})

            section_payload = [_section_to_dict(s) for s in sections]
            _check_cancelled()
            check_execution_active()
            self.session_store.append(
                session,
                SessionMessageRecord(
                    role="assistant",
                    content=final_text,
                    timestamp=datetime.now(),
                    sections=section_payload or None,
                    verification=verification or None,
                    metadata=activity_metadata("partial" if quality.degraded else "done"),
                ),
            )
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
            if native_conversation:
                native_conversation.commit(session.messages, context=self.session_store.load_context(session))
            if not quality.degraded and self.bot_context is None:
                from trade_compass_agent.llm.providers import llm_request_deadline
                try:
                    with llm_request_deadline(time.monotonic() + self.config.llm.timeout,
                                              is_cancelled=is_cancelled):
                        _check_cancelled()
                        curate_turn_insight(config=self.config, user_message=message, response=response)
                        _check_cancelled()
                except LLMExecutionCancelled:
                    _check_cancelled()  # User stop is distinct from parent workflow expiry.
                    raise
                except TurnInterruptedError:
                    raise
                except Exception as exc:
                    _check_cancelled()
                    check_execution_active()
                    logger.warning("Learning archive failed after publication (%s)", type(exc).__name__)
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
        except (TurnInterruptedError, LLMExecutionCancelled) as exc:
            if isinstance(exc, LLMExecutionCancelled) and not (is_cancelled and is_cancelled()):
                if published_response is None:
                    execution_text, terminal_verification = terminal_execution()
                    self.session_store.append(session, SessionMessageRecord(
                        role="assistant", content="任务已超时或停止，已有记录已保留。" + execution_text,
                        timestamp=datetime.now(), verification=terminal_verification,
                        metadata=activity_metadata("failed")))
                raise
            section_payload = [_section_to_dict(s) for s in sections]
            if published_response is not None:
                # The main answer already exists in history and its native cursor.
                # Stopping auxiliary learning must not append a second copy of it.
                response = replace(published_response, interrupted=True)
                self._update_session_summary(session, tool_calls_log, final_text)
            else:
                execution_text, terminal_verification = terminal_execution()
                summary = (_interrupt_summary("") + execution_text if buffer_answer
                           else _interrupt_summary(getattr(exc, "partial", "") or final_text) + execution_text)
                self.session_store.append(
                    session,
                    SessionMessageRecord(
                        role="assistant",
                        content=summary,
                        timestamp=datetime.now(),
                        sections=section_payload or None,
                        verification=terminal_verification,
                        metadata=activity_metadata("stopped"),
                    ),
                )
                response = TurnResponse(
                    session_id=session.session_id,
                    summary=summary,
                    sections=sections,
                    turn_id=turn_id,
                    interrupted=True,
                    degraded=True,
                    verification=terminal_verification,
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
            from trade_compass_agent.bots.context import BotCheckpoint
            if isinstance(exc, BotCheckpoint):
                raise
            error_summary = str(exc) if isinstance(exc, AttachmentInputError) else f"分析过程中出现错误：{type(exc).__name__}"
            execution_text, terminal_verification = terminal_execution()
            error_summary += execution_text
            self.session_store.append(
                session,
                SessionMessageRecord(
                    role="assistant",
                    content=error_summary,
                    timestamp=datetime.now(),
                    verification=terminal_verification,
                    metadata=activity_metadata("failed"),
                ),
            )
            raise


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
    return d


def _section_from_tool(tool_name: str, result: str) -> TurnSection | None:
    if tool_name == "get_bars":
        return _compact_bars_summary(result)
    if tool_name == "get_market_pulse":
        return _compact_pulse_summary(result)
    if tool_name == "kline_forecast":
        return _compact_forecast_summary(result)
    return None


def _compact_bars_summary(result: str) -> TurnSection | None:
    try:
        payload = json.loads(result)
    except json.JSONDecodeError:
        return None
    if isinstance(payload, dict) and payload.get("error"):
        return None
    symbol = str(payload.get("symbol") or "")
    timeframe = str(payload.get("timeframe") or "1d")
    count = payload.get("count")
    bars = payload.get("bars") or []
    if not bars:
        return None
    latest = bars[-1]
    close = latest.get("close")
    if close is None:
        return None
    count_text = f"{count} 根" if isinstance(count, int) else f"{len(bars)} 根"
    return TurnSection(
        title=f"{symbol} 行情" if symbol else "行情",
        content=f"{symbol} {timeframe} {count_text}，最新收盘 {close}",
        symbols=[symbol] if symbol else [],
        kind="summary",
    )


def _compact_pulse_summary(result: str) -> TurnSection | None:
    try:
        payload = json.loads(result)
    except json.JSONDecodeError:
        return None
    if isinstance(payload, dict) and payload.get("error"):
        return None
    parts: list[str] = []
    limit_up = payload.get("limit_up") or {}
    count = limit_up.get("count")
    if isinstance(count, int):
        parts.append(f"涨停 {count} 家")
    sectors = payload.get("sectors") or []
    if sectors:
        top = sectors[0]
        name = top.get("name")
        change = top.get("change_pct")
        if name is not None and change is not None:
            parts.append(f"领涨 {name} {change:+.2f}%")
    if not parts:
        return None
    return TurnSection(title="市场脉搏", content="，".join(parts), kind="summary")


def _compact_forecast_summary(result: str) -> TurnSection | None:
    try:
        payload = json.loads(result)
    except json.JSONDecodeError:
        return None
    if isinstance(payload, dict) and payload.get("error"):
        return None
    symbol = str(payload.get("symbol") or "")
    if not symbol:
        return None
    summary = payload.get("forecast_summary") or {}
    change_pct = summary.get("change_pct", 0)
    direction = summary.get("direction", "sideways")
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
    )


# Legacy offline diagnostics; never used as a publication or execution gate.
_DIRECTIONAL_PATTERN = re.compile(
    r"(买入|卖出|加仓|减仓|建仓|清仓|做多|做空|追涨|抄底|建议介入|可以买|适合买|建议卖)",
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
            _build_provenance_footer(tool_calls_log)) if part]


def _check_data_gap(final_text: str, tool_calls_log: list[tuple[str, str]]) -> str | None:
    """If directional advice is given without supporting get_bars data, return a warning."""
    if not _DIRECTIONAL_PATTERN.search(final_text):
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
        try:
            out_parsed = json.loads(output)
        except (ValueError, TypeError):
            out_parsed = None
        if item.get("error") or isinstance(out_parsed, dict) and (
            out_parsed.get("error") or out_parsed.get("incomplete_reason")
            or out_parsed.get("status") == "needs_review"
        ):
            continue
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


def _build_provenance_footer(tool_calls_log: list[tuple[str, str]]) -> str:
    """Build a data-provenance footer from tool calls made during this turn."""
    if not tool_calls_log:
        return ""
    tools_used = []
    providers = set()
    latest_ts = None
    for tool_name, result in tool_calls_log:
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
    parts.append(f"工具：{', '.join(tools_used)}")
    return "\n\n---\n" + " | ".join(parts)
