from __future__ import annotations

import threading
from collections import deque

from trade_compass_agent.runtime.types import TurnEvent

DEFAULT_CAPACITY = 200


class SessionStreamBuffer:
    """Ring buffer of recent SSE events for Last-Event-ID replay."""

    def __init__(self, capacity: int = DEFAULT_CAPACITY) -> None:
        self._capacity = max(1, capacity)
        self._events: deque[TurnEvent] = deque(maxlen=self._capacity)
        self._lock = threading.Lock()
        self._seq = 0
        self._activity: TurnEvent | None = None
        self._answer_parts: list[str] = []
        self._last_delta: TurnEvent | None = None
        self._saved_reply: TurnEvent | None = None

    def append(self, evt: TurnEvent) -> TurnEvent:
        with self._lock:
            if not evt.id:
                self._seq += 1
                evt = TurnEvent(event=evt.event, data=dict(evt.data), id=f"buf-{self._seq}")
            self._events.append(evt)
            if evt.event == "activity":
                self._activity = evt
            elif evt.event == "delta" and isinstance(evt.data.get("text"), str):
                self._answer_parts.append(evt.data["text"])
                self._last_delta = evt
            elif evt.event == "reply_saved":
                self._saved_reply = evt
                self._answer_parts.clear()
                self._last_delta = None
            return evt

    def clear(self) -> None:
        with self._lock:
            self._events.clear()
            self._activity = None
            self._answer_parts.clear()
            self._last_delta = self._saved_reply = None

    def replay_after(self, last_event_id: str | None, *, include_activity: bool = False) -> list[TurnEvent]:
        with self._lock:
            events = list(self._events)
            activity = self._activity
            if last_event_id:
                for index, evt in enumerate(events):
                    if evt.id == last_event_id:
                        events = events[index + 1 :]
                        if include_activity:
                            return [evt for evt in events if evt.event != "activity" or evt is activity]
                        return events
            if not include_activity:
                return events
            # Reconnect without a retained cursor. The ring can have evicted the
            # beginning of a long reply, so send the full answer projection once.
            projection = [TurnEvent(event=activity.event, data=activity.data)] if activity else []
            if self._saved_reply is not None:
                projection.append(TurnEvent(event="reply_saved", data=self._saved_reply.data))
            elif self._last_delta is not None:
                projection.append(TurnEvent(event="answer_snapshot", data={
                    **self._last_delta.data, "text": "".join(self._answer_parts),
                }))
            return [*projection, *(evt for evt in events
                                   if evt.event not in {"activity", "delta", "reply_saved"}
                                   or (evt.event == "delta" and evt.data.get("final") is True))]
