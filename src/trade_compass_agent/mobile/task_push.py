"""A derived, durable push queue. Original task results stay in notifications.jsonl."""
import asyncio
from contextlib import closing
import json
import logging
import math
import time
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException

from trade_compass_agent.config import load_app_config
from trade_compass_agent.ops.notifications import JsonNotificationStore

logger = logging.getLogger(__name__)
_ATTENTION_EVENT = "bot-attention:"
_ANNOUNCEMENT_EVENT = "bot-announcement:"
_SUSPENSION_EVENT = "bot-suspension:"
_RESEARCH_EVENT = "bot-update:research-"


class TaskPushQueue:
    def __init__(self, push):
        self.push = push
        with closing(push.connect()) as conn, conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS task_preferences (
                    device_id TEXT PRIMARY KEY, enabled_since REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS task_outbox (
                    id TEXT PRIMARY KEY, event_id TEXT NOT NULL, device_id TEXT NOT NULL,
                    created_at REAL NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    next_at REAL NOT NULL, received_at REAL, UNIQUE(event_id, device_id));
                CREATE INDEX IF NOT EXISTS task_outbox_due ON task_outbox(status, next_at);
            """)

    def status(self, device_id):
        with closing(self.push.connect()) as conn:
            enabled = conn.execute("SELECT 1 FROM task_preferences WHERE device_id=?", (device_id,)).fetchone()
            latest = conn.execute("SELECT id, status, received_at FROM task_outbox WHERE device_id=? "
                                  "ORDER BY created_at DESC, rowid DESC LIMIT 1", (device_id,)).fetchone()
        return {"tasks_enabled": bool(enabled), "last_task": dict(latest) if latest else None}

    def set_enabled(self, device_id, enabled):
        with closing(self.push.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if enabled:
                if not conn.execute("SELECT 1 FROM subscriptions WHERE device_id=?", (device_id,)).fetchone():
                    raise HTTPException(409, "请先开启并允许手机通知")
                conn.execute("INSERT OR IGNORE INTO task_preferences VALUES (?, ?)", (device_id, time.time()))
            else:
                self.cancel(conn, device_id)

    @staticmethod
    def cancel(conn, device_id):
        conn.execute("DELETE FROM task_preferences WHERE device_id=?", (device_id,))
        conn.execute("UPDATE task_outbox SET status='cancelled' WHERE device_id=? "
                     "AND status IN ('queued', 'retry', 'sending')", (device_id,))

    def reconcile(self, events, devices):
        now = time.time()
        approved = {d['device_id'] for d in devices.list_devices() if d['status'] == 'approved'}
        with closing(self.push.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            recipients = conn.execute("SELECT p.* FROM task_preferences p "
                                      "JOIN subscriptions s USING(device_id)").fetchall()
            for recipient in recipients:
                device_id = recipient['device_id']
                if device_id not in approved:
                    self.cancel(conn, device_id)
                    continue
                for event in events:
                    created = event.get('created_at')
                    event_id = event.get('event_id')
                    if (not isinstance(event_id, str) or not event_id.startswith(('job-run:', 'research-check:', 'bot-update:', _ATTENTION_EVENT, _ANNOUNCEMENT_EVENT, _SUSPENSION_EVENT))
                            or not isinstance(created, (float, int)) or not math.isfinite(created)
                            or not max(recipient['enabled_since'], now - 86400) <= created <= now):
                        continue
                    if event_id.startswith(_RESEARCH_EVENT) and "expires_at" in event:
                        until = event["expires_at"]
                        if not isinstance(until, (float, int)) or not math.isfinite(until) or until <= now:
                            continue
                    delivery_id = uuid5(NAMESPACE_URL, f'compass-task:{device_id}:{event_id}').hex
                    conn.execute("INSERT OR IGNORE INTO task_outbox "
                        "(id, event_id, device_id, created_at, status, next_at) VALUES (?, ?, ?, ?, 'queued', ?)",
                        (delivery_id, event_id, device_id, created, now))
            conn.execute("UPDATE task_outbox SET status='expired' WHERE created_at<? "
                         "AND status IN ('queued', 'retry', 'sending')", (now - 86400,))
            # Source events older than 24h are never re-enqueued, so old tombstones can be removed.
            conn.execute("DELETE FROM task_outbox WHERE created_at<?", (now - 7 * 86400,))

    def dispatch_one(self, devices, *, attention_deadline=None, announcement_deadline=None,
                     suspension_deadline=None, research_deadline=None):
        now = time.time()
        with closing(self.push.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM task_outbox WHERE status IN ('queued', 'retry', 'sending') "
                               "AND next_at<=? ORDER BY next_at, rowid LIMIT 1", (now,)).fetchone()
            if row is None:
                return False
            item = dict(row)
            attempt = item['attempts'] + 1
            conn.execute("UPDATE task_outbox SET status='sending', attempts=?, next_at=? WHERE id=?",
                         (attempt, now + 60, item['id']))
            subscribed = conn.execute("SELECT s.subscription FROM subscriptions s "
                "JOIN task_preferences p USING(device_id) WHERE device_id=?", (item['device_id'],)).fetchone()
            subscription = subscribed['subscription'] if subscribed else None
        approved = any(d['device_id'] == item['device_id'] and d['status'] == 'approved'
                       for d in devices.list_devices())
        expired_endpoint = None
        attention = item["event_id"].startswith(_ATTENTION_EVENT)
        announcement = item["event_id"].startswith(_ANNOUNCEMENT_EVENT)
        suspension = item["event_id"].startswith(_SUSPENSION_EVENT)
        check_deadline = announcement_deadline if announcement else suspension_deadline if suspension else None
        cutoff = item["created_at"] + 86400
        if subscription and approved:
            if attention:
                attention_id, _, message_id = item["event_id"].removeprefix(_ATTENTION_EVENT).partition(":")
                cutoff = attention_deadline(attention_id, message_id, cutoff) if attention_deadline and attention_id and message_id else None
            elif announcement or suspension:
                cutoff = check_deadline(item["event_id"].split(":", 1)[1]) if check_deadline else None
            elif item["event_id"].startswith(_RESEARCH_EVENT):
                key = item["event_id"].removeprefix(_RESEARCH_EVENT)
                until = research_deadline(key) if research_deadline else None
                cutoff = min(cutoff, until) if until is not None else None
        if subscription and approved and cutoff is not None:
            # The source check may wait on application state while the user or another worker changes this attempt.
            approved = any(d['device_id'] == item['device_id'] and d['status'] == 'approved'
                           for d in devices.list_devices())
            with closing(self.push.connect()) as conn:
                current = conn.execute(
                    "SELECT s.subscription FROM task_outbox o LEFT JOIN task_preferences p ON p.device_id=o.device_id "
                    "LEFT JOIN subscriptions s ON s.device_id=p.device_id "
                    "WHERE o.id=? AND o.status='sending' AND o.attempts=? AND o.next_at>?",
                    (item['id'], attempt, time.time()),
                ).fetchone()
            if current is None:
                return True
            subscription = current['subscription']
        remaining = int(cutoff - time.time()) if cutoff is not None else 0
        if not subscription or not approved:
            result = 'cancelled'
        elif cutoff is None:
            result = 'cancelled'
        elif remaining < 1 or attempt > 24:
            result = 'expired'
        else:
            value = json.loads(subscription)
            is_bot = attention or announcement or suspension
            payload = json.dumps({
                'id': item['id'],
                'kind': 'bot_attention' if is_bot else 'task',
                'title': 'Norel Bot 消息' if is_bot else 'Norel 任务消息',
                'body': '投资幕僚有一条新消息。打开 Norel 查看。' if is_bot else '电脑有一条新的任务结果。打开 Norel 查看。',
            }, ensure_ascii=False)
            result = self.push.send_payload(value, payload, ttl=min(3600, remaining),
                                            topic=item['id'])
            if result == 'expired':
                expired_endpoint = value['endpoint']
        with closing(self.push.connect()) as conn, conn:
            settled = conn.execute("UPDATE task_outbox SET status=?, next_at=? WHERE id=? AND status='sending' AND attempts=?",
                                   (result, time.time() + min(3600, 30 * 2 ** min(attempt - 1, 7)), item['id'], attempt)).rowcount
        if expired_endpoint and settled:
            self.push.unsubscribe(item['device_id'], endpoint=expired_endpoint)
        return True

    def attention_for_delivery(self, device_id: str, delivery_id: str) -> str | None:
        target = self.bot_target_for_delivery(device_id, delivery_id)
        return target[1] if target and target[0] == "attention_target" else None

    def bot_target_for_delivery(self, device_id: str, delivery_id: str) -> tuple[str, str] | None:
        with closing(self.push.connect()) as conn:
            row = conn.execute(
                "SELECT event_id FROM task_outbox WHERE id=? AND device_id=?",
                (delivery_id, device_id),
            ).fetchone()
        if row and row["event_id"].startswith(_ATTENTION_EVENT):
            return "attention_target", row["event_id"].split(":", 2)[1]
        if row and row["event_id"].startswith(_ANNOUNCEMENT_EVENT):
            return "announcement_target", row["event_id"].removeprefix(_ANNOUNCEMENT_EVENT)
        if row and row["event_id"].startswith(_SUSPENSION_EVENT):
            return "suspension_target", row["event_id"].removeprefix(_SUSPENSION_EVENT)
        return None

    def received(self, device_id, delivery_id):
        with closing(self.push.connect()) as conn, conn:
            return conn.execute("UPDATE task_outbox SET received_at=? WHERE id=? AND device_id=?",
                                (time.time(), delivery_id, device_id)).rowcount


async def run_task_push(push, devices, config, stop):
    from trade_compass_agent.bots.announcement_alerts import deadline
    from trade_compass_agent.bots.discovery_delivery import deadline as research_deadline
    from trade_compass_agent.bots.store import BotService
    from trade_compass_agent.bots.suspension_alerts import deadline as suspension_deadline

    source = JsonNotificationStore(config.data_dir / 'notifications.jsonl', config.notifications.max_records)

    def attention_validity(attention_id, message_id, cutoff):
        service = BotService(config.data_dir, config.memory_dir)
        return service.attention_reminder_deadline(attention_id, message_id, cutoff)

    def validity(review_id):
        return deadline(BotService(config.data_dir, config.memory_dir), review_id)

    def suspension_validity(event_id):
        return suspension_deadline(BotService(config.data_dir, config.memory_dir), event_id)

    def research_validity(key):
        return research_deadline(BotService(config.data_dir, config.memory_dir), key)

    while not stop.is_set():
        try:
            current = load_app_config()
            if current.data_dir == config.data_dir and current.notifications.enabled:
                await asyncio.to_thread(push.tasks.reconcile, source.events(source.max_records), devices)
                if not stop.is_set():
                    await asyncio.to_thread(push.tasks.dispatch_one, devices, attention_deadline=attention_validity,
                                            announcement_deadline=validity,
                                            suspension_deadline=suspension_validity, research_deadline=research_validity)
        except Exception:
            # Keep the worker alive; never log subscription endpoints or private result content.
            logger.warning('Task notification delivery paused after a local error; will retry')
        try:
            await asyncio.wait_for(stop.wait(), timeout=2)
        except asyncio.TimeoutError:
            pass
