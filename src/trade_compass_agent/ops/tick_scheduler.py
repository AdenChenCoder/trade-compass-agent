"""TickScheduler — polling-based scheduler replacing APScheduler.

Design principles:
- At-most-once: each job fires at most once per scheduled slot
- Grace window: missed jobs within 5 minutes are still eligible
- Overlap guard: same job can't run concurrently (checked via RunStore)
- Trading day awareness: "trading_day HH:MM" skips non-trading days
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import threading
import time
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from trade_compass_agent.config import AppConfig, load_app_config
from trade_compass_agent.ops.delivery import DeliveryRouter
from trade_compass_agent.ops.hooks import create_default_registry
from trade_compass_agent.ops.job_definition import JobDefinition, JobRegistry
from trade_compass_agent.ops.job_executor import JobExecutor
from trade_compass_agent.ops.prompt_jobs import PromptJob, PromptJobExecutor, PromptJobStore
from trade_compass_agent.ops.run_store import SqliteRunStore
from trade_compass_agent.ops.session_cleanup import sweep_scheduler_sessions
from trade_compass_agent.ops.trading_calendar import CalendarSync, calendar_root
from trade_compass_agent.ops.watch_plans import WatchPlanMonitor, WatchPlanStore

logger = logging.getLogger(__name__)

TICK_INTERVAL_SECONDS = 30
GRACE_WINDOW_SECONDS = 300  # 5 minutes
_MARKET_ZONE = ZoneInfo("Asia/Shanghai")
_PREMARKET_SCHEDULE_KEY = "premarket:observed_schedule"


class TickScheduler:
    """Polling scheduler that checks every TICK_INTERVAL_SECONDS."""

    def __init__(self, config: AppConfig | None = None, *, reap_on_init: bool = False) -> None:
        self.config = config or load_app_config()
        self._schedule_zone = _configured_zone(self.config)
        db_path = self.config.data_dir / "scheduler.db"
        self.run_store = SqliteRunStore(db_path)
        self.registry = JobRegistry()
        self.registry.from_config(self.config)
        self.hook_registry = create_default_registry()
        self.executor = JobExecutor(self.config, self.run_store, hook_registry=self.hook_registry)
        self.delivery = DeliveryRouter(self.config)
        self.prompt_store = PromptJobStore(db_path)
        self.prompt_executor = PromptJobExecutor(self.config, self.run_store)
        self.watch_plan_file_version = None
        self.paper_trade_file_version = None
        self.watch_plan_store = WatchPlanStore(self.config.data_dir / "watch_plans.json")
        self.watch_plan_monitor = WatchPlanMonitor(self.config, store=self.watch_plan_store)
        self.watch_plan_file_version = None
        self.paper_trade_file_version = None

        self._running = False
        self._thread: threading.Thread | None = None
        self._workers: set[threading.Thread] = set()
        self._workers_lock = threading.Lock()
        self._stop = threading.Event()
        self._research = None
        self._db_path = db_path
        self._init_state_table()
        self._last_fired = self._load_last_fired()
        self._migrate_legacy_jsonl()
        if reap_on_init:
            self.run_store.reap_interrupted_runs()
            self.run_store.reap_orphan_step_runs()

    def _init_state_table(self) -> None:
        with sqlite3.connect(self._db_path) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS scheduler_state "
                "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )

    def _load_last_fired(self) -> dict[str, str]:
        result: dict[str, str] = {}
        with sqlite3.connect(self._db_path) as conn:
            for row in conn.execute(
                "SELECT key, value FROM scheduler_state WHERE key LIKE 'last_fired:%'"
            ):
                job_id = row[0].removeprefix("last_fired:")
                result[job_id] = row[1]
        return result

    def _claim_slot(self, job_id: str, slot_key: str) -> bool:
        """Persist the slot before dispatch; competing instances cannot claim it."""
        with sqlite3.connect(self._db_path) as conn:
            claimed = self._claim_slot_in(conn, job_id, slot_key)
        if claimed:
            self._last_fired[job_id] = slot_key
        return claimed

    @staticmethod
    def _claim_slot_in(conn: sqlite3.Connection, job_id: str, slot_key: str) -> bool:
        return bool(conn.execute(
            "INSERT INTO scheduler_state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value "
            "WHERE scheduler_state.value < excluded.value",
            (f"last_fired:{job_id}", slot_key),
        ).rowcount)

    def _observe_premarket_schedule(self, job: JobDefinition, at: datetime) -> str:
        """A first poll after the window cannot establish a missed commitment."""
        schedule = [job.schedule, self.config.scheduler.timezone]
        with sqlite3.connect(self._db_path) as conn:
            row = conn.execute("SELECT value FROM scheduler_state WHERE key=?", (_PREMARKET_SCHEDULE_KEY,)).fetchone()
            if row and json.loads(row[0])["schedule"] == schedule:
                return row[0]
            state = json.dumps({"schedule": schedule, "observed_at": at.astimezone(timezone.utc).isoformat()})
            conn.execute(
                "INSERT INTO scheduler_state(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value "
                "WHERE json_extract(scheduler_state.value,'$.schedule') <> json_extract(excluded.value,'$.schedule')",
                (_PREMARKET_SCHEDULE_KEY, state),
            )
            return conn.execute("SELECT value FROM scheduler_state WHERE key=?", (_PREMARKET_SCHEDULE_KEY,)).fetchone()[0]

    def _record_missed_premarket(self, slot_key: str, slot: datetime, at: datetime, schedule_state: str) -> None:
        from trade_compass_agent.bots import observations, premarket

        observed_at = datetime.fromisoformat(json.loads(schedule_state)["observed_at"])
        if observed_at > slot.astimezone(timezone.utc) + timedelta(seconds=GRACE_WINDOW_SECONDS):
            return
        planned, woke = slot.astimezone(_MARKET_ZONE), at.astimezone(_MARKET_ZONE)
        if planned.date() != woke.date():
            return
        phase = observations._market_phase(woke)
        if phase == "holiday_closed":
            return
        reason = f"自动盘前简报错过启动窗口。计划 {planned:%H:%M}，{woke:%H:%M} 发现未启动（上海时间）。"
        with sqlite3.connect(self._db_path, timeout=10) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            if not self._claim_premarket_slot(conn, slot_key, schedule_state):
                return
            run_id = self.run_store.record_unstarted_skip(conn, "premarket", reason, woke)
            premarket.record_missed_slot(conn, run_id, reason, planned, woke, phase)
        self._last_fired["premarket"] = slot_key

    def _claim_premarket_slot(self, conn: sqlite3.Connection, slot_key: str, schedule_state: str) -> bool:
        row = conn.execute("SELECT value FROM scheduler_state WHERE key=?", (_PREMARKET_SCHEDULE_KEY,)).fetchone()
        return bool(row and row[0] == schedule_state and self._claim_slot_in(conn, "premarket", slot_key))

    async def _execute_premarket_slot(self, job: JobDefinition, slot: datetime, slot_key: str,
                                      schedule_state: str) -> None:
        local_slot = slot.replace(tzinfo=None)

        def claim(conn: sqlite3.Connection) -> bool:
            # A worker can start late or wait for the SQLite writer. Recheck after acquiring it.
            now = datetime.now(slot.tzinfo).replace(tzinfo=None)
            elapsed = (now - local_slot).total_seconds()
            current = self.registry.get(job.id)
            return (not self._stop.is_set() and now.date() == local_slot.date()
                    and 0 <= elapsed <= GRACE_WINDOW_SECONDS
                    and current is not None and current.enabled and current.schedule == job.schedule
                    and self._schedule_zone == slot.tzinfo
                    and self._claim_premarket_slot(conn, slot_key, schedule_state))

        executor = self.executor
        market_day = slot.astimezone(_MARKET_ZONE).date() if job.trading_day_only else None
        from trade_compass_agent.ops.job_executor import _is_trading_day
        reason = "非交易日" if market_day and not _is_trading_day(market_day) else None
        with self.run_store.own_scheduled_slot(job.id, claim, skip_reason=reason) as run:
            if run is None:
                return
            self._last_fired[job.id] = slot_key
            logger.info("Firing job %s for slot %s", job.id, slot_key)
            if run.status == "running":
                await executor.execute_admitted(job, run, as_of=market_day)
        self.delivery.deliver(run, job.delivery)

    def _dispatch(self, name: str, execute) -> None:
        """Run admitted work without holding the scheduler's polling thread."""
        def worker():
            try:
                with calendar_root(self.config.data_dir):
                    execute()
            except Exception:
                logger.exception("Failed to execute job %s", name)
            finally:
                with self._workers_lock:
                    self._workers.discard(threading.current_thread())

        thread = threading.Thread(target=worker, name=f"scheduler-{name}", daemon=True)
        with self._workers_lock:
            self._workers.add(thread)
            try:
                thread.start()
            except Exception:
                self._workers.discard(thread)
                raise

    def _join_workers(self, timeout: float = 10) -> bool:
        deadline = time.monotonic() + timeout
        with self._workers_lock:
            workers = list(self._workers)
        for worker in workers:
            worker.join(timeout=max(0, deadline - time.monotonic()))
        return all(not worker.is_alive() for worker in workers)

    def _migrate_legacy_jsonl(self) -> None:
        """One-time import from legacy JSONL if it exists."""
        jsonl_path = self.config.data_dir / "job_runs.jsonl"
        if jsonl_path.exists():
            count = self.run_store.import_from_jsonl(jsonl_path)
            if count > 0:
                backup = jsonl_path.with_suffix(".jsonl.bak")
                jsonl_path.rename(backup)
                logger.info("Migrated %d legacy runs; original moved to %s", count, backup)

    @property
    def running(self) -> bool:
        return bool(self._running and self._thread and self._thread.is_alive())

    def start_background(self) -> None:
        if not self.config.scheduler.enabled:
            logger.info("Scheduler disabled in config")
            return
        if self.running:
            return
        if self._running:
            logger.warning("TickScheduler thread stopped unexpectedly; restarting")
        self._running = True
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="tick-scheduler")
        self._thread.start()
        logger.info("TickScheduler started (tick=%ds)", TICK_INTERVAL_SECONDS)

    def shutdown(self, *, wait: bool = True) -> None:
        self._running = False
        self._stop.set()
        if self._thread and wait:
            self._thread.join(timeout=10)
        if wait:
            self._join_workers()
        self._stop_research()
        self._thread = None
        logger.info("TickScheduler stopped")

    def start_blocking(self) -> None:
        self.start_background()
        try:
            while self._running:
                time.sleep(1)
        except KeyboardInterrupt:
            self.shutdown(wait=False)

    def reload(self) -> None:
        """Reload config and re-register jobs."""
        self.config = load_app_config()
        self._schedule_zone = _configured_zone(self.config)
        self.registry = JobRegistry()
        self.registry.from_config(self.config)
        self.hook_registry = create_default_registry()
        self.executor = JobExecutor(self.config, self.run_store, hook_registry=self.hook_registry)
        self.delivery = DeliveryRouter(self.config)
        self.prompt_executor = PromptJobExecutor(self.config, self.run_store)
        self.watch_plan_store = WatchPlanStore(self.config.data_dir / "watch_plans.json")
        self.watch_plan_monitor = WatchPlanMonitor(self.config, store=self.watch_plan_store)
        logger.info("TickScheduler reloaded")

    def list_jobs(self) -> list[JobDefinition]:
        from trade_compass_agent.ops.autonomous_trading import JOB_ID
        from trade_compass_agent.portfolio.trading_policy import AutonomousTradingStore

        enabled = AutonomousTradingStore(self.config.data_dir).read()
        return [replace(job, enabled=enabled) if job.id == JOB_ID else job
                for job in self.registry.all()]

    def run_job_now(self, job_id: str, trigger: str = "api") -> None:
        """Manually trigger a job; api/cli triggers bypass schedule and trading-day gates."""
        job = self.registry.get(job_id)
        if not job:
            raise ValueError(f"Unknown job: {job_id}")
        asyncio.run(self._execute_and_deliver(job, trigger=trigger))

    # -- Internal loop --

    def _run_loop(self) -> None:
        stop = self._stop
        calendar = CalendarSync(self.config.data_dir, stop.is_set)
        try:
            while not stop.is_set():
                try:
                    if calendar.data_dir != self.config.data_dir:
                        calendar = CalendarSync(self.config.data_dir, stop.is_set)
                    calendar.poll()
                    if not stop.is_set():
                        self._tick()
                except Exception:
                    logger.exception("Tick error")
                stop.wait(TICK_INTERVAL_SECONDS)
        finally:
            if stop is self._stop:
                self._stop_research()

    def _stop_research(self):
        if self._research is not None:
            try:
                self._research.checks.stop_heartbeat()
            except Exception:
                logger.exception("Failed to retire research heartbeat")

    def _tick_research(self):
        from trade_compass_agent.ops.research_executor import ResearchTaskExecutor
        from trade_compass_agent.ops.research_tasks import ResearchTaskService

        stop = self._stop
        if stop.is_set() or not self.config.scheduler.enabled:
            self._stop_research()
            return
        if self._research is None or self._research.config is not self.config:
            self._research = ResearchTaskService(self._db_path, config=self.config)
        service = self._research
        checks = service.checks
        checks.maintain()
        if stop.is_set():
            checks.stop_heartbeat()
            return
        # A delivery failure must not starve unrelated checks. The durable
        # outbox will be retried on the next tick, even without a model.
        try:
            checks.deliver_pending()
        except Exception:
            logger.exception("Research notification delivery failed")
        check = checks.claim()
        if check is None:
            return

        def execute():
            ResearchTaskExecutor(service, is_stopped=stop.is_set).execute(check)
            checks.deliver_pending()

        try:
            self._dispatch("research", execute)
        except Exception:
            checks.finish(check, error="Research worker could not start", reason="interrupted")
            raise

    def _reap_stale_runs(self) -> None:
        self.run_store.reap_interrupted_runs()
        self.run_store.reap_orphan_step_runs()

    def _tick(self) -> None:
        with calendar_root(self.config.data_dir):
            self._tick_jobs()

    def _tick_jobs(self) -> None:
        now = datetime.now()
        self._reap_stale_runs()
        try:
            self._tick_research()
        except Exception:
            logger.exception("Research scheduler tick failed")
        if self.delivery._deliveries.has_due():
            self._dispatch("delivery-retry", self.delivery.retry_due)
        try:
            sweep_scheduler_sessions(self.config.data_dir)
        except Exception:
            logger.exception("Scheduler session cleanup failed")
        try:
            self.watch_plan_monitor.tick(now)
        except Exception:
            logger.exception("Watch-plan monitor tick failed")
        from trade_compass_agent.bots import job_run_events, paper_trade_events, watch_plan_events

        self.watch_plan_file_version = watch_plan_events.synchronize(
            self.config.data_dir, self.config.memory_dir, self.watch_plan_file_version,
        )
        self.paper_trade_file_version = paper_trade_events.synchronize(
            self.config.data_dir, self.config.memory_dir, self.paper_trade_file_version,
        )
        job_run_events.synchronize(self.config)
        # Built-in jobs
        for job in self.list_jobs():
            if not job.enabled:
                continue
            # Earlier workflows may take minutes; do not use their stale start time.
            from trade_compass_agent.ops.autonomous_trading import JOB_ID, skip_reason
            zone = self._schedule_zone
            if job.id == JOB_ID:
                from trade_compass_agent.runtime.tools.portfolio import _market_now
                zone = _MARKET_ZONE
                now = _market_now()
                if skip_reason(self.config.data_dir):
                    continue
            else:
                scheduled_now = datetime.now(zone)
                now = scheduled_now.replace(tzinfo=None)
            if job.id == "premarket":
                schedule_state = self._observe_premarket_schedule(job, scheduled_now)
            slot = _compute_slot(job, now)
            if slot is None:
                continue
            slot_key = slot.strftime("%Y-%m-%d %H:%M")
            if self._last_fired.get(job.id) == slot_key:
                continue
            if (now - slot).total_seconds() > GRACE_WINDOW_SECONDS:
                if job.id == "premarket":
                    self._record_missed_premarket(slot_key, slot.replace(tzinfo=zone),
                                                  scheduled_now, schedule_state)
                continue
            if job.id == "premarket":
                self._dispatch(job.id, lambda job=job, slot=slot.replace(tzinfo=zone), key=slot_key, state=schedule_state:
                               asyncio.run(self._execute_premarket_slot(job, slot, key, state)))
                continue
            if not self._claim_slot(job.id, slot_key):
                continue
            logger.info("Firing job %s for slot %s", job.id, slot_key)
            market_day = slot.replace(tzinfo=zone).astimezone(_MARKET_ZONE).date() if job.trading_day_only else None
            self._dispatch(job.id, lambda job=job, as_of=market_day:
                           asyncio.run(self._execute_and_deliver(job, trigger="scheduler", as_of=as_of)))

        # User-created prompt jobs
        for pjob in self.prompt_store.list_enabled():
            now = datetime.now()
            slot = _compute_prompt_slot(pjob, now)
            if slot is None:
                continue
            slot_key = slot.strftime("%Y-%m-%d %H:%M")
            pjob_key = f"prompt:{pjob.id}"
            if self._last_fired.get(pjob_key) == slot_key:
                continue
            if (now - slot).total_seconds() > GRACE_WINDOW_SECONDS:
                continue
            market_only = pjob.trading_day_only or re.match(r"trading_day\s+", pjob.schedule.strip())
            if market_only and not _is_trading_day_cached(slot.date()):
                continue
            if not self._claim_slot(pjob_key, slot_key):
                continue
            logger.info("Firing prompt job %s (%s) for slot %s", pjob.name, pjob.id, slot_key)
            executor = self.prompt_executor
            self._dispatch(pjob_key, lambda pjob=pjob, executor=executor: executor.execute(pjob, trigger="scheduler"))

    async def _execute_and_deliver(self, job: JobDefinition, trigger: str = "scheduler", *, as_of: date | None = None) -> None:
        run = await self.executor.execute(job, trigger=trigger, as_of=as_of)
        self.delivery.deliver(run, job.delivery)


