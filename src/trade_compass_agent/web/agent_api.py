from __future__ import annotations

import asyncio
import base64
import binascii
import json
import queue
import threading
import uuid
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

from trade_compass_agent.command_catalog import command_catalog
from trade_compass_agent.config import AppConfig, load_app_config
from trade_compass_agent.llm.providers import LLMExecutionCancelled
from trade_compass_agent.ops.audit import JsonAuditLog
from trade_compass_agent.ops.session_cleanup import SCHEDULER_SESSION_PREFIX
from trade_compass_agent.runtime.exceptions import AgentTurnError, AgentUnavailableError
from trade_compass_agent.runtime.loop import AgentLoop
from trade_compass_agent.runtime.market_stack import MarketStack
from trade_compass_agent.runtime.session import SessionStore
from trade_compass_agent.runtime.types import TurnEvent, TurnResponse
from trade_compass_agent.runtime.mcp.loader import load_mcp_config
from trade_compass_agent.runtime.skills import (
    discover_external_skills,
    discover_skills,
    load_agent_skills_config,
)
from trade_compass_agent.runtime.run_trace import TurnTraceWriter, write_run_card
from trade_compass_agent.runtime.stream_buffer import SessionStreamBuffer
from trade_compass_agent.runtime.turn_activity import TurnActivity
from trade_compass_agent.runtime.turn_control import TurnBusyError, get_turn_registry

router = APIRouter(prefix="/agent")


class ConnectionUpdate(BaseModel):
    provider: Literal["codex", "lmstudio", "ollama", "deepseek", "openai",
                      "anthropic", "openrouter", "dashscope", "disabled"]
    model: str = Field(default="", max_length=200)

    @field_validator("model")
    @classmethod
    def model_name(cls, value: str) -> str:
        return value.strip()


@router.get("/connection")
def get_connection():
    from trade_compass_agent.llm.connection import connection_settings
    return connection_settings(load_app_config())


@router.patch("/connection")
def set_connection(body: ConnectionUpdate):
    from trade_compass_agent.config import update_llm_connection
    from trade_compass_agent.llm.connection import connection_settings
    from trade_compass_agent.ops.tick_scheduler import reload_active_scheduler

    config = update_llm_connection(body.provider, body.model)
    # Replace future-task executors; in-flight calls retain their original config.
    reload_active_scheduler()
    return connection_settings(config)


@router.post("/connection/check")
def check_agent_connection():
    from trade_compass_agent.llm.connection import check_connection
    return check_connection(load_app_config())

_stream_subscribers: dict[str, list[queue.Queue[TurnEvent | None]]] = {}
_stream_buffers: dict[str, SessionStreamBuffer] = {}
_stream_lock = threading.Lock()


def _buffer_for_session(session_id: str) -> SessionStreamBuffer:
    with _stream_lock:
        buffer = _stream_buffers.get(session_id)
        if buffer is None:
            buffer = SessionStreamBuffer()
            _stream_buffers[session_id] = buffer
        return buffer


def _format_sse_event(evt: TurnEvent) -> str:
    payload = json.dumps(evt.data, ensure_ascii=False)
    lines = []
    if evt.id:
        lines.append(f"id: {evt.id}")
    lines.append(f"event: {evt.event}")
    lines.append(f"data: {payload}")
    return "\n".join(lines) + "\n\n"


def _resolve_last_event_id(request: Request) -> str | None:
    header = request.headers.get("last-event-id") or request.headers.get("Last-Event-ID")
    if header:
        return header.strip() or None
    query = request.query_params.get("Last-Event-ID")
    if query:
        return query.strip() or None
    return None


class AttachmentPayload(BaseModel):
    type: str
    content: str | None = None
    url: str | None = None
    mime: str | None = None

    @field_validator("type")
    @classmethod
    def validate_type(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in {"text", "url", "image", "pdf"}:
            raise ValueError("attachment type must be text, url, image, or pdf")
        return normalized


class TurnRequest(BaseModel):
    message: str = Field(..., min_length=1)
    session_id: str | None = None
    attachments: list[AttachmentPayload] | None = None
    stream_key: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9-]{12,80}$")
    resume_turn_id: uuid.UUID | None = None


