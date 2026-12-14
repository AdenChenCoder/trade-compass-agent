"""Serialize identical tool calls within a turn and reject repeats after success."""
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import json
from threading import Lock

from trade_compass_agent.llm.providers import check_execution_active

_turn_dispatch = ContextVar("turn_dispatches", default=None)


@contextmanager
def tool_dispatch_scope():
    token = _turn_dispatch.set(({}, set(), Lock()))
    try:
        yield
    finally:
        _turn_dispatch.reset(token)


def is_duplicate_receipt(name, value):
    return (isinstance(value, dict) and value.get("code") == "duplicate_tool_call"
            and value.get("execution") == "not_applied" and value.get("tool") == name)


def _succeeded(result):
    try:
        payload = json.loads(result)
    except (ValueError, TypeError):
        return bool(result)
    if not isinstance(payload, dict):
        return bool(payload)
    return not (
        payload.get("error") or payload.get("trade_rejected") or payload.get("execution_unconfirmed")
        or payload.get("timed_out") or payload.get("incomplete_reason")
        or payload.get("data_status") in ("unavailable", "empty", "insufficient")
        or payload.get("status") in ("error", "failed", "rejected", "partial", "degraded", "cancelled")
        or payload.get("execution") in ("not_applied", "unknown")
        or payload.get("state") in ("awaiting_definition", "experiment_pending")
    )


def dispatch_tool_call(registry, name, arguments, execute):
    state = _turn_dispatch.get()
    if state is None or name == "bot_use_tool":
        return execute()
    try:
        parsed = json.loads(arguments) if isinstance(arguments, str) else arguments
        canonical = json.dumps({} if parsed is None else parsed, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return execute()
    key = (registry, name, sha256(canonical.encode()).digest())
    locks, succeeded, index_lock = state
    with index_lock:
        per_call = locks.setdefault(key, Lock())
    while not per_call.acquire(timeout=.1):
        check_execution_active()
    try:
        check_execution_active()
        if key in succeeded:
            return json.dumps({"error": "本轮相同工具和参数已执行成功，请使用已有回执。",
                               "code": "duplicate_tool_call", "tool": name, "execution": "not_applied"},
                              ensure_ascii=False)
        result = execute()
        if _succeeded(result):
            succeeded.add(key)
        return result
    finally:
        per_call.release()
