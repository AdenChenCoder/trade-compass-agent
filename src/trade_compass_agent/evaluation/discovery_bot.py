"""Opt-in binding of a frozen public discovery plan to one Bot's work ledger."""

from contextlib import contextmanager
import time

from pydantic import ValidationError

from trade_compass_agent.bots import discovery_book
from trade_compass_agent.bots.store import now
from trade_compass_agent.evaluation.discovery_schedule import (
    GapStudy, Plan, Supervisor, _due, _done, _expire, _hash, _log, review_packet,
)
from trade_compass_agent.llm.providers import check_execution_active, create_chat_client


class ScopeChanged(PermissionError):
    """Collection raced an account, capability or tracking change. Rebind before claiming."""


class _Book(Supervisor):
    """Use the caller's BotService transaction, never a second SQLite writer."""

    def __init__(self, db, bot_id, plan):
        self.db, self.bot_id = db, bot_id
        self._bind(None, plan, time.time)

    def _check_plan(self, state):
        if state.get("active_window", state["plan"]) != self.identity:
            raise ValueError("discovery plan changed")

    def _interrupted(self, lease):
        if not lease or not lease.get("run_id"):
            return False
        job = self.db.execute("SELECT status FROM job_runs WHERE id=?", (lease["run_id"],)).fetchone()
        return not job or job[0] != "running"

    def peek(self):
        state = discovery_book.load(self.db, self.bot_id)
        if not state:
            raise ValueError("missing discovery book")
        self._check_plan(state)
        lease = state["lease"]
        if lease and (lease["until"] <= self.clock() or self._interrupted(lease)):
            return None
        return self._view(state)

    @contextmanager
    def _transaction(self):
        with discovery_book.transition(self.db, self.bot_id) as state:
            if state:
                self._check_plan(state)
                _expire(state, self.clock())
                if self._interrupted(state["lease"]):
                    _release(state, "interrupted")
            yield state


def _release(state, cause):
    lease = state["lease"]
    topic = state["topics"][lease["key"]]
    if lease["started"]:
        _done(topic, "uncertain" if cause == "interrupted" else cause)
    _log(state, lease["key"], cause, charged=lease["started"], run_id=lease.get("run_id"))
    state["lease"] = None


