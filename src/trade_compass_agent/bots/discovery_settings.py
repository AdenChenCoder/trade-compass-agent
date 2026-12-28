"""Owner-approved daily research. The Bot book owns observations, never the UI or a timer."""
from datetime import date
import json
from types import SimpleNamespace
from typing import Annotated

from pydantic import Field, StrictBool, model_validator

from trade_compass_agent.bots import discovery as worker
from trade_compass_agent.bots import discovery_book
from trade_compass_agent.evaluation import discovery_statements
from trade_compass_agent.evaluation.discovery_bot import ScopeChanged
from trade_compass_agent.bots import discovery_portfolio as portfolio
from trade_compass_agent.bots.discovery_review import _load
from trade_compass_agent.bots.discovery_criteria import Criteria
from trade_compass_agent.bots.models import Contract
from trade_compass_agent.bots.store import BotError, encode, now
from trade_compass_agent.portfolio.accounts import AccountStore


class Options(Contract):
    enabled: StrictBool = False
    local_updates: StrictBool = False
    notify: StrictBool = False
    brief_at: str | None = Field(None, pattern=r"^(?:19|2[0-3]):[0-5][0-9]$")
    live_web: StrictBool = False
    independent_review: StrictBool = False
    account_id: str | None = Field(None, min_length=1, max_length=128)
    share_position_symbols: StrictBool = False
    ledger: str | None = Field(None, pattern="^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def explicit_scope(self):
        if self.brief_at and not self.notify:
            raise ValueError("合并提醒需先开启本机提醒。")
        if self.notify and not self.local_updates:
            raise ValueError("本机提醒需同时开启主对话更新。")
        if not (bool(self.account_id) == self.share_position_symbols == bool(self.ledger)):
            raise ValueError("比较持仓需选择账户并明确授权共享当前账本的匹配代码。")
        if not self.enabled and any(v for v in self.model_dump().values()):
            raise ValueError("关闭时不能保留额外权限。")
        return self


class Change(Contract):
    request_id: str = Field(min_length=8, max_length=128)
    expected_revision: int = Field(ge=0, strict=True)
    bot_revision: int = Field(ge=1, strict=True)
    options: Options


def _settings(db, bot_id):
    row = db.execute("SELECT revision, data FROM bot_discovery_settings WHERE bot_id=?", (bot_id,)).fetchone()
    return (row[0], json.loads(row[1])) if row else (0, {})


def subscriptions(service):
    with service.connect() as db:
        return dict(db.execute(
            "SELECT s.bot_id,s.revision FROM bot_discovery_settings s JOIN bots b ON s.bot_id=b.id "
            "WHERE b.owner_id=? AND b.lifecycle='active' AND json_extract(s.data,'$.options.enabled')=1 ORDER BY s.bot_id",
            (service.owner_id,)))


def matches(db, bot_id, revision):
    row = db.execute("SELECT revision, json_extract(data, '$.options.enabled') FROM bot_discovery_settings "
                     "WHERE bot_id=?", (bot_id,)).fetchone()
    return row is None if revision is None else bool(row and row[0] == revision and row[1])


def _ledger(root):
    return worker.shadow._hash([part.hex() for part in portfolio.account_version(root)])


def accounts(service, bot_id):
    """Only a deliberate owner request can list accounts. No seed writes or positions in the response."""
    with service.connect() as db:
        bot = service._bot(db, bot_id)
        if not bot["spec"]["capabilities"]["portfolio_readonly"] or bot["lifecycle"] != "active":
            raise BotError("permission", "请先允许这位 Bot 只读查看持仓。", 403)
    try:
        root = service.data_dir
        version = _ledger(root)
        choices = AccountStore(root / "accounts.json", initialize=False).list()
        if version != _ledger(root):
            raise BotError("account_changed", "账户刚有变化，请重新选择。")
        return dict(ledger=version, accounts=[dict(id=a.id, name=a.name) for a in choices
                    if sum(x.kind == a.kind or x.id == a.id for x in choices) == 1])
    except (OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError):
        raise BotError("account_unavailable", "暂时无法核对模拟账户和成交记录。可仅研究公开市场。") from None


def _reason(bot, config, options):
    llm = config.for_bot().llm
    if llm.provider != "codex" or not llm.model:
        return "model"
    if not worker.BotDiscovery.authorized(bot):
        return "permission"
    if options.live_web and not bot["spec"]["capabilities"]["web_research"]:
        return "web"
    return None


def _current_grant(service, bot, options):
    if not options.account_id or not bot["spec"]["capabilities"]["portfolio_readonly"]:
        return None
    try:
        version = portfolio.account_version(service.data_dir)
    except OSError:
        return None
    if options.ledger == worker.shadow._hash([part.hex() for part in version]):
        return (options.account_id, version)
    return None


def _account_current(service, bot, options):
    return not options.account_id or bool(_current_grant(service, bot, options))


def _scope(service, bot, options):
    grant = _current_grant(service, bot, options)
    return dict(benchmark_scope=portfolio.benchmark_fingerprint(bot["id"], [], grant),
                live_web=options.live_web, sources_enabled=bot["spec"]["capabilities"]["web_research"])


def review_scope(service, db, bot):
    """Build the same access context as a new observation, once for the entire inbox."""
    revision, data = _settings(db, bot["id"])
    if not revision:  # Standalone books have their own external binding.
        return None
    options = Options.model_validate(data["options"])
    return _scope(service, bot, options) if options.enabled else None


def report_shared(service, bot, options, report):
    from trade_compass_agent.evaluation.discovery_followup import in_scope

    return options.enabled and in_scope(report, _scope(service, bot, options))


def view(service, config, bot_id):
    from trade_compass_agent.evaluation.discovery_followup import unreviewed

    with service.connect() as db:
        if not db.in_transaction:
            db.execute("BEGIN")
        bot = service._bot(db, bot_id)
        revision, data = _settings(db, bot_id)
        options = Options.model_validate(data.get("options", {}))
        try:
            _, state = _load(service, db, bot_id)
            blocked = "external" if state and not revision else _reason(bot, config, options)
            stage = worker.phase(state) if state else "not_started"
        except (BotError, TypeError, AttributeError, KeyError):
            if not revision:
                raise BotError("book_unavailable", "研究记录暂不可读，请检查本地数据。") from None
            state, stage, blocked = None, "unavailable", "unavailable"
        retry = service._model_limited_until(db, config.for_bot(), now()) if options.enabled else None
    caps = bot["spec"]["capabilities"]
    recovery = _recovery(state, options, revision) if not blocked else None
    if recovery and recovery["can_resume"]:
        # Preview without binding a worker or creating a book. The write path rechecks the live grant.
        from trade_compass_agent.evaluation.discovery_sources import latest_close
        grant = _current_grant(service, bot, options)
        try:
            recovery["can_resume"] = (
                (not options.live_web or recovery["day"] == str(latest_close()))
                and worker.BotDiscovery.workspace_matches(
                    state, state["native_checkpoint"], bot, recovery["day"],
                    scope=portfolio.benchmark_fingerprint(bot_id, [], grant),
                    independent_review=options.independent_review, live_web=options.live_web))
        except OSError:
            recovery["can_resume"] = False
    return dict(revision=revision, bot_revision=bot["revision"], options=options.model_dump(exclude={"ledger"}),
                recovery=recovery, last_ended=(state or {}).get("owner_ended"),
                blocked=blocked, stage=stage, retry_at=retry, start=data.get("start"),
                day=((state or {}).get("frontier") or {}).get("day"),
                unreviewed=unreviewed(state or {}),
                gaps=[{k: gap[k] for k in ("start", "through", "resumed")}
                      for gap in (state or {}).get("missed_observations", [])],
                holdings_current=_account_current(service, bot, options),
                can_read_positions=caps["portfolio_readonly"], can_use_web=caps["web_research"],
                notifications_enabled=config.notifications.enabled)


Factor = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]