# ---------------------------------------------------------------------------
# Schedule parsing
# ---------------------------------------------------------------------------

_WEEKDAY_MAP = {
    "mon": 0, "tue": 1, "wed": 2, "thu": 3,
    "fri": 4, "sat": 5, "sun": 6,
}


def _parse_schedule_slot(schedule: str, now: datetime) -> datetime | None:
    """Unified schedule parser. Returns the most recent eligible fire slot, or None.

    Supported formats:
    - "trading_day HH:MM"     — daily at HH:MM on trading days
    - "sat HH:MM" / "mon HH:MM" — weekly on a specific weekday
    - "every 2h" / "every 30m" — interval-based
    - "once YYYY-MM-DDTHH:MM" — one-shot at a specific datetime
    - "cron M H D MON DOW"    — standard 5-field cron (minute hour day month weekday)
    """
    schedule = schedule.strip()

    if schedule == "trading_session 30m":
        from trade_compass_agent.ops.autonomous_trading import latest_slot
        return latest_slot(now)

    # "trading_day HH:MM"
    m = re.match(r"trading_day\s+(\d{1,2}:\d{2})", schedule)
    if m:
        h, mi = map(int, m.group(1).split(":"))
        slot = now.replace(hour=h, minute=mi, second=0, microsecond=0)
        return slot if slot <= now else None

    # "cron M H D MON DOW" — 5-field cron expression
    m = re.match(r"cron\s+(.+)$", schedule)
    if m:
        return _match_cron(m.group(1).strip(), now)

    # @shortcuts: @yearly, @monthly, @weekly, @daily, @hourly
    shortcut = _CRON_SHORTCUTS.get(schedule.lower())
    if shortcut is not None:
        return _match_cron(shortcut, now)

    # "sat 10:00" / "mon 09:00" etc.
    m = re.match(r"(\w{3})\s+(\d{1,2}:\d{2})", schedule)
    if m:
        day_str, hhmm = m.group(1), m.group(2)
        target_weekday = _WEEKDAY_MAP.get(day_str.lower())
        if target_weekday is None:
            logger.warning("Unknown weekday: %s", day_str)
            return None
        if now.weekday() != target_weekday:
            return None
        h, mi = map(int, hhmm.split(":"))
        slot = now.replace(hour=h, minute=mi, second=0, microsecond=0)
        return slot if slot <= now else None

    # "every 2h" / "every 30m" / "every 4h30m"
    m = re.match(r"every\s+(?:(\d+)h)?(?:(\d+)m)?$", schedule)
    if m and (m.group(1) or m.group(2)):
        hours = int(m.group(1) or 0)
        minutes = int(m.group(2) or 0)
        interval = timedelta(hours=hours, minutes=minutes)
        if interval.total_seconds() <= 0:
            return None
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        slot = midnight
        best = None
        while slot <= now:
            best = slot
            slot += interval
        return best

    # "once YYYY-MM-DDTHH:MM"
    m = re.match(r"once\s+(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})", schedule)
    if m:
        target = datetime.fromisoformat(m.group(1))
        if target <= now:
            return target
        return None

    logger.warning("Unsupported schedule format: %s", schedule)
    return None


