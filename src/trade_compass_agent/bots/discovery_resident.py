"""Prepare public observations off the supervisor thread. Only BotService claims work."""
from datetime import date
import logging
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool
import requests

from trade_compass_agent.bots import discovery as worker
from trade_compass_agent.evaluation.discovery_bot import ScopeChanged

logger = logging.getLogger(__name__)


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    bot_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    start: date
    end: date
    period: date
    local_updates: StrictBool = False
    watch: Literal[True] = True
    continuous: Literal[True] = True
    native_research: Literal[True] = True
    as_of: None = None


class Resident:
    def __init__(self, service, config, binding, stop, *, managed=None):
        self.managed = managed
        self.service, self.config, self.stop = service, config, stop
        self.lane = self.future = None
        self.status = {"stage": "starting"}
        self.next_check = 0
        try:
            self.args = None if managed else Binding.model_validate_json(binding)
            if config.llm.provider != "codex" or not config.llm.model:
                raise ValueError("Codex required")
        except ValueError as exc:
            self.block(exc)

    def block(self, exc):
        self.status = dict(stage="blocked", cause=type(exc).__name__)
        logger.warning("Native discovery blocked: %s", type(exc).__name__)

    def claimed(self):
        self.status = dict(self.status, stage="running")
        self.next_check = 0

    def poll(self, pool):
        if self.stop.is_set() or self.status["stage"] == "blocked":
            return None
        if self.future is not None:
            if not self.future.done():
                return None
            future, self.future = self.future, None
            try:
                self.status = future.result()
            except Exception as exc:
                self.block(exc)
                return None
            self.next_check = time.monotonic() + 30
        if time.monotonic() >= self.next_check:
            self.future = pool.submit(self.prepare)
            return None
        if self.status["stage"] == "pending":
            return self.lane
        return None

    def prepare(self):
        with worker.calendar_root(self.service.data_dir):
            return self._prepare()

    def _prepare(self):
        if self.stop.is_set():
            return dict(stage="stopping")
        if not self.lane or self.managed:
            try:
                args = self.args
                if self.managed:
                    from trade_compass_agent.bots.discovery_settings import binding
                    args = binding(self.service, self.config, *self.managed)
                if not self.lane or args != self.args:
                    self.lane, self.anchor = worker.bind(self.service, self.config, args)
                    self.args = args
            except PermissionError:
                return dict(stage="inactive")
            self.lane.is_stopping = self.stop.is_set
        lane = self.lane
        if lane.local_updates:
            from trade_compass_agent.bots.discovery_delivery import drain
            drain(self.service, lane.bot_id, notify=lane.notify and self.config.notifications.enabled,
                  max_records=self.config.notifications.max_records)
        state = lane.snapshot()
        stage = worker.phase(state)
        last = (state.get("frontier") or {}).get("day")
        if stage not in ("waiting", "stopped", "pending"):
            return dict(stage=stage, day=last)
        with self.service.connect() as db:
            bot = self.service._bot(db, lane.bot_id)
            if not lane.authorized(bot):
                return dict(stage="inactive", day=last)
            from trade_compass_agent.bots.store import now as timestamp
            limited = self.service._model_limited_until(db, self.config, timestamp())
            wait = dict(reason="model_cooldown", reset_at=limited) if limited else None
        if stage == "pending":
            if self.managed:
                with self.service.connect(write=True) as db:
                    bot = self.service._bot(db, lane.bot_id)
                    if lane.authorized(bot) and lane.reconcile_pending(db, lane._book(db), bot):
                        state = lane._book(db).snapshot()
                        stage = worker.phase(state)
            if stage not in ("waiting", "stopped"):
                return dict(stage=stage, day=last, waiting=wait)
        plan = lane.plan
        index = state["index"] + 1
        extend = index == len(plan.sessions)
        now = worker.datetime.now(worker.shadow.ZONE)
        if self.managed:
            from trade_compass_agent.bots.discovery_settings import observation_due
            day = observation_due(plan, index)
            if now.date() > day:
                day = now.date() if worker.is_trading_day(now.date()) else worker.next_trading_day(now.date())
        else:
            day = worker.next_trading_day(plan.sessions[-1]) if extend else plan.sessions[index]
            if not worker.is_trading_day(day):
                raise ValueError("观察窗口包含新公布的休市日，请核对原计划。")
        info = dict(day=last, next_day=str(day))
        if now.date() > day:
            return dict(stage="missed", **info)
        if now.date() < day or now.hour < 19:
            return dict(stage="waiting", **info)
        if state["retry_at"] > time.time():
            return dict(stage="cooldown", retry_at=state["retry_at"], cause=state.get("observation_error"), **info)
        try:
            options = {}
            if self.managed:
                from trade_compass_agent.bots.discovery_settings import schedule_today
                options["statement_cache"] = schedule_today(lane, state, day)
            elif extend:
                worker.extend(lane, day, self.anchor)
            if self.stop.is_set():
                return dict(stage="stopping", **info)
            worker.shadow.advance_shadow(lane, worker.prev_trading_day(lane.plan.sessions[0]),
                                         lane.plan.period, day, online=True, adaptive=True, **options)
        except (requests.RequestException, TimeoutError, worker.shadow.ObservationUnavailable) as exc:
            # Only retry read-only acquisition. Keep the deadline and cause on
            # the same cursor across restarts, never postpone a newer claim.
            retry_at = time.time() + 300
            with self.service.connect(write=True) as db:
                if self.stop.is_set() or not lane.settings_current(db):
                    return dict(stage="inactive", **info)
                with lane._book(db)._transaction() as current:
                    if (current["index"] != state["index"]
                            or worker.phase(current) not in ("waiting", "stopped")):
                        return dict(stage=worker.phase(current), **info)
                    current["retry_at"] = max(current["retry_at"], retry_at)
                    current["observation_error"] = type(exc).__name__
            return dict(stage="cooldown", cause=type(exc).__name__, retry_at=retry_at, **info)
        except ScopeChanged:
            # No slot was claimed. The next ordinary poll refreshes the
            # binding and checks the current grant before any work.
            return dict(stage="inactive", **info)
        except (PermissionError, ValueError):
            # Owner actions can race slow collection. Never undo them to advance the cursor.
            if self.stop.is_set():
                return dict(stage="stopping", **info)
            with self.service.connect() as db:
                if not lane.settings_current(db):
                    return dict(stage="inactive", **info)
            current = worker.phase(lane.snapshot())
            if current in ("paused", "revoked", "sealed"):
                return dict(stage=current, **info)
            with self.service.connect() as db:
                if not lane.authorized(self.service._bot(db, lane.bot_id)):
                    return dict(stage="inactive", **info)
            raise
        return dict(stage=worker.phase(lane.snapshot()), day=str(day), waiting=wait)