class ComparisonRequest(Contract):
    expected_revision: int = Field(ge=1, strict=True)
    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    cost_bps: float | None = Field(None, ge=0, lt=10000, strict=True, allow_inf_nan=False)
    growth_range: tuple[Factor, Factor] | None = None
    criteria: Criteria | None = None

    @model_validator(mode="after")
    def explicit_assumptions(self):
        if self.growth_range and (self.cost_bps is None or self.growth_range[0] > self.growth_range[1]):
            raise ValueError("请明确换仓成本，再按从小到大填写两个正的增长因子比值。")
        return self


def local_comparisons(service, bot_id, request: ComparisonRequest):
    """Read-only desktop view. Never infer an account, switch cost or a positive result."""
    def authorized():
        with service.connect() as db:
            db.execute("BEGIN")
            bot, state = _load(service, db, bot_id)
            version, saved = _settings(db, bot_id)
            options = Options.model_validate(saved.get("options", {}))
            if (version != request.expected_revision or not options.enabled or not options.account_id
                    or not _account_current(service, bot, options)):
                raise BotError("account_changed", "持仓授权或账本已变化，请在设置中核对。", 403)
            if (not state or (state.get("frontier") or {}).get("day") != request.day
                    or not state.get("native_research") or worker.phase(state) != "stopped"):
                raise BotError("not_ready", "研究日期或进度已变化，请刷新核对。")
            return options.account_id

    account = authorized()
    try:
        local = worker.portfolio_history(service, bot_id, account, cost_bps=request.cost_bps,
                                         growth_range=request.growth_range, criteria=request.criteria)
    except PermissionError as exc:
        raise BotError("permission", "持仓比较权限已变更，请先核对。", 403) from exc
    except (KeyError, OSError, ValueError, TypeError, AttributeError, OverflowError) as exc:
        raise BotError("unavailable", "无法核对留存的行情、持仓或研究记录。") from exc
    if authorized() != account or local["day"] != request.day:
        raise BotError("scope_changed", "授权或研究已变化，请刷新核对。")
    return dict(**portfolio.coverage(local), scope=local["comparison_scope"],
                comparisons=[{k: pair[k] for k in ("benchmark", "candidate", "mechanism", "judgment", "invalidate",
                                                  "downside", "evidence_status", "peer_already_held", "research_stress",
                                                  "sensitivity", "independent", "unavailable")}
                             | {k: pair[k] for k in ("fiscal_parity", "fit", "relative_case", "relative_label") if k in pair}
                             for pair in local["native_comparisons"]])