# ---------------------------------------------------------------------------
# Cron helpers (no external dependency, POSIX-compatible)
# ---------------------------------------------------------------------------

_CRON_SHORTCUTS: dict[str, str] = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}

_DOW_NAMES: dict[str, int] = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}

_MONTH_NAMES: dict[str, int] = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _match_cron(expr: str, now: datetime) -> datetime | None:
    """Match a 5-field cron expression against `now`. Returns the slot if matched.

    Fields: minute hour day-of-month month day-of-week
    Day-of-week follows POSIX: 0=Sun, 1=Mon ... 6=Sat (7=Sun also accepted).
    Supports named days (MON-SUN) and months (JAN-DEC).
    """
    fields = expr.split()
    if len(fields) != 5:
        logger.warning("Invalid cron expression (need 5 fields): %s", expr)
        return None

    minute_f, hour_f, dom_f, month_f, dow_f = fields

    # Convert Python weekday (0=Mon..6=Sun) to POSIX (0=Sun..6=Sat)
    posix_dow = (now.weekday() + 1) % 7

    if not _cron_field_matches(month_f, now.month, 1, 12, _MONTH_NAMES):
        return None
    if not _cron_field_matches(dom_f, now.day, 1, 31):
        return None
    if not _cron_field_matches(dow_f, posix_dow, 0, 7, _DOW_NAMES):
        return None
    if not _cron_field_matches(hour_f, now.hour, 0, 23):
        return None
    if not _cron_field_matches(minute_f, now.minute, 0, 59):
        return None

    return now.replace(second=0, microsecond=0)