class BotDiscovery:
    """Explicit registration only. No publication unless opted in by the local worker."""

    recoverable = frozenset({"uncertain", "execution_failed", "incomplete", "model_limited"})

    def __init__(self, service, bot_id, plan: Plan, *, factory=create_chat_client, settings_revision=None):
        self.settings_revision = settings_revision
        self.notify = True
        self.independent_review = False
        self.is_stopping = None
        self.native_research = False
        self.live_web = False
        self.continuous = False
        self.research_account = None
        self.comparison_symbols = ()
        self.position_grant = None
        self.local_updates = False
        self.brief_at = None
        self.review_lessons = False
        self.method_memory = None
        self.service, self.bot_id, self.plan, self.factory = service, bot_id, plan, factory
        with service.connect(write=True) as db:
            service._bot(db, bot_id)
            if not self.settings_current(db):
                raise PermissionError("日常研究与独立研究不能共用同一份研究记录。")
            discovery_book.install(db)
            self._book(db)._initialize(resident=settings_revision is not None)

    def settings_current(self, db):
        from trade_compass_agent.bots.discovery_settings import matches
        return matches(db, self.bot_id, self.settings_revision)

    def _book(self, db):
        return _Book(db, self.bot_id, self.plan)

    def check_service(self, service):
        if (service.db_path.resolve() != self.service.db_path.resolve()
                or service.owner_id != self.service.owner_id):
            raise ValueError("wrong Bot service")

    @staticmethod
    def authorized(bot):
        caps = bot["spec"]["capabilities"]
        return (bot["lifecycle"] == "active" and bot["spec"]["autonomy_enabled"]
                and caps["market_data"] and caps["quantitative_research"] and caps["pdf_filing_evidence"])

    def advance(self, frame, *, cases=None, scope=None, epoch=None):
        with self.service.connect(write=True) as db:
            if not self.settings_current(db) or (self.is_stopping and self.is_stopping()):
                raise PermissionError("supervisor stopped")
            bot = self.service._bot(db, self.bot_id)
            if not self.authorized(bot):
                raise PermissionError("discovery disabled")
            if self.settings_revision is not None:
                from trade_compass_agent.bots.discovery_settings import review_scope
                from trade_compass_agent.ops.trading_calendar import is_trading_day
                if not is_trading_day(frame.day):
                    raise ScopeChanged("交易日历已更新。")
                if cases is None or not scope:
                    raise ValueError("missing daily research scope")
                if scope != review_scope(self.service, db, bot):
                    raise ScopeChanged("research scope changed")
            book = self._book(db)
            with book._transaction() as state:
                if state["index"] >= 0 and state.get("native_research", False) != self.native_research:
                    raise ValueError("不能切换已有研究账本的执行方式。")
                if self.native_research:
                    state["native_research"] = True
                if cases and state.get("followup_epoch", 0) != epoch:
                    # The owner can intervene while acquisition is off the main thread.
                    # Never install a hit for a case paused or resumed since it began.
                    cases = {key: value for key, value in cases.items()
                             if state.get("followup_controls", {}).get(key, {}).get("revision", 0) <= epoch}
            book.advance(frame, cases=cases)

    def publish(self, filing):
        with self.service.connect(write=True) as db:
            if not self.authorized(self.service._bot(db, self.bot_id)):
                raise PermissionError("discovery disabled")
            self._book(db).publish(filing)

    def snapshot(self):
        with self.service.connect() as db:
            db.execute("BEGIN")
            if (snapshot := self._book(db).peek()) is not None:
                return snapshot
        # Only interrupted or expired claims require a writer. Recheck ownership
        # in a new transaction in case a lease renewed after our read.
        with self.service.connect(write=True) as db:
            return self._book(db).snapshot()

    def seal(self):
        with self.service.connect(write=True) as db:
            self._book(db).seal()

    def revoke(self):
        with self.service.connect(write=True) as db:
            self._book(db).control(revoke=True)

    def reconcile_pending(self, db, book, bot):
        """Recheck the observation clock at reservation, including cached ready lanes."""
        if self.settings_revision is None or not self.native_research or not self.settings_current(db):
            return False
        from trade_compass_agent.bots import discovery as worker
        current = worker.datetime.now(worker.shadow.ZONE)
        with book._transaction() as state:
            if worker.phase(state) != "pending" or (self.is_stopping and self.is_stopping()):
                return False
            day = self.plan.sessions[state["index"]]
            key = f"new/@market/{day}"
            topic = state["topics"][key]
            checkpoint = state.get("native_checkpoint")
            if checkpoint or topic.get("deferred") or "native_resume" in topic["pending"]:
                # Owner approval and admission may be separated by a restart,
                # a scope change or a new close. Preserve evidence for review.
                from trade_compass_agent.evaluation.discovery_sources import latest_close
                expired = self.live_web and day != latest_close()
                if checkpoint:
                    valid = checkpoint.get("topic") == key and self.workspace_matches(
                        state, checkpoint, bot, str(day), scope=self._scope(),
                        independent_review=self.independent_review, live_web=self.live_web)
                else:
                    valid = "native_resume" not in topic["pending"]
                if valid and not expired:
                    return False
                _done(topic, "incomplete")
                _log(state, key, "resume_invalidated", cause="expired" if expired else "scope_changed")
                return True
            following = worker.next_trading_day(day)
            if current.date() < following or (current.date() == following and current.hour < 19):
                return False
            if (topic["pending"] != ["market"] or topic["used"] or topic.get("deferred") or topic["status"] != "open"
                    or state["frontier"]["day"] != str(day)):
                return False
            _done(topic, "closed")
            state["frontier"].update(stopped=True, stop_reason="observation_superseded")
            _log(state, key, "observation_superseded", day=str(day), as_of=str(current.date()))
            return True

    def reserve(self, db, bot, run_id, config):
        if (not self.settings_current(db) or not self.authorized(bot) or not config or config.llm.provider != "codex" or not config.llm.model):
            return None
        book = self._book(db)
        if self.reconcile_pending(db, book, bot):
            return None
        result = book.claim(daily=self.settings_revision is not None)
        if not result:
            return None
        token, packet = result
        with book._transaction() as state:
            if state.get("native_research", False) != self.native_research:
                raise ValueError("研究执行方式不匹配。")
            if self.native_research:
                if ((bool(self.research_account) != bool(self.position_grant))
                        or self.review_lessons or self.method_memory or "market" not in packet):
                    raise ValueError("原生研究仅可领取独立公开市场任务。")
                packet["native_research"] = True
                if self.settings_revision is not None:
                    state["managed_enabled"] = True
                if self.independent_review:
                    packet["independent_review"] = True
                checkpoint = state.get("native_checkpoint")
                state["lease"]["followup_epoch"] = (checkpoint.get("followup_epoch", 0) if checkpoint
                                                    else state.get("followup_epoch", 0))
                packet["sources_enabled"] = bot["spec"]["capabilities"]["web_research"]
                packet["live_web"] = self.live_web
                if self.position_grant or self.comparison_symbols:
                    from trade_compass_agent.bots.discovery_portfolio import benchmark_scope
                    _, _, _, scope = benchmark_scope(
                        self.service.data_dir, self.bot_id, state, packet, self.comparison_symbols,
                        grant=self.position_grant, account=self.research_account, bot=bot)
                    packet["public_symbols"] = sorted(self.comparison_symbols)
                    packet["benchmark_codes"] = sorted(scope)
                    packet["benchmark_scope"] = self._scope()
                if self.live_web:
                    from trade_compass_agent.evaluation.discovery_sources import latest_close
                    if not packet["sources_enabled"] or packet["day"] != str(latest_close()):
                        raise PermissionError("实时网络研究只允许最近已收盘交易日和已授权的公开网络。")
                if previous := state.get("native_checkpoint"):
                    self._verify_workspace(state, previous, bot, packet["day"])
                    if previous["topic"] != state["lease"]["key"]:
                        raise ValueError("研究课题不匹配。")
            if not self.native_research and self.research_account is not None and "market" in packet and state.get("compare_drivers"):
                from trade_compass_agent.bots.discovery_portfolio import public_scope
                boards = public_scope(self.service.data_dir, self.research_account, bot, state, packet)
                if boards:
                    packet["comparison_boards"] = boards
            if (not self.native_research and (self.comparison_symbols or self.position_grant) and state.get("compare_drivers")
                    and not packet.get("driver_correction") and not packet.get("wake")
                    and ("market" in packet or "direction" in packet or "checkpoint" in packet)):
                from trade_compass_agent.bots.discovery_portfolio import benchmark_context
                packet["public_benchmarks"] = benchmark_context(
                    self.service.data_dir, self.bot_id, state, packet, self.comparison_symbols,
                    grant=self.position_grant, account=self.research_account, bot=bot)
                if not packet["public_benchmarks"]:
                    del packet["public_benchmarks"]
            if self.continuous and not self.native_research and state.get("gap_mode"):
                from trade_compass_agent.evaluation.discovery_dependencies import attach
                attach(bot, state, packet)
            if self.continuous and not self.native_research and "market" in packet:
                from trade_compass_agent.evaluation.discovery_lessons import revisit
                revisit(self.service.data_dir / "discovery" / self.bot_id, state, packet)
                if packet.get("revisit") and state.get("judgment_links"):
                    from trade_compass_agent.bots.discovery_review import project
                    from trade_compass_agent.evaluation.discovery_dependencies import linked_disclosures
                    rows = project(self.bot_id, bot, state, {}, {})["items"]
                    affected = linked_disclosures(rows, state["judgment_links"], packet["revisit"], packet["day"])
                    if affected:
                        packet["linked_disclosures"] = affected
            if self.review_lessons and state.get("gap_mode"):
                from trade_compass_agent.evaluation.discovery_lessons import context
                context(bot, state, packet, self.method_memory)
            if self.local_updates and self.brief_at and (self.native_research or "online" in packet):
                from trade_compass_agent.bots.discovery_delivery import minute
                packet["briefing"] = dict(at=self.brief_at, now=minute())
                state["lease"]["briefing"] = packet["briefing"]
            if self.local_updates and packet.get("wake") and "online" in packet:
                from trade_compass_agent.bots.discovery_delivery import published_context
                published_context(self.service, db, bot, state, packet)
            state["lease"].update(run_id=run_id, packet_hash=_hash(packet))
            _log(state, state["lease"]["key"], "claimed", run_id=run_id)
        claim = {"discovery": self, "review_token": token, "packet": packet}
        if self.position_grant and ("comparison_check" in packet or self.native_research):
            claim["comparison_grant"] = self.position_grant
        return claim

    def _scope(self):
        from trade_compass_agent.bots.discovery_portfolio import benchmark_fingerprint

        return benchmark_fingerprint(self.bot_id, self.comparison_symbols, self.position_grant)

    @staticmethod
    def workspace_matches(state, previous, bot, day, *, scope, independent_review, live_web):
        return (previous.get("benchmark_scope") == scope
                and previous.get("independent_review", False) == independent_review
                and previous.get("day") == day and previous.get("inputs") == state["receipts"]
                and previous.get("revision") == bot["revision"] and previous.get("web") == live_web
                and isinstance(previous.get("actions"), list)
                and previous.get("digest") == _hash(previous["actions"]))

    def _verify_workspace(self, state, previous, bot, day):
        if not self.workspace_matches(state, previous, bot, day, scope=self._scope(),
                                      independent_review=self.independent_review, live_web=self.live_web):
            raise ValueError("不能复用已变化的研究范围、授权或工作记录。")

    def resume_native(self, day):
        with self.service.connect(write=True) as db:
            bot = self.service._bot(db, self.bot_id)
            with self._book(db)._transaction() as state:
                self.resume_saved(state, bot, day)

    def resume_saved(self, state, bot, day):
        cp = state.get("native_checkpoint")
        if (not self.native_research or not self.authorized(bot) or not cp or state["lease"]
                or state["revoked"] or state["paused"] or state.get("sealed")):
            raise ValueError("当前没有可安全恢复的原生研究。")
        self._verify_workspace(state, cp, bot, day)
        topic = state["topics"][cp["topic"]]
        if topic["status"] not in self.recoverable or topic.get("taken_over"):
            raise ValueError("研究状态不允许恢复。")
        topic["status"] = "open"
        _due(topic, "native_resume")
        _log(state, cp["topic"], "native_resume", previous_run=cp["run_id"], digest=cp["digest"])

    def _followup_controls(self):
        # A shared turn may outlive a per-hypothesis intervention.
        with self.service.connect() as db:
            return discovery_book.controls(db, self.bot_id)

    def _save_native(self, claim, snapshot_hash, actions):
        checkpoint = dict(day=claim["packet"]["day"], snapshot_hash=snapshot_hash, revision=claim["bot"]["revision"],
                          web=claim["packet"]["live_web"], benchmark_scope=self._scope(),
                          independent_review=self.independent_review, actions=actions, digest=_hash(actions))
        with self.service.connect(write=True) as db:
            if not self.service._valid(db, claim):
                raise RuntimeError("discovery grant changed")
            discovery_book.save_checkpoint(db, self.bot_id, claim["run_id"], checkpoint)

    def _check_grant(self, db, claim):
        if not self.settings_current(db):
            raise PermissionError("研究设置已改变。")
        grant = claim.get("comparison_grant")
        if claim["packet"].get("native_research") and grant != self.position_grant:
            raise PermissionError("持仓授权已改变。")
        if grant is None:
            return
        from trade_compass_agent.bots.discovery_portfolio import account_version

        bot = self.service._bot(db, self.bot_id)
        if (not bot["spec"]["capabilities"]["portfolio_readonly"] or grant != self.position_grant
                or grant != (self.research_account, account_version(self.service.data_dir))):
            raise PermissionError("账户授权或账本已改变，请重新确认共享范围。")

    def valid(self, db, claim):
        # The executor uses this check before dispatch, between tools and before
        # returning results, including nested research. A missing ledger revokes
        # the handoff just as a changed one does.
        try:
            self._check_grant(db, claim)
        except OSError:
            return False
        return self._owns_lease(db, claim)

    def _owns_lease(self, db, claim):
        lease = discovery_book.lease_for(db, self.bot_id, claim["run_id"])
        return bool(lease and lease.get("run_id") == claim["run_id"] and lease["token"] == claim["review_token"]
                    and lease["until"] > time.time() and lease["packet_hash"] == _hash(claim["packet"]))

    def release(self, db, claim, cause):
        # Revocation prevents research, not the cleanup of this exact lease.
        if not self._owns_lease(db, claim):
            return
        with self._book(db)._transaction() as state:
            lease = state["lease"]
            if not lease or lease.get("run_id") != claim["run_id"]:
                return
            topic = state["topics"][lease["key"]]
            if cause == "model_limited" and not topic.get("deferred"):
                # One confirmed provider rejection may resume after the shared cooldown.
                topic["deferred"] = True
                if lease["started"]:
                    if topic.get("watch", {}).get("state") == "running":
                        topic["watch"]["state"] = "ready"
                    state["used"] -= 1
                    state["daily"] -= 1
                    topic["used"] -= 1
                    if lease["pool"] == "reserved":
                        topic["reserve"] += 1
                    elif lease["pool"] == "exploration":
                        state["exploration"] += 1
                    lease["started"] = False
            _release(state, cause)

    def execute(self, service, claim, config):
        self.check_service(service)
        if config.data_dir.resolve() != service.data_dir.resolve():
            raise ValueError("wrong model usage root")
        token = claim["review_token"]
        with service.connect(write=True) as db:
            self._check_grant(db, claim)
            if (not service._valid(db, claim) or service._model_limited_until(db, config, now())
                    or not self._book(db).start(token)):
                raise RuntimeError("stale discovery claim")
        audit = {"run_id": claim["run_id"]}
        try:
            if claim["packet"].get("native_research"):
                from trade_compass_agent.evaluation.discovery_native import investigate

                from trade_compass_agent.llm.providers import llm_request_deadline
                from trade_compass_agent.runtime.turn_health import TurnHealth

                root = service.data_dir / "discovery" / self.bot_id
                health = TurnHealth(service.data_dir, turn_id=claim["run_id"], session_id=claim["session_id"],
                                    provider="codex", model=config.llm.model, idle=config.llm.timeout)
                with health.observe(), llm_request_deadline(None, is_cancelled=health.cancelled):
                    report = investigate(root, claim["packet"], self.snapshot(), self.factory(config),
                                         config.llm.model, controls=self._followup_controls,
                                         save=lambda digest, actions: self._save_native(claim, digest, actions))
                check_execution_active()
                with service.connect(write=True) as db:
                    if not service._valid(db, claim):
                        raise RuntimeError("discovery grant changed")
                    self._check_grant(db, claim)
                    ok = self._book(db).finish(token, audit=audit, native_report=report)
                    if ok and self.local_updates:
                        from trade_compass_agent.bots.discovery_delivery import enqueue
                        enqueue(db, service._bot(db, self.bot_id), self._book(db).snapshot(),
                                claim["run_id"], self.notify and config.notifications.enabled)
                    self._finish_job(db, claim, ok)
                return
            answer = review_packet(config, claim["packet"], audit, self.factory)
        except ValidationError:
            answer = None
        check_execution_active()
        expansion = None
        failure = None if answer else "incomplete"
        packet = claim["packet"]
        from trade_compass_agent.evaluation import discovery_sectors as sectors
        pick = getattr(answer, "selection" if "market" in packet else "redirect", None)
        options = packet["summaries"] if "market" in packet else packet.get("rotation", {}).get("options", {})
        comparison = None
        if isinstance(answer, sectors.Request) or (pick and pick.subject in options):
            from trade_compass_agent.evaluation.discovery_market import expand
            root = service.data_dir / "discovery" / self.bot_id
            try:
                if isinstance(answer, sectors.Request):
                    comparison = sectors.prepare(root, self.snapshot(), answer)
                else:
                    expansion = expand(root, packet, pick.subject, self.snapshot())
            except (OSError, ValueError, KeyError, TypeError) as exc:
                audit["cause"] = type(exc).__name__
                failure = "market_evidence_failed"
        check_execution_active()
        with service.connect(write=True) as db:
            if not service._valid(db, claim):
                raise RuntimeError("discovery grant changed")
            self._check_grant(db, claim)
            ok = self._book(db).finish(token, answer, failure=failure, audit=audit, expansion=expansion,
                                       comparison=comparison)
            if ok and self.local_updates and isinstance(answer, GapStudy) and answer.action != "fetch":
                from trade_compass_agent.bots.discovery_delivery import enqueue
                enqueue(db, service._bot(db, self.bot_id), self._book(db).snapshot(), claim["run_id"],
                        config.notifications.enabled)
            self._finish_job(db, claim, ok)

    @staticmethod
    def _finish_job(db, claim, ok):
        db.execute("UPDATE job_runs SET status=?,finished_at=?,error=? WHERE id=?",
                   ("completed" if ok else "failed", now(), None if ok else "研究证据或输出不完整", claim["run_id"]))