def configure(service, config, bot_id, request: Change):
    payload = dict(action="discovery_settings", bot_id=bot_id, request=request.model_dump())
    options = request.options
    with service.connect(write=True) as db:
        bot = service._bot(db, bot_id)
        previous = service._command(db, request.request_id, payload)
        if previous is not None:
            return previous
        revision, data = _settings(db, bot_id)
        if revision != request.expected_revision or bot["revision"] != request.bot_revision:
            raise BotError("revision_conflict", "研究设置或权限已改变，请刷新后重试。")
        try:
            _, state = _load(service, db, bot_id)
            if state:
                worker.phase(state)
                if type(state.get("control_revision", 0)) is not int:
                    raise ValueError("invalid control revision")
        except (BotError, TypeError, AttributeError, ValueError, KeyError):
            # The owner can still cut off service access without rewriting damaged history.
            if options.enabled or not revision:
                raise BotError("book_unavailable", "研究记录暂不可读，请检查本地数据。") from None
            state = None
        if state and not revision:
            raise BotError("external", "这位 Bot 已绑定独立研究计划，请在原入口管理。")
        if options.enabled:
            if _reason(bot, config, options):
                raise BotError("permission", "请检查 Bot 状态、研究权限与 Codex 配置。", 403)
            if options.notify and not config.notifications.enabled:
                raise BotError("notifications_disabled", "请先开启工作台提醒。")
            if options.account_id:
                if not _account_current(service, bot, options):
                    raise BotError("account_changed", "持仓授权或账本已变化，请重新确认。")
                try:
                    portfolio.account_positions(service.data_dir, options.account_id,
                                                worker.datetime.now(worker.shadow.ZONE).date())
                except (ValueError, OSError, TypeError):
                    raise BotError("account_unavailable", "无法核对模拟持仓，请检查账户和成交记录。") from None
                if not _account_current(service, bot, options):
                    raise BotError("account_changed", "账本刚有变化，请重新选择。")
        elif not revision:
            raise BotError("not_enabled", "尚未启用日常研究。")
        if not revision:
            start = worker.datetime.now(worker.shadow.ZONE).date()
            if not worker.is_trading_day(start):
                start = worker.next_trading_day(start)
            data.update(start=str(start), period=str(discovery_statements.routine(start)))
        if revision:
            from trade_compass_agent.bots.discovery_delivery import retire_daily
            retire_daily(db, service, bot_id)
        data["options"] = options.model_dump()
        revision += 1
        db.execute("INSERT INTO bot_discovery_settings VALUES(?,?,?) ON CONFLICT(bot_id) "
                   "DO UPDATE SET revision=excluded.revision,data=excluded.data", (bot_id, revision, encode(data)))
        if state:
            # Invalidate prepared claims and queued deliveries, including after disable + re-enable.
            state.update(managed_enabled=options.enabled, control_revision=state.get("control_revision", 0) + 1)
            discovery_book.update(db, bot_id, state)
        result = dict(revision=revision, enabled=options.enabled)
        service._event(db, bot_id, "discovery_settings", request.request_id, result, state="consumed")
        return service._remember(db, request.request_id, payload, result)