def _cron_field_matches(
    field: str,
    value: int,
    lo: int,
    hi: int,
    name_map: dict[str, int] | None = None,
) -> bool:
    """Check if `value` matches a single cron field.

    Supports: *, single value, comma list, range (1-5), step (*/15, 10-20/5),
    and named values via name_map (e.g. MON, JAN).
    """
    field = field.lower()

    for part in field.split(","):
        part = part.strip()
        if part == "*":
            return True

        # Resolve names before numeric parsing
        part = _resolve_names(part, name_map)

        # */N  or  range/N
        if "/" in part:
            base, step_s = part.split("/", 1)
            step = int(step_s)
            if step <= 0:
                continue
            if base == "*":
                if (value - lo) % step == 0:
                    return True
            elif "-" in base:
                r_lo, r_hi = map(int, base.split("-", 1))
                if r_lo <= value <= r_hi and (value - r_lo) % step == 0:
                    return True
            continue

        # range: e.g. 1-5
        if "-" in part:
            r_lo, r_hi = map(int, part.split("-", 1))
            if r_lo <= value <= r_hi:
                return True
            continue

        # single value
        if int(part) == value:
            return True

    return False


def _resolve_names(token: str, name_map: dict[str, int] | None) -> str:
    """Replace named tokens (e.g. 'mon', 'jan') with their numeric equivalents."""
    if name_map is None:
        return token
    for name, num in name_map.items():
        token = token.replace(name, str(num))
    return token


