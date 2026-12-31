from __future__ import annotations

from contextlib import closing
import hashlib
import json
import re
import sqlite3
import subprocess
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from trade_compass_agent.config import AppConfig
from trade_compass_agent.domain import Notification


class NotificationCenter:
    def __init__(self, config: AppConfig | None = None, store: "JsonNotificationStore | None" = None) -> None:
        self.config = config
        self.notifications: list[Notification] = []
        self.store = store

    def send(self, notification: Notification, *, event_id: str | None = None) -> None:
        if self.config and not self.config.notifications.enabled:
            return
        self.notifications.append(notification)
        if self.store:
            self.store.append(notification, event_id=event_id)
        if self.config and self.config.notifications.macos_enabled:
            self._send_macos(notification)

    def _send_macos(self, notification: Notification) -> None:
        title = f"Norel · {notification.severity.upper()}"
        body = f"{notification.title} - {notification.message}"
        script = f'display notification "{_escape_applescript(body)}" with title "{_escape_applescript(title)}"'
        try:
            subprocess.run(["osascript", "-e", script], check=False, capture_output=True)
        except Exception:
            # macOS notifications are best-effort only.
            pass


def research_keys(event_id: str) -> tuple[str, ...]:
    """Only known Bot research events have a per-decision local receipt."""
    if not isinstance(event_id, str):
        return ()
    if event_id.startswith("research-brief:"):
        keys = event_id.split(":")[1:]
    elif event_id.startswith("bot-update:research-"):
        keys = [event_id.removeprefix("bot-update:research-")]
    else:
        return ()
    return tuple(keys) if all(re.fullmatch(r"[0-9a-f]{64}", k) for k in keys) else ()


def _version(record):
    content = [record.get(k) for k in ("event_id", "title", "message", "severity")]
    return hashlib.sha256(json.dumps(content, ensure_ascii=False).encode()).hexdigest()


def notification_records(payload: bytes):
    for line in payload.decode("utf-8").splitlines():
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(raw, dict):
            yield raw


def research_receipts(records):
    """The same channel, decision and content version identify both forms of a local receipt."""
    for record in records:
        keys = research_keys(record.get("event_id"))
        channel = record.get("channel")
        if keys and isinstance(channel, str) and channel.startswith("bot:"):
            digest = _version(record)
            for key in keys:
                yield channel, key, digest


class JsonNotificationStore:
    def __init__(self, path: Path, max_records: int = 500) -> None:
        self.path = path
        self.max_records = max(max_records, 100)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def _receipts(self) -> Path:
        return self.path.with_suffix(self.path.suffix + ".receipts.db")

    def _retain(self, records):
        # No private text in the receipt ledger. The rolling inbox and each
        # decision's receipt are two representations of an actual local write.
        rows = list(research_receipts(records))
        if rows:
            with closing(sqlite3.connect(self._receipts)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS received(channel TEXT,study TEXT,version TEXT NOT NULL, "
                           "PRIMARY KEY(channel,study))")
                db.executemany("INSERT OR IGNORE INTO received VALUES(?,?,?)", rows)

    def _versions(self, channel, keys):
        if not self._receipts.exists():
            return {}
        with closing(sqlite3.connect(self._receipts)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='received'").fetchone():
                return {}  # Writer stopped after creating the file, before the first receipt.
            return {k: row[0] for k in keys if (row := db.execute(
                "SELECT version FROM received WHERE channel=? AND study=?", (channel, k)).fetchone())}

    def received_research(self, channel, keys):
        from trade_compass_agent.concurrency import file_transaction

        with file_transaction(self.path.with_suffix(self.path.suffix + ".lock")):
            confirmed = set(self._versions(channel, keys))
            if confirmed != set(keys):
                # Includes pre-upgrade entries and a crash between log and receipt.
                confirmed.update(k for row in self.events(None) if row.get("channel") == channel
                                 for k in research_keys(row.get("event_id")) if k in keys)
            return confirmed

    def append(self, notification: Notification, *, event_id: str | None = None, once: bool = False,
               created_at: datetime | None = None, expires_at: float | None = None) -> None:
        from trade_compass_agent.concurrency import atomic_write, file_transaction

        with file_transaction(self.path.with_suffix(self.path.suffix + ".lock")):
            # Preserve previous timestamps and event identities when rotating the log.
            records = self.events(None)
            previous = next((item for item in records if event_id and item.get('event_id') == event_id), {})
            if once and (keys := research_keys(event_id)):
                known = self._versions(notification.channel, keys)
                # Recover a write that predates the ledger or lost its first acknowledgement.
                if len(known) < len(set(keys)):
                    requested = set(keys)
                    for row in records:
                        if row.get("channel") == notification.channel:
                            for key in requested.intersection(research_keys(row.get("event_id"))):
                                known.setdefault(key, _version(row))
                if known:
                    if set(known) != set(keys):
                        raise ValueError("research briefing requires reconciliation")
                    expected = _version(dict(event_id=event_id, title=notification.title,
                                             message=notification.message, severity=notification.severity))
                    if set(known.values()) != {expected}:
                        raise ValueError("research receipt version mismatch")
                    return
                previous = {}  # A receipt on another channel cannot acknowledge this write.
            if once and previous:
                return
            records.append({"timestamp": previous.get('timestamp', (created_at or datetime.now()).isoformat()),
                "created_at": previous.get('created_at', created_at.timestamp() if created_at else time.time()),
                "event_id": event_id or uuid4().hex, "channel": notification.channel,
                "title": notification.title, "message": notification.message, "severity": notification.severity,
                "task_status": notification.task_status})
            if expires_at is not None:
                records[-1]["expires_at"] = expires_at
            # Preserve the last proof *before* eviction, even if another writer
            # uses a smaller window or the original writer lost its commit.
            self._retain(records[:-self.max_records])
            lines = [json.dumps(item, ensure_ascii=False) for item in records[-self.max_records:]]
            atomic_write(self.path, "\n".join(lines) + "\n")
            self._retain(records[-1:])

    def recent(self, limit: int = 30) -> list[Notification]:
        return self._read_all(limit)

    def _read_all(self, limit: int = 500) -> list[Notification]:
        return [Notification(channel=str(raw.get("channel", "web_log")), title=str(raw.get("title", "")),
            message=str(raw.get("message", "")), severity=str(raw.get("severity", "info")),
            task_status=raw.get("task_status") if isinstance(raw.get("task_status"), str) else None)
            for raw in self.events(limit)]

    def events(self, limit: int | None = 500) -> list[dict]:
        if not self.path.exists():
            return []
        records = list(notification_records(self.path.read_bytes()))
        return records if limit is None else records[-limit:]


def _escape_applescript(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')
