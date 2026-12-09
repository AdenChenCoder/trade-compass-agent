"""Read the legacy watch-plan ledger into the owner's Bot event history."""
from __future__ import annotations

from datetime import timezone
import logging
import math
from pathlib import Path
import sqlite3

from trade_compass_agent.bots.store import BotService, encode
from trade_compass_agent.ops.watch_plans import WatchPlanStore, WatchTriggerEvent

KIND = "watch_plan_triggered"
FileVersion = tuple[int, int, int, int]
logger = logging.getLogger(__name__)


def _record(event: WatchTriggerEvent):
    instant = event.observed_at if event.observed_at and event.observed_at.utcoffset() is not None else event.triggered_at
    stamp = instant.astimezone(timezone.utc).isoformat() if instant.utcoffset() is not None else None
    checks = []
    for entry in event.results:
        if not math.isfinite(entry.condition.threshold) or (entry.actual is not None and not math.isfinite(entry.actual)):
            continue
        checks.append({
            "kind": entry.condition.type, "label": entry.condition.label, "timeframe": entry.condition.timeframe,
            "threshold": entry.condition.threshold, "actual": entry.actual, "matched": entry.matched,
            "latest_bar_at": entry.latest_bar_at.isoformat() if entry.latest_bar_at else None,
            "latest_bar_source": entry.latest_bar_source,
        })
    return stamp, {
        "symbol": event.symbol, "title": event.plan_name, "source": "watch_plans", "taint": "external", "hop_count": 0,
        "watch_plan": {"id": event.plan_id, "trigger_id": event.id, "recorded_at": event.triggered_at.isoformat(),
                       "local_date": event.triggered_at.date().isoformat() if stamp is None else None, "checks": checks},
    }


def synchronize(data_dir: Path, memory_dir: Path, previous: FileVersion | None) -> FileVersion | None:
    try:
        return _synchronize(data_dir, memory_dir, previous)
    except (OSError, sqlite3.Error, ValueError) as exc:
        # Recovery reads the durable legacy file again. An unavailable projection
        # must not stop either scheduler or change the alert delivery path.
        logger.warning("Watch-plan event synchronization incomplete: %s", type(exc).__name__)
        return previous


def _synchronize(data_dir: Path, memory_dir: Path, previous: FileVersion | None) -> FileVersion | None:
    path = data_dir / "watch_plans.json"
    try:
        status = path.stat()
    except FileNotFoundError:
        return None
    version = (status.st_dev, status.st_ino, status.st_mtime_ns, status.st_size)
    if version == previous:
        return version
    ledger = WatchPlanStore(path)
    recent = ledger.recent_events(limit=ledger.EVENT_LIMIT)
    if not recent:
        return version
    keys = [f"watch-plan:{event.id}" for event in recent]
    service = BotService(data_dir, memory_dir)
    with service.connect(write=True) as db:
        bot_id = service._primary_bot_id(db)
        if bot_id is None or service._bot(db, bot_id)["lifecycle"] == "archived":
            return None
        existing = {row[0] for row in db.execute(
            "SELECT e.dedupe_key FROM bot_events e JOIN bots b ON b.id=e.bot_id "
            "WHERE b.owner_id=? AND e.kind=? AND e.dedupe_key IN (SELECT value FROM json_each(?))",
            (service.owner_id, KIND, encode(keys)),
        )}
        for key, event in zip(keys, recent, strict=True):
            if key in existing:
                continue
            stamp, payload = _record(event)
            service._event(db, bot_id, KIND, key, payload, state="consumed", created_at=stamp)
            existing.add(key)
    return version