class TurnSectionPayload(BaseModel):
    title: str
    content: str
    specialist: str | None = None
    symbols: list[str] = Field(default_factory=list)
    kind: str | None = None
    forecast_data: dict | None = None
    chart_data: dict | None = None


class TurnResponsePayload(BaseModel):
    session_id: str
    turn_id: str
    summary: str
    sections: list[TurnSectionPayload] = Field(default_factory=list)
    interrupted: bool = False
    warnings: list[str] = Field(default_factory=list)
    degraded: bool = False
    verification: dict = Field(default_factory=dict)
    activity: dict | None = None


class ControlRequest(BaseModel):
    session_id: str = Field(..., min_length=1)
    action: Literal["interrupt"]
    turn_id: str | None = None
    stream_key: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9-]{12,80}$")


class ControlResponsePayload(BaseModel):
    ok: bool
    session_id: str
    turn_id: str | None = None


class SkillPayload(BaseModel):
    name: str
    description: str = ""
    path: str | None = None
    source: str | None = None
    enabled: bool = True


class SkillsResponse(BaseModel):
    skills: list[SkillPayload]


class CommandPayload(BaseModel):
    path: list[str]
    command: str
    summary: str
    category: str
    aliases: list[list[str]] = Field(default_factory=list)
    mutates_state: bool = False
    supports_json: bool = False


class CommandsResponse(BaseModel):
    commands: list[CommandPayload]


class McpServerPayload(BaseModel):
    name: str
    status: str
    transport: str | None = None
    command: str | None = None
    tools: list[str] | None = None
    error: str | None = None


class McpResponse(BaseModel):
    servers: list[McpServerPayload]


class SessionSectionPayload(BaseModel):
    title: str
    content: str
    specialist: str | None = None
    symbols: list[str] = Field(default_factory=list)
    kind: str | None = None
    forecast_data: dict | None = None
    chart_data: dict | None = None


class ToolCallPayload(BaseModel):
    name: str
    arguments: str = ""


class SessionMessagePayload(BaseModel):
    role: str
    content: str
    timestamp: str | None = None
    sections: list[SessionSectionPayload] | None = None
    tool_calls: list[ToolCallPayload] | None = None
    verification: dict | None = None
    turn_id: str | None = None
    activity: dict | None = None


class SessionDetailPayload(BaseModel):
    session_id: str
    title: str | None = None
    updated_at: str
    messages: list[SessionMessagePayload]
    has_active_turn: bool = False
    active_turn_id: str | None = None
    pending_output_turn_id: str | None = None


class SessionMessagePageInfoPayload(BaseModel):
    start_index: int
    total_messages: int
    next_before: int | None = None


class SessionMessagesPagePayload(SessionDetailPayload):
    page: SessionMessagePageInfoPayload


class SessionCreatedPayload(BaseModel):
    session_id: str
    updated_at: str


class SessionListItemPayload(BaseModel):
    session_id: str
    title: str | None = None
    created_at: str
    updated_at: str
    message_count: int
    preview: str | None = None


class SessionUpdateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)


class SessionsListPayload(BaseModel):
    sessions: list[SessionListItemPayload]
    next_cursor: str | None = None


_cached_stack: MarketStack | None = None
_cached_config: AppConfig | None = None
_stack_lock = __import__("threading").Lock()


def _get_cached_stack() -> tuple[AppConfig, MarketStack]:
    global _cached_stack, _cached_config
    config = load_app_config()
    with _stack_lock:
        if (
            _cached_stack is None
            or _cached_config is None
            or _cached_config.data_dir != config.data_dir
            or _cached_config.llm != config.llm
            or _cached_config.context_compression != config.context_compression
        ):
            _cached_config = config
            _cached_stack = MarketStack.from_config(config)
        return _cached_config, _cached_stack


