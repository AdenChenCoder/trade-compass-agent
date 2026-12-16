from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from trade_compass_agent.append_log import append_log_record, read_append_log
from trade_compass_agent.domain import AuditEvent, Recommendation, Signal
from trade_compass_agent.domain.signals import signal_time

logger = logging.getLogger(__name__)


def select_signal_audit_events(events: list[AuditEvent], *, limit: int = 200) -> list[AuditEvent]:
    """Return the latest distinct signals in event-time order."""
    seen_ids: set[str] = set()
    selected: list[AuditEvent] = []
    for event in events:
        if event.event_type not in {"recommendation", "trading_signal"}:
            continue
        signal_id = str(event.payload.get("signal_id") or "")
        if signal_id:
            if signal_id in seen_ids:
                continue
            seen_ids.add(signal_id)
        selected.append(event)
    return sorted(selected, key=lambda event: signal_time(event.timestamp))[-limit:] if limit > 0 else []


class AuditLog:
    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def record(
        self,
        event_type: str,
        summary: str,
        payload: dict | None = None,
        *,
        timestamp: datetime | None = None,
    ) -> AuditEvent:
        event = AuditEvent(
            id=str(uuid4()),
            timestamp=timestamp or datetime.now(),
            event_type=event_type,
            summary=summary,
            payload=payload or {},
        )
        self.events.append(event)
        return event

    def record_recommendation(
        self,
        signal: Signal,
        recommendation: Recommendation,
        *,
        provider_name: str,
        extra: dict | None = None,
    ) -> AuditEvent:
        payload = {
            "symbol": signal.symbol,
            "provider": provider_name,
            "grade_in": signal.grade.value,
            "grade_out": recommendation.action.value,
            "horizon": recommendation.horizon.value,
            "confidence": signal.confidence,
            "position_limit_pct": recommendation.position_limit_pct,
            "evidence": signal.evidence,
            "risks": signal.risks,
            "trigger": signal.trigger,
            "invalidation": recommendation.invalidation,
            "source_rules": signal.source_rules,
            "is_experimental": signal.is_experimental,
        }
        if extra:
            payload.update(extra)
        return self.record(
            event_type="recommendation",
            summary=f"{signal.symbol} {recommendation.action.value} ({recommendation.horizon.value})",
            payload=payload,
        )


class JsonAuditLog(AuditLog):
    def __init__(self, path: Path, *, skip_invalid: bool = False, repair_tail: bool = True) -> None:
        super().__init__()
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.events = self._load(skip_invalid=skip_invalid, repair_tail=repair_tail)

    def record(
        self,
        event_type: str,
        summary: str,
        payload: dict | None = None,
        *,
        timestamp: datetime | None = None,
    ) -> AuditEvent:
        event = super().record(event_type, summary, payload, timestamp=timestamp)
        append_log_record(self.path, self._serialize(event))
        return event

    def recent(self, limit: int = 50, *, event_type: str | None = None) -> list[AuditEvent]:
        events = [event for event in self.events if event_type is None or event.event_type == event_type]
        ordered = sorted(events, key=lambda event: signal_time(event.timestamp))
        return list(reversed(ordered[-limit:])) if limit > 0 else []

    def get(self, event_id: str) -> AuditEvent | None:
        for event in self.events:
            if event.id == event_id:
                return event
        return None

    def recommendations(self, limit: int = 50) -> list[AuditEvent]:
        return self.recent(limit, event_type="recommendation")

    def trading_signals(self, limit: int = 50) -> list[AuditEvent]:
        return self.recent(limit, event_type="trading_signal")

    def signal_events(self, limit: int = 50) -> list[AuditEvent]:
        return list(reversed(select_signal_audit_events(self.events, limit=limit)))

    def _load(self, *, skip_invalid: bool, repair_tail: bool) -> list[AuditEvent]:
        events: list[AuditEvent] = []
        for raw in read_append_log(self.path, skip_invalid=skip_invalid, repair_tail=repair_tail):
            try:
                event = AuditEvent(
                    id=str(raw["id"]),
                    timestamp=datetime.fromisoformat(raw["timestamp"]),
                    event_type=str(raw["event_type"]),
                    summary=str(raw["summary"]),
                    payload=dict(raw.get("payload", {})),
                )
            except (KeyError, TypeError, ValueError):
                if not skip_invalid:
                    raise
                logger.warning("Invalid audit event retained in %s", self.path.name)
            else:
                events.append(event)
        return events

    @staticmethod
    def _serialize(event: AuditEvent) -> str:
        return json.dumps(
            {
                "id": event.id,
                "timestamp": event.timestamp.isoformat(),
                "event_type": event.event_type,
                "summary": event.summary,
                "payload": event.payload,
            },
            ensure_ascii=False,
        )
