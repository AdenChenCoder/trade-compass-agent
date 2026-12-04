from __future__ import annotations

from trade_compass_agent.runtime.stream_buffer import SessionStreamBuffer
from trade_compass_agent.runtime.types import TurnEvent


def test_stream_buffer_replay_after_last_event_id() -> None:
    buffer = SessionStreamBuffer(capacity=10)
    first = buffer.append(TurnEvent(event="status", data={"text": "a"}, id="evt-1"))
    second = buffer.append(TurnEvent(event="delta", data={"text": "b"}, id="evt-2"))
    third = buffer.append(TurnEvent(event="done", data={"ok": True}, id="evt-3"))

    assert buffer.replay_after(None) == [first, second, third]
    assert buffer.replay_after("evt-1") == [second, third]
    assert buffer.replay_after("evt-2") == [third]
    assert buffer.replay_after("evt-3") == []
    assert buffer.replay_after("missing") == [first, second, third]


def test_stream_buffer_assigns_ids_for_events_without_id() -> None:
    buffer = SessionStreamBuffer()
    evt = buffer.append(TurnEvent(event="tool_start", data={"tool": "get_bars"}))
    assert evt.id is not None
    assert evt.id.startswith("buf-")


def test_reconnect_keeps_activity_when_answer_chunks_evict_the_previous_cursor():
    buffer = SessionStreamBuffer(capacity=2)
    activity = buffer.append(TurnEvent(event="activity", data={"revision": 7, "entries": [{"id": "tool"}]}))
    for chunk in ["a", "b", "c"]:
        buffer.append(TurnEvent(event="delta", data={"text": chunk}))
    recovered = buffer.replay_after(activity.id, include_activity=True)
    assert recovered == [TurnEvent(event="activity", data=activity.data),
                         TurnEvent(event="answer_snapshot", data={"text": "abc"})]
    buffer.clear()
    assert buffer.replay_after(activity.id, include_activity=True) == []


def test_reconnect_sends_a_single_current_activity_without_reordering_text():
    buffer = SessionStreamBuffer()
    cursor = buffer.append(TurnEvent(event="turn_started", data={}))
    buffer.append(TurnEvent(event="activity", data={"revision": 1}))
    first = buffer.append(TurnEvent(event="delta", data={"text": "a"}))
    latest = buffer.append(TurnEvent(event="activity", data={"revision": 2}))
    last = buffer.append(TurnEvent(event="delta", data={"text": "b"}))

    assert buffer.replay_after(cursor.id, include_activity=True) == [first, latest, last]
    assert buffer.replay_after(None, include_activity=True) == [
        TurnEvent(event="activity", data=latest.data),
        TurnEvent(event="answer_snapshot", data={"text": "ab"}), cursor,
    ]