def _session_store() -> SessionStore:
    config = load_app_config()
    return SessionStore(config.data_dir / "agent_sessions")


def _loop_for_session(session_id: str, on_event) -> AgentLoop:
    config, stack = _get_cached_stack()
    return AgentLoop(
        config=config,
        stack=stack,
        session_store=SessionStore(config.data_dir / "agent_sessions"),
        on_event=on_event,
    )


@router.post("/turn", response_model=TurnResponsePayload)
def agent_turn(body: TurnRequest) -> TurnResponsePayload:
    return execute_agent_turn(body)


def _owned_by_bot(store, session_id):
    from trade_compass_agent.bots.ownership import bot_sessions

    return bool(session_id and session_id in bot_sessions(store.path.parent))


def execute_agent_turn(body: TurnRequest, *, reserved_turn_id=None, reserved_cancel=None):
    store = _session_store()
    if _owned_by_bot(store, body.session_id):
        raise HTTPException(409, "此会话由对应 Bot 使用")
    events: list[TurnEvent] = []
    if body.resume_turn_id:
        if body.attachments:
            raise HTTPException(422, "继续回复不能添加新附件")
        if not body.session_id:
            raise HTTPException(422, "继续输出需要原会话")
        session = store.load(body.session_id)
        if session is None:
            raise HTTPException(404, "原会话不存在")
        if _pending_output_turn(store, body.session_id, session.messages, body.message) != str(body.resume_turn_id):
            raise HTTPException(409, "此轮回复已结束或无法继续")
    else:
        session = store.get_or_create(body.session_id)
    session_id = session.session_id
    registry = get_turn_registry()
    turn_id = str(body.resume_turn_id) if body.resume_turn_id else (reserved_turn_id or str(uuid.uuid4()))
    if reserved_turn_id and body.resume_turn_id and reserved_turn_id != turn_id:
        raise HTTPException(409, "执行记录与原轮次不一致")
    stream_key = body.stream_key
    try:
        is_cancelled = reserved_cancel or registry.register(turn_id, session_id, stream_key=stream_key)
    except TurnBusyError as exc:
        raise HTTPException(409, str(exc)) from exc
    trace_writer: TurnTraceWriter | None = None
    started_at = datetime.now(timezone.utc).isoformat()
    activity = TurnActivity(turn_id)
    event_lock = threading.Lock()
    terminal_events: list[TurnEvent] = []

    def finish_activity(outcome: str, data_insufficient: bool = False) -> dict | None:
        with event_lock:
            return activity.finish(outcome, data_insufficient)

    def capture(evt: TurnEvent, *, record_trace: bool = True) -> None:
        with event_lock:
            if terminal_events:
                return
            events.append(evt)
            if record_trace and trace_writer is not None:
                trace_writer.record(evt)
            outcome = {"done": "partial" if evt.data.get("degraded") else "done",
                       "error": "failed", "interrupted": "stopped"}.get(evt.event)
            if outcome:
                verification = evt.data.get("verification") or {}
                snapshot = activity.finish(outcome, verification.get("data") == "insufficient")
            else:
                snapshot = activity.snapshot() if activity.record(evt) else None
            outgoing = []
            if snapshot:
                outgoing.append(TurnEvent(event="activity", data={**snapshot, "stream_key": stream_key}))
            data = {**evt.data, "turn_id": turn_id, "stream_key": stream_key}
            # The session stream owns replay IDs. Loop trace IDs are local to a turn.
            outgoing.append(TurnEvent(event=evt.event, data=data))
            if outcome:
                terminal_events.extend(outgoing)
            else:
                for event in outgoing:
                    _publish_stream(session_id, event)

    def publish_terminal() -> None:
        for event in terminal_events:
            _publish_stream(session_id, event)

    try:
        _buffer_for_session(session_id).clear()
        config = load_app_config()
        trace_writer = TurnTraceWriter(config.data_dir / "runs" / turn_id)
        agent_loop = _loop_for_session(session_id, capture)
        def saved_activity(outcome: str, data_insufficient: bool = False) -> dict | None:
            with event_lock:
                return activity.snapshot(outcome, data_insufficient)

        agent_loop.activity_snapshot = saved_activity
        attachments = [a.model_dump(exclude_none=True) for a in (body.attachments or [])]
        result = agent_loop.run_turn(
            body.message,
            session_id=session_id,
            attachments=attachments or None,
            turn_id=turn_id,
            is_cancelled=is_cancelled,
            **({"resume_output": True} if body.resume_turn_id else {}),
        )
    except AgentUnavailableError as exc:
        capture(TurnEvent(event="error", data={"message": str(exc), "ok": False}), record_trace=False)
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except AgentTurnError as exc:
        capture(TurnEvent(event="error", data={"message": str(exc), "ok": False}), record_trace=False)
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except LLMExecutionCancelled as exc:
        message = "任务已超时或停止，已有记录已保留。"
        capture(TurnEvent(event="error", data={"message": message, "ok": False}))
        raise HTTPException(status_code=504, detail=message) from exc
    except Exception as exc:
        capture(TurnEvent(
            event="error", data={"message": f"Agent turn failed: {exc}", "ok": False}), record_trace=False)
        raise HTTPException(status_code=502, detail=f"Agent turn failed: {exc}") from exc
    finally:
        # The loop has released its session write guard before the terminal
        # stream event enables sending the next turn.
        registry.unregister(turn_id, publish_terminal=publish_terminal)

    write_run_card(
        config.data_dir / "runs",
        turn_id=turn_id,
        session_id=session_id,
        started_at=started_at,
        result=result,
        trace_writer=trace_writer,
    )

    _record_audit_turn(config, turn_id, session_id, body.message, result, events)

    degraded = bool(getattr(result, "degraded", False))
    verification = dict(getattr(result, "verification", {}) or {})
    outcome = "stopped" if result.interrupted else "partial" if degraded else "done"
    return TurnResponsePayload(
        session_id=result.session_id,
        turn_id=turn_id,
        summary=result.summary,
        interrupted=result.interrupted,
        warnings=list(getattr(result, "warnings", []) or []),
        degraded=degraded,
        verification=verification,
        activity=finish_activity(outcome, verification.get("data") == "insufficient"),
        sections=[
            TurnSectionPayload(
                title=s.title,
                content=s.content,
                specialist=s.specialist,
                symbols=list(s.symbols),
                kind=s.kind,
                forecast_data=s.forecast_data,
                chart_data=s.chart_data,
            )
            for s in result.sections
        ],
    )


