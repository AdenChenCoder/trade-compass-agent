"""Observe one active turn independently of its model and tool calls."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from hashlib import sha256
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path

from trade_compass_agent.concurrency import file_transaction

logger = logging.getLogger(__name__)


class ToolProgress:
    """Progress is local to one loop. Parallel siblings cannot reset it."""

    def __init__(self, idle: float):
        self.idle = idle
        self._tool_history: deque[tuple[str, str]] = deque(maxlen=20)
        self._first_unproductive_tool: float | None = None
        self._unproductive_tools = 0

    def observe(self, name: str, arguments: str | dict, result: str):
        try:
            args = json.loads(arguments) if isinstance(arguments, str) else arguments
            value = json.loads(result)
        except (TypeError, ValueError):
            args, value = arguments, result
        key = (name, sha256(json.dumps([args, value], sort_keys=True, default=str).encode()).hexdigest())
        failed = isinstance(value, dict) and bool(value.get("error") or value.get("trade_rejected"))
        repeats = self._tool_history.count(key) + 1
        self._tool_history.append(key)
        productive = repeats == 1 and not failed
        if productive:
            self._first_unproductive_tool = None
            self._unproductive_tools = 0
        else:
            if self._first_unproductive_tool is None:
                self._first_unproductive_tool = time.monotonic()
            self._unproductive_tools += 1
        return repeats, productive, value

    def stalled(self) -> bool:
        return (self._unproductive_tools >= 3 and self._first_unproductive_tool is not None
                and time.monotonic() - self._first_unproductive_tool >= self.idle)


class TurnHealth:
    def __init__(self, data_dir: Path, *, turn_id: str, session_id: str, provider: str, model: str, idle: float):
        self.turn_id = turn_id
        self.session_id = session_id
        self.provider = provider
        self.model = model
        self.idle = idle if idle > 0 else 900.0
        self.path = data_dir / "diagnostics" / "agent-execution.jsonl"
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self.stalled = threading.Event()
        self._phase = "preparing"
        self._activity = time.monotonic()
        self._progress = self._activity
        self._seen: set[tuple[str, str]] = set()
        self._tools = ToolProgress(self.idle)

    def cancelled(self) -> bool:
        return self.stalled.is_set() or self._closed.is_set()

    def enter(self, phase: str) -> None:
        with self._lock:
            self._phase = phase
            self._activity = time.monotonic()

    def activity(self, *, progress: bool = False) -> None:
        with self._lock:
            self._activity = time.monotonic()
            if progress:
                self._progress = self._activity

    def tool_result(self, name: str, arguments: str | dict, result: str) -> int:
        """Count recent identical outcomes without retaining their contents."""
        with self._lock:
            repeats, productive, value = self._tools.observe(name, arguments, result)
            self._activity = time.monotonic()
            if productive:
                self._progress = self._activity
        if isinstance(value, dict) and value.get("timed_out"):
            self.record("operation_timeout", operation=name)
        # A dispatch rejection implies an earlier success with the same arguments.
        # Include that call in the loop budget even though its receipt differs.
        from trade_compass_agent.runtime.tool_dispatch_guard import is_duplicate_receipt
        return repeats + int(is_duplicate_receipt(name, value))

    def tool_loop_stalled(self) -> bool:
        """Assess unproductive calls only between operations, not during a slow call."""
        with self._lock:
            return self._tools.stalled()

    def record(self, reason: str, *, operation: str = "", **counts: int | str) -> None:
        with self._lock:
            key = (reason, operation)
            if key in self._seen:
                return
            self._seen.add(key)
            now = time.monotonic()
            record = {
                "at": datetime.now(UTC).isoformat(), "turn_id": self.turn_id,
                "session_id": self.session_id, "provider": self.provider, "model": self.model,
                "reason": reason, "phase": self._phase, "operation": operation,
                "idle_seconds": round(now - self._activity, 3),
                "seconds_since_progress": round(now - self._progress, 3), **counts,
            }
        try:
            with file_transaction(self.path.with_suffix(".lock"), blocking=False):
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            logger.warning("Agent diagnostic %s for %s could not be saved", reason, self.turn_id)

    def _watch(self) -> None:
        while not self._closed.wait(min(1.0, self.idle)):
            with self._lock:
                if self._closed.is_set() or time.monotonic() - self._activity < self.idle:
                    continue
                self.stalled.set()
            self.record("stalled")
            return

    @contextmanager
    def observe(self):
        worker = threading.Thread(target=self._watch, name="agent-turn-health", daemon=True)
        token = _active_health.set(self)
        worker.start()
        try:
            yield
        finally:
            self._closed.set()
            worker.join(.2)
            _active_health.reset(token)


_active_health: ContextVar[TurnHealth | None] = ContextVar("agent_turn_health", default=None)


def current_turn_health() -> TurnHealth | None:
    return _active_health.get()