def binding(service, config, bot_id, revision):
    with service.connect() as db:
        bot = service._bot(db, bot_id)
        current, data = _settings(db, bot_id)
    if current != revision:
        raise PermissionError("settings changed")
    options = Options.model_validate(data["options"])
    if not options.enabled or _reason(bot, config, options):
        raise PermissionError("research not authorized")
    start = date.fromisoformat(data["start"])
    account = options.account_id if _account_current(service, bot, options) else None
    with worker.calendar_root(service.data_dir):
        end = worker.next_trading_day(start)
    return SimpleNamespace(bot_id=bot_id, start=start, end=end,
                           period=date.fromisoformat(data["period"]), watch=True, continuous=True, as_of=None,
                           native_research=True, local_updates=options.local_updates, native_web=options.live_web,
                           notify=options.notify, brief_at=options.brief_at, independent_review=options.independent_review,
                           research_account=account, share_position_symbols=bool(account),
                           ledger=options.ledger if account else None, settings_revision=revision)


def observation_due(plan, index):
    if index == len(plan.sessions):
        return worker.next_trading_day(plan.sessions[-1])
    saved = plan.sessions[index]
    return saved if worker.is_trading_day(saved) else worker.next_trading_day(saved)


def schedule_today(lane, state, day):
    """Keep completed sessions immutable. A missed day is a gap, never a simulated observation."""
    plan, service = lane.plan, lane.service
    index = state["index"] + 1
    due = observation_due(plan, index)
    if due > day or not worker.is_trading_day(day):
        raise ScopeChanged("交易日历已更新。")
    if index < len(plan.sessions) and plan.sessions[index] == day:
        return
    last = plan.sessions[index-1] if index else None
    prior = plan.period
    if last:
        root = service.data_dir / "discovery" / lane.bot_id
        receipt = json.loads((root / f"{last}.json").read_text(encoding="utf8"))
        frozen = receipt["data"]
        if (frozen["day"] != str(last) or worker.shadow._hash(frozen) != receipt["digest"]
                or receipt["digest"] != state["receipts"][-1]):
            raise ValueError("上次观察的行情快照已变化。")
        prior = date.fromisoformat(frozen["period"])
    cache = {}
    period = worker._next_period(prior, day, statement_cache=cache)
    sessions = [*plan.sessions[:index], day]
    if not index:
        sessions.append(worker.next_trading_day(day))
    updated = plan.model_copy(update=dict(sessions=sessions, period=period))
    calendar = updated.model_dump(mode="json")
    with service.connect(write=True) as db:
        bot, current = _load(service, db, lane.bot_id)
        if current and current.get("followup_epoch", 0) != state.get("followup_epoch", 0):
            raise ScopeChanged("tracking changed during calendar update")
        if (not lane.settings_current(db) or not lane.authorized(bot) or lane.is_stopping()
                or current != state_without_counts(state) or worker.phase(current) not in {"waiting", "stopped"}):
            raise PermissionError("观察计划已改变。")
        if due < day:
            gaps = current.setdefault("missed_observations", [])
            if gaps and gaps[-1]["resumed"] == str(due) and "baseline" not in gaps[-1]:
                due = date.fromisoformat(gaps.pop()["start"])
            gaps.append(dict(start=str(due), through=str(worker.prev_trading_day(day)), resumed=str(day),
                             previous=receipt["digest"] if last else None))
        current.setdefault("window_history", []).append(
            dict(plan=current.get("active_window", current["plan"]), through=str(plan.sessions[-1])))
        current.update(resident_calendar=calendar, active_window=worker.shadow._hash(calendar))
        if last:
            current["frontier"]["through"] = str(sessions[-1])
            if period != prior and worker.prev_trading_day(day) == last:
                current.setdefault("period_changes", {})[str(day)] = dict(
                    before=str(last), digest=receipt["digest"], prior=str(prior), current=str(period))
        discovery_book.update(db, lane.bot_id, current)
    lane.plan = updated
    return cache