@router.post("/control", response_model=ControlResponsePayload)
def agent_control(body: ControlRequest) -> ControlResponsePayload:
    if body.action != "interrupt":
        raise HTTPException(status_code=400, detail="unsupported action")
    registry = get_turn_registry()
    if _owned_by_bot(_session_store(), body.session_id):
        raise HTTPException(404, "no active turn")
    if not registry.interrupt(body.session_id, body.turn_id, stream_key=body.stream_key):
        raise HTTPException(status_code=404, detail="no active turn")
    return ControlResponsePayload(
        ok=True,
        session_id=body.session_id,
        turn_id=body.turn_id,
    )


def _publish_stream(session_id: str, evt: TurnEvent) -> None:
    buffer = _buffer_for_session(session_id)
    with _stream_lock:
        normalized = buffer.append(evt)
        for q in _stream_subscribers.get(session_id, []):
            q.put(normalized)


def _record_audit_turn(
    config,
    turn_id: str,
    session_id: str,
    user_message: str,
    result: TurnResponse,
    events: list[TurnEvent],
) -> None:
    """Record an agent_turn event in the audit log for traceability."""
    symbols: list[str] = []
    specialists: list[str] = []
    for s in result.sections:
        symbols.extend(s.symbols)
        if s.specialist:
            specialists.append(s.specialist)
    for evt in events:
        if evt.event == "tool_end":
            symbols.extend(evt.data.get("symbols", ()))
        elif evt.event == "specialist_done":
            name = evt.data.get("specialist")
            if name and name not in specialists:
                specialists.append(name)

    audit = JsonAuditLog(config.data_dir / "audit.jsonl")
    audit.record(
        event_type="agent_turn",
        summary=result.summary[:200],
        payload={
            "turn_id": turn_id,
            "session_id": session_id,
            "user_message": user_message[:300],
            "symbols": sorted(set(symbols)),
            "specialists": specialists,
            "section_count": len(result.sections),
            "interrupted": result.interrupted,
        },
    )


