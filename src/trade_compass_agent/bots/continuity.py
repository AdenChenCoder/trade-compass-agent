"""Recovery service using the pre-discovery Bot scheduling loop.

Keep the current storage and chat boundaries, including ownership checks.
No resident imports, discovery claims, or autonomous research delivery here.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import logging
import threading

from trade_compass_agent.bots.runtime import BotExecutor
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.ops.trading_calendar import CalendarSync, calendar_root

logger = logging.getLogger(__name__)


class ContinuitySupervisor:
    """Two work slots + two short coordination slots, database claims across processes."""

    def __init__(self, config, *, automatic=True):
        self.config, self.automatic = config.for_bot(), automatic
        self.research_automatic = False
        self.service = BotService(config.data_dir, config.memory_dir)
        self.executor = BotExecutor(self.config, self.service)
        self.stop_event = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bot")
        self.observation_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bot-observer")
        self.observation = None
        self.intraday_observation = None
        self.announcement_observation = None
        self.signal_observation = None
        self.risk_observation = None
        self.suspension_observation = None
        self.watch_plan_file_version = None
        self.paper_trade_file_version = None
        self.model_probe = None
        self.thread = None
        self.active = {}
        self.last_tick = None
        self.error = None

    def start(self):
        self.thread = threading.Thread(target=self._loop, name="bot-supervisor", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=3)
        for _, claim in tuple(self.active.values()):
            self.service.interrupt_for_shutdown(claim)
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.observation_pool.shutdown(wait=False, cancel_futures=True)

    def status(self):
        return {
            "running": bool(self.thread and self.thread.is_alive()),
            "automatic": self.automatic,
            "research_automatic": self.research_automatic,
            "model_configured": self.config.llm.provider not in {"", "disabled"},
            "last_tick": self.last_tick,
            "error": self.error,
        }

    def research_status(self, bot_id):
        return {"stage": "offline"}

    def _observe(self, probe):
        # The observation pool has its own threads and does not inherit the poller's context.
        with calendar_root(self.config.data_dir):
            return probe(self.service, config=self.config)

    def tick(self):
        from trade_compass_agent.bots import job_run_events, model_recovery, paper_trade_events, watch_plan_events
        from trade_compass_agent.bots.announcement_observations import maintain_announcement_observers
        from trade_compass_agent.bots.intraday_watch import maintain as maintain_intraday_watches
        from trade_compass_agent.bots.observations import maintain_price_observers
        from trade_compass_agent.bots.risk_observations import maintain_risk_observers
        from trade_compass_agent.bots.signal_observations import maintain_signal_observers
        from trade_compass_agent.bots.suspension_observations import maintain_suspension_observers

        self.service.maintain(automatic=self.automatic, research_automatic=self.research_automatic, config=self.config)
        self.watch_plan_file_version = watch_plan_events.synchronize(
            self.config.data_dir, self.config.memory_dir, self.watch_plan_file_version,
        )
        self.paper_trade_file_version = paper_trade_events.synchronize(
            self.config.data_dir, self.config.memory_dir, self.paper_trade_file_version,
        )
        job_run_events.synchronize(self.config)
        self.service.flush_outbox()
        for slot, probe in (("intraday_observation", maintain_intraday_watches),
                            ("observation", maintain_price_observers), ("announcement_observation", maintain_announcement_observers),
                            ("signal_observation", maintain_signal_observers), ("risk_observation", maintain_risk_observers),
                            ("suspension_observation", maintain_suspension_observers)):
            future = getattr(self, slot)
            if future is not None and future.done():
                setattr(self, slot, None)
                future.result()
                future = None
            if self.automatic and future is None:
                setattr(self, slot, self.observation_pool.submit(self._observe, probe))
        for run_id, (future, claim) in list(self.active.items()):
            if future.done():
                self.active.pop(run_id, None)
                try:
                    future.result()
                except Exception as exc:
                    self.service.fail(claim, "执行异常中断，已有记录已保留。", cause=type(exc).__name__)
        if not self.status()["model_configured"]:
            return
        if self.model_probe is not None and self.model_probe.done():
            probe_future, self.model_probe = self.model_probe, None
            probe_future.result()
        if self.model_probe is None and len(self.active) < 4:
            if probe := model_recovery.claim(self.service, self.config):
                self.model_probe = self.pool.submit(model_recovery.run, self.service, self.config, probe, self.stop_event.is_set)
        for purpose in ("coordinate", "coordinate", "work", "work", "assessment"):
            if len(self.active) + (self.model_probe is not None) >= 4:
                break
            if purpose == "assessment" and not self.automatic:
                continue
            if sum(1 for _, c in self.active.values() if c["purpose"] == purpose) >= 2:
                continue
            claim = self.service.claim(purpose, config=self.config)
            if claim:
                future = self.pool.submit(self.executor.execute, claim, service_stopping=self.stop_event.is_set)
                self.active[claim["run_id"]] = (future, claim)

    def _loop(self):
        calendar = CalendarSync(self.config.data_dir, self.stop_event.is_set)
        while not self.stop_event.is_set():
            try:
                if self.automatic:
                    calendar.poll()
                if self.stop_event.is_set():
                    break
                with calendar_root(self.config.data_dir):
                    self.tick()
                self.last_tick, self.error = datetime.now(timezone.utc).isoformat(), None
            except Exception as exc:
                self.error = type(exc).__name__
                logger.warning("Bot supervisor tick failed: %s", type(exc).__name__)
            self.stop_event.wait(2)
