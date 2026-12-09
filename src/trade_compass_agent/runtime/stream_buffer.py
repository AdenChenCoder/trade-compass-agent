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

    def append(self, evt: TurnEvent) -> TurnEvent:
        with self._lock:
            if not evt.id:
                self._seq += 1
                evt = TurnEvent(event=evt.event, data=dict(evt.data), id=f"buf-{self._seq}")
            self._events.append(evt)
            if evt.event == "activity":
                self._activity = evt
            return evt

    def clear(self) -> None:
        with self._lock:
            self._events.clear()
            self._activity = None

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
        if include_activity and activity is not None:
            # A resumed reader needs the current projection once. A cursorless
            # copy leaves the ordered replay of text/terminal events intact.
            events = [evt for evt in events if evt.event != "activity"]
            return [TurnEvent(event=activity.event, data=activity.data), *events]
        return events