@router.get("/stream")
async def agent_stream(
    request: Request,
    session_id: str = Query(..., min_length=1),
    stream_key: str | None = Query(default=None, pattern=r"^[a-zA-Z0-9-]{12,80}$"),
    turn_id: str | None = Query(default=None, min_length=1, max_length=80),
) -> StreamingResponse:
    if _owned_by_bot(_session_store(), session_id):
        raise HTTPException(404, "session not found")
    event_queue: queue.Queue[TurnEvent | None] = queue.Queue()
    buffer = _buffer_for_session(session_id)
    with _stream_lock:
        _stream_subscribers.setdefault(session_id, []).append(event_queue)
        replay = buffer.replay_after(_resolve_last_event_id(request), include_activity=True)

    def matches(evt: TurnEvent) -> bool:
        return ((stream_key is None or evt.data.get("stream_key") == stream_key)
                and (turn_id is None or evt.data.get("turn_id") == turn_id))

    async def event_generator():
        try:
            for evt in replay:
                if not matches(evt):
                    continue
                yield _format_sse_event(evt)
                if evt.event in {"done", "error", "interrupted"}:
                    return
            while True:
                try:
                    evt = await asyncio.to_thread(event_queue.get, True, 30.0)
                except queue.Empty:
                    yield ": heartbeat\n\n"
                    continue
                if evt is None:
                    break
                if not matches(evt):
                    continue
                yield _format_sse_event(evt)
                if evt.event in {"done", "error", "interrupted"}:
                    break
        finally:
            with _stream_lock:
                subs = _stream_subscribers.get(session_id, [])
                if event_queue in subs:
                    subs.remove(event_queue)
                if not subs:
                    _stream_subscribers.pop(session_id, None)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/sessions", response_model=SessionCreatedPayload)
def create_agent_session() -> SessionCreatedPayload:
    return create_session_payload(_session_store())


def create_session_payload(store: SessionStore) -> SessionCreatedPayload:
    session = store.create()
    return SessionCreatedPayload(
        session_id=session.session_id,
        updated_at=session.updated_at.isoformat(),
    )


@router.get("/sessions", response_model=SessionsListPayload)
def list_agent_sessions(limit: int = Query(20, ge=1, le=100),
                        cursor: str | None = Query(None, max_length=1024)) -> SessionsListPayload:
    return list_sessions_payload(_session_store(), limit, cursor)


def list_sessions_payload(store: SessionStore, limit: int, cursor: str | None = None) -> SessionsListPayload:
    before = None
    if cursor is not None:
        try:
            value = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
            if not isinstance(value, list) or len(value) != 2 or not all(isinstance(v, str) for v in value):
                raise ValueError("invalid cursor")
            if datetime.fromisoformat(value[0]).tzinfo is not None:
                raise ValueError("invalid timestamp")
            before = (value[0], value[1])
        except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
            raise HTTPException(422, "invalid session cursor") from exc
    from trade_compass_agent.bots.ownership import bot_sessions
    items = store.list_recent(limit + 1, exclude_prefix=SCHEDULER_SESSION_PREFIX, before=before,
                              exclude_session_ids=set(bot_sessions(store.path.parent)))
    next_cursor = None
    if len(items) > limit:
        last = items[limit - 1]
        next_cursor = base64.urlsafe_b64encode(json.dumps(
            [last.updated_at.isoformat(), last.session_id], ensure_ascii=False).encode()).decode()
    return SessionsListPayload(
        next_cursor=next_cursor,
        sessions=[
            SessionListItemPayload(
                session_id=item.session_id,
                title=item.title,
                created_at=item.created_at.isoformat(),
                updated_at=item.updated_at.isoformat(),
                message_count=item.message_count,
                preview=item.preview,
            )
            for item in items[:limit]
        ]
    )