def state_without_counts(snapshot):
    return {k: v for k, v in snapshot.items() if k not in ("reserved", "free")}


class Recovery(Contract):
    request_id: str = Field(min_length=8, max_length=128)
    expected_revision: int = Field(ge=1, strict=True)
    observation: str = Field(pattern="^[0-9a-f]{64}$")
    action: str = Field(pattern="^(resume|end)$")


def _recovery(state, options, revision):
    if (not state or not revision or not options.enabled or not state.get("native_research")
            or worker.phase(state) != "incomplete"):
        return None
    failed = [(key, t["status"]) for key, t in state["topics"].items()
              if t["status"] not in {"open", "closed"}]
    if len(failed) != 1 or failed[0][1] not in ("uncertain", "execution_failed", "incomplete"):
        return None
    cp = state.get("native_checkpoint") or {}
    day = state["frontier"]["day"]
    identity = worker.shadow._hash([revision, day, failed, cp.get("run_id"), cp.get("digest"),
                                    state.get("control_revision"), len(state["events"])])
    matching = (cp.get("topic") == failed[0][0] and cp.get("run_id")
                and not state["topics"][failed[0][0]].get("taken_over"))
    actions = cp.get("actions")
    return dict(observation=identity, day=day, cause=failed[0][1], can_resume=bool(matching),
                saved=len(actions) if isinstance(actions, list) else 0)


def recover(service, config, bot_id, request: Recovery):
    """Acknowledging an interrupted attempt never converts it to a completed investigation."""
    from trade_compass_agent.evaluation.discovery_schedule import _done, _log

    payload = dict(action="discovery_recovery", bot_id=bot_id, request=request.model_dump())
    with service.connect() as db:
        service._bot(db, bot_id)
        if prior := service._command(db, request.request_id, payload):
            return prior
    if request.action == "resume":
        try:
            args = binding(service, config, bot_id, request.expected_revision)
            lane, _ = worker.bind(service, config, args)
        except (OSError, PermissionError, ValueError):
            raise BotError("stale_scope", "研究范围或权限已变化，暂不能继续。") from None
    with service.connect(write=True) as db:
        bot, state = _load(service, db, bot_id)
        if prior := service._command(db, request.request_id, payload):
            return prior
        revision, settings = _settings(db, bot_id)
        opts = Options.model_validate(settings.get("options", {}))
        current = _recovery(state, opts, revision)
        if (not current or current["observation"] != request.observation
                or revision != request.expected_revision or not worker.BotDiscovery.authorized(bot)):
            raise BotError("revision_conflict", "研究状态已变化，请刷新后核对。")
        if request.action == "resume":
            try:
                if lane.live_web:
                    from trade_compass_agent.evaluation.discovery_sources import latest_close
                    if current["day"] != str(latest_close()):
                        raise ValueError("live sources expired")
                lane.resume_saved(state, bot, current["day"])
            except ValueError:
                raise BotError("stale_scope", "没有匹配的进度，或原研究的权限、资料已变化，无法继续。") from None
        else:
            key, = [k for k, t in state["topics"].items() if t["status"] not in {"open", "closed"}]
            _log(state, key, "owner_ended", day=current["day"], cause=current["cause"],
                 checkpoint=state.pop("native_checkpoint", None))
            _done(state["topics"][key], "closed")
            state["frontier"].update(stopped=True, stop_reason="owner_ended")
            state["owner_ended"] = current["day"]
        discovery_book.update(db, bot_id, state)
        result = dict(day=current["day"], action=request.action)
        return service._remember(db, request.request_id, payload, result)