def _compute_slot(job: JobDefinition, now: datetime) -> datetime | None:
    return _parse_schedule_slot(job.schedule, now)


def _compute_prompt_slot(pjob: PromptJob, now: datetime) -> datetime | None:
    # The workbench stores "daily" jobs as fixed-time cron. Keep the stored
    # format and recover the most recent slot through the scheduler's grace window.
    daily = re.fullmatch(r"cron\s+(\d{1,2})\s+(\d{1,2})\s+\*\s+\*\s+\*", pjob.schedule.strip())
    if daily:
        minute, hour = map(int, daily.groups())
        if minute >= 60 or hour >= 24:
            return None
        slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if slot > now:
            slot -= timedelta(days=1)
        return slot if (now - slot).total_seconds() <= GRACE_WINDOW_SECONDS else None
    return _parse_schedule_slot(pjob.schedule, now)


def _configured_zone(config: AppConfig) -> ZoneInfo | None:
    try:
        return ZoneInfo(config.scheduler.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Unrecognized scheduler time zone; using the host-local schedule")
        return None


def _is_trading_day_cached(day: date) -> bool:
    # Only the verified calendar file is cached. A weekday guess can change mid-run.
    from trade_compass_agent.ops.trading_calendar import is_trading_day
    return is_trading_day(day)


# ---------------------------------------------------------------------------
# Module-level active scheduler (same pattern as old scheduler.py)
# ---------------------------------------------------------------------------

_active_scheduler: TickScheduler | None = None


def set_active_scheduler(scheduler: TickScheduler | None) -> None:
    global _active_scheduler
    _active_scheduler = scheduler


def get_active_scheduler() -> TickScheduler | None:
    return _active_scheduler


def reload_active_scheduler() -> bool:
    active = get_active_scheduler()
    if active is None:
        return False
    active.reload()
    return True