def _session_message_payload(message, *, include_activity=False) -> SessionMessagePayload:
    sections = None
    if message.sections:
        sections = [
            SessionSectionPayload(
                title=str(section.get("title") or ""),
                content=str(section.get("content") or ""),
                specialist=section.get("specialist"),
                symbols=list(section.get("symbols") or []),
                kind=section.get("kind"),
                forecast_data=section.get("forecast_data"),
                chart_data=section.get("chart_data"),
            )
            for section in message.sections
            if isinstance(section, dict)
        ]
    tool_calls = None
    if message.tool_calls:
        tool_calls = [
            ToolCallPayload(
                name=tc.get("function", {}).get("name", "") if isinstance(tc, dict) else "",
                arguments=tc.get("function", {}).get("arguments", "")
                if isinstance(tc, dict)
                else "",
            )
            for tc in message.tool_calls
            if isinstance(tc, dict)
        ]
    return SessionMessagePayload(
        role=message.role,
        content=message.content,
        timestamp=message.timestamp.isoformat() if message.timestamp else None,
        sections=sections or None,
        tool_calls=tool_calls or None,
        verification=getattr(message, "verification", None),
        turn_id=message.turn_id if include_activity else None,
        activity=message.activity if include_activity else None,
    )


@router.get("/sessions/{session_id}", response_model=SessionDetailPayload)
def get_agent_session(session_id: str) -> SessionDetailPayload:
    store = _session_store()
    if _owned_by_bot(store, session_id):
        raise HTTPException(404, "session not found")
    session = store.load(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session not found")
    active_turn_id = get_turn_registry().active_turn_id(session_id)
    return SessionDetailPayload(
        session_id=session.session_id,
        title=session.title,
        updated_at=session.updated_at.isoformat(),
        has_active_turn=active_turn_id is not None,
        active_turn_id=active_turn_id,
        pending_output_turn_id=(None if active_turn_id else _pending_output_turn(store, session_id, session.messages)),
        messages=[
            _session_message_payload(message, include_activity=True)
            for message in session.messages
            if message.displayable
        ],
    )


def _pending_output_turn(store, session_id, messages, prompt=None):
    from hashlib import sha256

    from trade_compass_agent.runtime.output_recovery import OutputCheckpoint

    latest = next((message for message in reversed(messages)
                   if message.displayable and not (message.role == "assistant" and message.tool_calls)), None)
    if (latest is None or latest.role != "user" or not latest.turn_id
            or (prompt is not None and latest.content != prompt)):
        return None
    checkpoint = OutputCheckpoint.scoped(store.path.parent, f"{session_id}:{latest.turn_id}",
                                         sha256(latest.content.encode()).hexdigest())
    return latest.turn_id if checkpoint.load() else None


@router.get("/sessions/{session_id}/messages", response_model=SessionMessagesPagePayload)
def get_agent_session_messages(
    session_id: str,
    limit: int = Query(50, ge=1, le=100),
    before: int | None = Query(None, ge=0),
) -> SessionMessagesPagePayload:
    return session_messages_payload(_session_store(), session_id, limit, before, include_activity=True)


def session_messages_payload(
    store: SessionStore, session_id: str, limit: int, before: int | None,
    *, include_activity: bool = False,
) -> SessionMessagesPagePayload:
    if _owned_by_bot(store, session_id):
        raise HTTPException(404, "session not found")
    page = store.load_display_page(session_id, limit=limit, before=before)
    if page is None:
        raise HTTPException(status_code=404, detail="session not found")
    active_turn_id = get_turn_registry().active_turn_id(session_id)
    return SessionMessagesPagePayload(
        session_id=page.session_id,
        title=page.title,
        updated_at=page.updated_at.isoformat(),
        has_active_turn=active_turn_id is not None,
        active_turn_id=active_turn_id if include_activity else None,
        pending_output_turn_id=(None if active_turn_id or before is not None
                                else _pending_output_turn(store, session_id, page.messages)),
        messages=[_session_message_payload(message, include_activity=include_activity) for message in page.messages],
        page=SessionMessagePageInfoPayload(
            start_index=page.start_index,
            total_messages=page.total_messages,
            next_before=page.next_before,
        ),
    )


@router.patch("/sessions/{session_id}", response_model=SessionDetailPayload)
def update_agent_session(session_id: str, body: SessionUpdateRequest) -> SessionDetailPayload:
    store = _session_store()
    if _owned_by_bot(store, session_id):
        raise HTTPException(409, "此会话由对应 Bot 管理")
    session = store.load(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session not found")
    store.set_title(session, body.title)
    session.title = body.title.strip()
    return SessionDetailPayload(
        session_id=session.session_id,
        title=session.title,
        updated_at=session.updated_at.isoformat(),
        messages=[
            _session_message_payload(message, include_activity=True)
            for message in session.messages
            if message.displayable
        ],
    )


@router.delete("/sessions/{session_id}", status_code=204)
def delete_agent_session(session_id: str) -> None:
    store = _session_store()
    from trade_compass_agent.bots.ownership import bot_sessions
    if session_id in bot_sessions(store.path.parent):
        raise HTTPException(409, "请从 Bot 设置归档，保留工作和研究历史。")
    if not store.delete(session_id):
        raise HTTPException(status_code=404, detail="session not found")


@router.get("/skills", response_model=SkillsResponse)
def agent_skills(purpose: Literal["settings", "reference"] = "settings") -> SkillsResponse:
    """Return project extensions for settings or the loadable Agent catalog."""
    skills_cfg = load_agent_skills_config()
    if purpose == "reference":
        skills = discover_skills(memory_dir=load_app_config().memory_dir, skills_config=skills_cfg)
    else:
        skills = discover_external_skills(skills_config=skills_cfg)
    return SkillsResponse(
        skills=[
            SkillPayload(
                name=s.name,
                description=(
                    skills_cfg.default_summaries.get(s.name, s.description)
                    if s.source == "project" else s.description
                ),
                path=str(s.path) if purpose == "settings" else None,
                source=s.source,
                enabled=True,
            )
            for s in skills
        ]
    )


@router.get("/commands", response_model=CommandsResponse)
def agent_commands() -> CommandsResponse:
    """Return the shared shell-command catalog for help and integrations."""
    return CommandsResponse(
        commands=[CommandPayload.model_validate(item) for item in command_catalog()]
    )


@router.get("/mcp", response_model=McpResponse)
def agent_mcp() -> McpResponse:
    servers = load_mcp_config()
    return McpResponse(
        servers=[
            McpServerPayload(
                name=s.name,
                status=s.status,
                transport=s.transport,
                command=s.command,
                tools=s.tools,
                error=s.error,
            )
            for s in servers
        ]
    )


@router.get("/runs")
def list_agent_runs(
    limit: int = Query(20, ge=1, le=100),
    session_id: str | None = Query(None),
):
    """List recent turn run cards for observability."""
    import json as _json

    config = load_app_config()
    runs_dir = config.data_dir / "runs"
    if not runs_dir.is_dir():
        return {"runs": []}
    cards: list[dict] = []
    for card_path in sorted(runs_dir.glob("*/run_card.json"), reverse=True):
        if len(cards) >= limit:
            break
        try:
            raw = _json.loads(card_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if session_id and raw.get("session_id") != session_id:
            continue
        cards.append(
            {
                "turn_id": raw.get("turn_id"),
                "session_id": raw.get("session_id"),
                "started_at": raw.get("started_at"),
                "finished_at": raw.get("finished_at"),
                "interrupted": raw.get("interrupted", False),
                "summary": (raw.get("summary") or "")[:200],
                "section_count": raw.get("section_count", 0),
                "event_count": raw.get("event_count", 0),
            }
        )
    return {"runs": cards}
