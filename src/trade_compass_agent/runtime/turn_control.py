from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass
class ActiveTurn:
    turn_id: str
    session_id: str
    cancel_event: threading.Event = field(default_factory=threading.Event)
    stream_key: str | None = None


class TurnBusyError(RuntimeError):
    pass


class TurnRegistry:
    """Tracks in-flight agent turns for cooperative interrupt."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._turns: dict[str, ActiveTurn] = {}
        self._session_turn: dict[str, str] = {}

    def register(self, turn_id: str, session_id: str, *, stream_key: str | None = None) -> Callable[[], bool]:
        turn = ActiveTurn(turn_id=turn_id, session_id=session_id, stream_key=stream_key)
        with self._lock:
            if session_id in self._session_turn:
                raise TurnBusyError("A turn is already in progress for this session")
            self._turns[turn_id] = turn
            self._session_turn[session_id] = turn_id

        def is_cancelled() -> bool:
            return turn.cancel_event.is_set()

        return is_cancelled

    def active_turn_id(self, session_id: str) -> str | None:
        with self._lock:
            return self._session_turn.get(session_id)

    def has_active_turn(self, session_id: str) -> bool:
        return self.active_turn_id(session_id) is not None

    def contains(self, turn_id: str) -> bool:
        with self._lock:
            return turn_id in self._turns

    def is_cancelled(self, turn_id: str) -> bool:
        with self._lock:
            turn = self._turns.get(turn_id)
        return turn.cancel_event.is_set() if turn else False

    def interrupt(self, session_id: str, turn_id: str | None = None, *, stream_key: str | None = None) -> bool:
        with self._lock:
            active_id = turn_id or self._session_turn.get(session_id)
            turn = self._turns.get(active_id) if active_id else None
            if turn and turn.session_id == session_id and (stream_key is None or stream_key == turn.stream_key):
                turn.cancel_event.set()
                return True
            return False

    def unregister(self, turn_id: str, *, publish_terminal: Callable[[], None] | None = None) -> None:
        with self._lock:
            turn = self._turns.pop(turn_id, None)
            if turn:
                turn.cancel_event.set()
            if turn and self._session_turn.get(turn.session_id) == turn_id:
                self._session_turn.pop(turn.session_id, None)
            # The next registration must not clear the preceding terminal receipt.
            if publish_terminal is not None:
                publish_terminal()


_registry = TurnRegistry()


def get_turn_registry() -> TurnRegistry:
    return _registry
