"""Public-only discovery worker and owner-scoped, read-only research history."""
from collections import Counter
from datetime import date, datetime, timedelta
import json
import re
import time
from typing import Literal

import requests

from trade_compass_agent.bots import discovery_book, discovery_portfolio as portfolio_view
from trade_compass_agent.bots.runtime import BotExecutor
from trade_compass_agent.evaluation import discovery_online as online
from trade_compass_agent.evaluation import discovery_peers as peers
from trade_compass_agent.evaluation import discovery_shadow as shadow
from trade_compass_agent.evaluation.discovery_bot import BotDiscovery
from trade_compass_agent.evaluation.discovery_schedule import BalancedPlan, ExpectationPlan, PagedPlan, SurveyPlan
from trade_compass_agent.ops.trading_calendar import CalendarSync, calendar_root, is_trading_day, next_trading_day, prev_trading_day


class PublicPlan(BalancedPlan):
    """Legacy public books retain the exact protocol they started with."""
    period: date


class ResearchPlan(ExpectationPlan):
    period: date


class PublicSurveyPlan(SurveyPlan):
    period: date


class PublicPagedPlan(PagedPlan):
    period: date


class PublicOutlookPlan(PublicPagedPlan):
    """Only new public books collect the additional issuer guidance panel."""
    scan_guidance: Literal[True] = True


class PublicInquiryPlan(PublicOutlookPlan):
    link_research_questions: Literal[True] = True


class PublicEvidencePlan(PublicInquiryPlan):
    check_peer_returns: Literal[True] = True


class PublicQuarterPlan(PublicEvidencePlan):
    split_quarters: Literal[True] = True


class PublicRecurringPlan(PublicQuarterPlan):
    scan_recurring: Literal[True] = True


class PublicPressurePlan(PublicRecurringPlan):
    test_price_basis: Literal[True] = True


class PublicDistributionPlan(PublicPressurePlan):
    check_distributions: Literal[True] = True


class PublicComparisonPlan(PublicDistributionPlan):
    compare_sectors: Literal[True] = True


class PublicDriverPlan(PublicComparisonPlan):
    compare_drivers: Literal[True] = True


def window(start, end, period, *, continuing=False, managed=False):
    if (period >= (end if continuing else start) or (period.month, period.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}
            or start >= end or start.weekday() >= 5 or end.weekday() >= 5):
        raise ValueError("请选择起止交易日及开始前的财报季度末。")
    if managed:
        # The two saved dates identify the initial book. Eligibility is rechecked on every poll.
        sessions = [start, end]
    else:
        if not is_trading_day(start) or not is_trading_day(end):
            raise ValueError("请选择起止交易日及开始前的财报季度末。")
        days = (start + timedelta(days=i) for i in range((end-start).days+1))
        sessions = [d for d in days if is_trading_day(d)]
    return PublicDriverPlan(sessions=sessions, topics={}, period=period, batch_seconds=120)


def phase(s):
    if s["revoked"] or s["paused"] or s.get("sealed"):
        return "revoked" if s["revoked"] else "paused" if s["paused"] else "sealed"
    if s["lease"]:
        return "running"
    if s.get("public_request"):
        return "receipt_pending" if s["public_request"].get("started") else "fetch"
    if any(t["status"] not in {"open", "closed"} for t in s["topics"].values()):
        return "incomplete"
    if any(t["pending"] for t in s["topics"].values()):
        return "pending"
    if s["index"] < 0:
        return "waiting"
    return "stopped" if s.get("frontier", {}).get("stopped") else "incomplete"


def watch_state(book, watch):
    """Do not turn an outstanding condition into an implied extension of the observation window."""
    through = book.get("through")
    if through and book.get("day") == through:
        if watch["state"] == "waiting" or watch["state"] == "expired" and watch["until"] > through:
            return "window_ended"
    return watch["state"]


def history(service, bot_id):
    with service.connect() as db:
        from trade_compass_agent.bots.discovery_review import _load
        if not db.in_transaction:
            db.execute("BEGIN")
        bot, s = _load(service, db, bot_id)
        if not s:
            return dict(status="not_started")
        if s.get("native_research"):
            from trade_compass_agent.bots.discovery_review import _ratings, native_reviews
            from trade_compass_agent.bots.discovery_delivery import receipts
            from trade_compass_agent.bots.discovery_settings import review_scope
            reviews = native_reviews(bot_id, s, _ratings(db, bot_id), receipts(db, bot_id, service=service),
                                     scope=review_scope(service, db, bot))
        active = bool(s.get("managed_enabled", True) and BotDiscovery.authorized(bot) and not (s["revoked"] or s["paused"] or s.get("sealed")))
        waiting = service.discovery_wait(db, bot) if active and not s.get("native_research") and phase(s) == "pending" else None
    book = s.get("frontier", {})
    studies, choices, tools = [], [], Counter()
    for event in s["events"]:
        action, result = event["action"], event.get("result", {})
        if action == "fetched":
            tools[event["status"]] += 1
        if action == "sector_comparison":
            choices.append(dict(index=event["index"], stage=action, check=event["check"],
                                repeated=event["repeated"], question=result["compare"],
                                counts=event.get("counts")))
        if action in {"direction", "screened", "value_review", "bulletin_review", "inspected"}:
            choices.append(dict(index=event["index"], stage=action, reason=result.get("reason"),
                                target=(result.get("selection") or {}).get("subject") or result.get("subject"),
                                board=result.get("board"), decision=result.get("decision", result.get("preference")),
                                alternative=result.get("outside_board"), alternative_question=result.get("alternative_question"),
                                decision_test=result.get("decision_test")))
        if action != "reviewed" or not result.get("expectation"):
            continue
        topic = s["topics"][event["topic"]]
        evidence = []
        for key in result["evidence"]:
            doc = s["docs"][key]
            source = json.loads(doc["text"])
            evidence.append(dict(id=key, as_of=doc["available"], status=source.get("status", "snapshot"),
                                 source=source.get("source", source.get("来源")), digest=source.get("digest")))
        studies.append(dict(index=event["index"], subject=topic["subject"], board=topic["direction"]["board"],
                            reason=result["reason"], expectation=result["expectation"], action=result["action"],
                            assessment=result["assessment"], evidence=evidence, abstain=result.get("abstain")))
    extra = {}
    if s.get("native_research"):
        from trade_compass_agent.evaluation.discovery_followup import unreviewed
        extra["unreviewed"] = unreviewed(s)
        if cp := s.get("native_checkpoint"):
            extra["native_progress"] = dict(day=cp["day"], actions=len(cp["actions"]), digest=cp["digest"],
                                            interrupted=phase(s) == "incomplete")
        extra["native_reviews"] = reviews
        extra["native_reports"] = [e["result"] for e in s["events"] if e["action"] == "native_report"]
    return dict(**extra, status=phase(s), active=active, waiting=waiting, day=book.get("day"), index=s["index"],
                observation_through=book.get("through"),
                release_survey=book.get("survey"), price_coverage=book.get("movement"),
                calls=s["used"], tools=dict(tools), choices=choices, studies=studies,
                pending={k: t["pending"] for k, t in s["topics"].items() if t["pending"]},
                failures={k: t["status"] for k, t in s["topics"].items() if t["status"] not in {"open", "closed"}},
                watches=[dict(subject=t["subject"], kind=w["kind"], state=watch_state(book, w), until=w["until"],
                              covered_until=min(w["until"], book.get("through") or w["until"]))
                         for t in s["topics"].values() if (w := t.get("watch"))],
                comparisons=peers.feedback(book) if "comparisons" in book else [])


def cycle(lane, config, day, *, watch=False):
    """Claim only this Bot's discovery work. Never drain the ordinary Bot inbox or outbox."""
    service = lane.service
    original = lane.snapshot()
    if phase(original) not in {"waiting", "stopped", "fetch", "pending"}:
        return history(service, lane.bot_id)
    try:
        shadow.advance_shadow(lane, prev_trading_day(lane.plan.sessions[0]), lane.plan.period, day,
                              online=True, adaptive=True)
    except (requests.RequestException, TimeoutError) as exc:
        raise ValueError(f"市场数据采集未完成，未推进观察日。{type(exc).__name__}") from None
    executor = BotExecutor(config, service)
    while True:
        state = lane.snapshot()
        stage = phase(state)
        if stage == "fetch":
            online.fulfill(lane)
            continue
        if stage != "pending":
            break
        claim = service.claim("work", config=config.for_bot(), discovery=lane)
        if not claim:
            # No lease, so no request to replay. The service owns admission and cooldown.
            if not watch:
                break
            with service.connect() as db:
                if not lane.authorized(service._bot(db, lane.bot_id)):
                    break
            time.sleep(30)
            if lane.local_updates:
                from trade_compass_agent.bots.discovery_delivery import drain
                drain(service, lane.bot_id, notify=config.notifications.enabled,
                      max_records=config.notifications.max_records)
            continue
        try:
            executor.execute(claim)
        except KeyboardInterrupt:
            service.interrupt_for_shutdown(claim)
            raise
        except Exception as exc:
            service.fail(claim, "研究未完成，已保留现场。", cause=type(exc).__name__)
            break
        with service.connect() as db:
            job = db.execute("SELECT status FROM job_runs WHERE id=?", (claim["run_id"],)).fetchone()
        if not job or job["status"] != "completed":
            if job and job["status"] == "failed":
                state = lane.snapshot()
                if any(t.get("driver_correction", {}).get("run_id") == claim["run_id"] and t["pending"]
                       for t in state["topics"].values()):
                    continue
            break
        if lane.local_updates:
            from trade_compass_agent.bots.discovery_delivery import drain
            drain(service, lane.bot_id, notify=config.notifications.enabled,
                  max_records=config.notifications.max_records)
    report = history(service, lane.bot_id)
    if getattr(lane, "research_account", None) is not None and report["status"] == "stopped":
        local = portfolio_history(service, lane.bot_id, lane.research_account)
        report["account_review"] = portfolio_view.coverage(local)
    return report


def _next_period(period, day, *, statement_cache=None):
    # Only switch when the provider has a visible filing, never on calendar change alone.
    from trade_compass_agent.evaluation import discovery_statements as statements
    quarter = statements.previous_end(day)
    while quarter > period:
        if statement_cache is not None:
            if statements.available(quarter, day, datetime.now(shadow.ZONE), statement_cache):
                return quarter
        else:
            try:
                rows = shadow._report(shadow.FINANCE, quarter)
            except shadow.EmptyReport:
                rows = {}
            if any(all(r.get(k) and r[k][:10] <= str(day) for k in ("NOTICE_DATE", "UPDATE_DATE"))
                   for r in rows.values()):
                return quarter
        quarter = statements.previous_end(quarter)
    return period


def _extend_window(service, bot_id, plan, as_of, *, anchor=None, native=False):
    """Grow the existing calendar without rewriting the identity of any prior study."""
    with service.connect(write=True) as db:
        from trade_compass_agent.bots.discovery_settings import matches
        bot = service._bot(db, bot_id)
        if not matches(db, bot_id, None):
            raise PermissionError("日常研究的观察窗口由 Bot 自动延续。")
        if not BotDiscovery.authorized(bot):
            raise PermissionError("当前 Bot 未授权自主研究。")
        state = discovery_book.load(db, bot_id)
        if not state:
            raise ValueError("没有可延续的研究计划。")
        if bool(state.get("native_research")) != native:
            raise ValueError("不能切换已有研究账本的执行方式。")
        identity = shadow._hash(plan.model_dump(mode="json"))
        previous = state.get("active_window", state["plan"])
        if identity == previous:
            return
        frontier = state.get("frontier", {})
        size = state["index"] + 1
        if (phase(state) != "stopped" or not 2 <= size < len(plan.sessions)
                or frontier.get("through") != str(plan.sessions[size-1])
                or frontier.get("day") != frontier["through"]
                or state.get("foreground") or len(state["frames"]) != size):
            raise ValueError("须先完成原窗口的全部观察，且结束日只能向后延长。")
        last = frontier["through"]
        root = service.data_dir / "discovery" / bot_id
        receipt = json.loads((root / f"{last}.json").read_text(encoding="utf8"))
        frozen = receipt["data"]
        if (frozen["day"] != last or shadow._hash(frozen) != receipt["digest"]
                or receipt["digest"] != state["receipts"][-1]):
            raise ValueError("原窗口末日快照已改变。")
        prior = date.fromisoformat(frozen["period"])
        origin = plan.model_copy(update={"sessions": plan.sessions[:size], "period": prior})
        if shadow._hash(origin.model_dump(mode="json")) != previous:
            raise ValueError("起始日和研究配置必须与原计划一致。")
        first = plan.sessions[size]
        if not prior <= plan.period < first:
            raise ValueError("财报期不能倒退或晚于新增观察日前一天。")
        if prior != plan.period:
            state.setdefault("period_changes", {})[str(first)] = dict(
                before=last, digest=receipt["digest"], prior=str(prior), current=str(plan.period))
        today = datetime.now(shadow.ZONE).date()
        if (as_of and as_of != first) or (not as_of and first < today):
            raise ValueError(f"延续研究必须从 {first} 顺序推进，历史观察请使用 --as-of。")
        state.setdefault("window_history", []).append(dict(plan=previous, through=frontier["through"]))
        if anchor:
            state["continuous"] = dict(anchor=anchor, through=str(plan.sessions[-1]), period=str(plan.period))
        else:
            state.pop("continuous", None)
        state["active_window"] = identity
        frontier["through"] = str(plan.sessions[-1])
        discovery_book.update(db, bot_id, state)


def bind(service, config, args):
    benchmarks = tuple(dict.fromkeys(getattr(args, "comparison_symbol", None) or ()))
    if any(not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", value) for value in benchmarks):
        raise ValueError("公开比较基准须使用六位证券代码和交易所后缀。")
    share = getattr(args, "share_position_symbols", False)
    account = getattr(args, "research_account", None)
    if share and not account:
        raise ValueError("共享持仓代码需明确指定研究账户。")
    grant = (account, portfolio_view.account_version(service.data_dir)) if share else None
    revision = getattr(args, "settings_revision", None)
    if revision is not None and grant and shadow._hash([part.hex() for part in grant[1]]) != args.ledger:
        raise PermissionError("账户记录已改变，请重新授权。")
    local_updates = getattr(args, "local_updates", False)
    briefing = getattr(args, "brief_at", None)
    if briefing is not None and (not args.watch or not local_updates or not re.fullmatch(r"(?:19|2[0-3]):[0-5][0-9]", briefing)):
        raise ValueError("本机简报需同时开启 --watch 和 --local-updates，时间为北京时间 19:00 至 23:59。")
    if local_updates and args.as_of:
        raise ValueError("历史回放不能发布研究消息。")
    native = getattr(args, "native_research", False)
    live_web = getattr(args, "native_web", False)
    resume = getattr(args, "resume_native", False)
    if (live_web or resume or getattr(args, "independent_review", False)) and not native:
        raise ValueError("需同时指定 --native-research。")
    if live_web and args.as_of:
        raise ValueError("历史回放不能使用实时网页。")
    if native and ((account and not share) or getattr(args, "method_memory", None)
                   or getattr(args, "review_lessons", False)):
        raise ValueError("原生研究使用账户需明确授权共享匹配代码，不支持私有记忆。")
    llm = config.for_bot().llm
    if llm.provider != "codex" or not llm.model:
        raise ValueError("主动研究仅支持已配置的 Codex。")
    plan = window(args.start, args.end, args.period, continuing=True, managed=bool(revision))
    continuous = getattr(args, "continuous", False)
    if continuous and (not args.watch or args.as_of or getattr(args, "extend_window", False)):
        raise ValueError("持续观察需使用 --watch，不能与回放或手动续窗同时使用。")
    anchor = shadow._hash(plan.model_dump(mode="json"))
    resumed = False
    if args.as_of and args.as_of not in plan.sessions:
        raise ValueError("观察日不在研究窗口。")
    if getattr(args, "extend_window", False):
        _extend_window(service, args.bot_id, plan, args.as_of, native=native)
    with service.connect() as db:
        if not BotDiscovery.authorized(service._bot(db, args.bot_id)):
            raise PermissionError("当前 Bot 未授权自主研究。")
        if state := discovery_book.load(db, args.bot_id):
            if state.get("native_research", False) != native and state["index"] >= 0:
                raise ValueError("不能切换已有研究账本的执行方式。")
            identity = state.get("active_window", state["plan"])
            if revision and (calendar := state.get("resident_calendar")):
                plan = PublicDriverPlan.model_validate(calendar)
                if shadow._hash(plan.model_dump(mode="json")) != identity:
                    raise ValueError("已保存的研究日历与观察记录不匹配。")
            elif revision and "active_window" not in state and identity != anchor:
                # Older managed settings saved only the start. Accept a pre-notice
                # weekday estimate solely if the original book identity matches.
                end = args.start + timedelta(days=1)
                while end.weekday() >= 5:
                    end += timedelta(days=1)
                prior = plan.model_copy(update=dict(sessions=[args.start, end]))
                if shadow._hash(prior.model_dump(mode="json")) == identity:
                    plan, anchor = prior, identity
            elif continuous and (saved := state.get("continuous")):
                if saved["anchor"] != anchor:
                    raise ValueError("持续观察启动配置已改变。")
                plan = window(args.start, date.fromisoformat(saved["through"]),
                              date.fromisoformat(saved["period"]), continuing=True)
                if shadow._hash(plan.model_dump(mode="json")) != identity:
                    raise ValueError("持续观察日历已改变。")
            resumed = bool(state.get("period_changes")) and identity == shadow._hash(plan.model_dump(mode="json"))
            for model in (PublicComparisonPlan, PublicDistributionPlan, PublicPressurePlan,
                          PublicRecurringPlan, PublicQuarterPlan,
                          PublicEvidencePlan, PublicInquiryPlan,
                          PublicOutlookPlan, PublicPagedPlan, PublicSurveyPlan, ResearchPlan, PublicPlan):
                legacy = model(**plan.model_dump(include=set(model.model_fields)))
                if identity == shadow._hash(legacy.model_dump(mode="json")):
                    plan = legacy
                    break
    if args.period >= args.start and not resumed:
        raise ValueError("首次观察的财报期必须早于开始日。")
    lane = BotDiscovery(service, args.bot_id, plan, **({"settings_revision": revision} if revision else {}))
    lane.notify = getattr(args, "notify", True)
    lane.independent_review = getattr(args, "independent_review", False)
    lane.native_research = native
    lane.live_web = live_web
    lane.research_account = account
    lane.position_grant = grant
    lane.comparison_symbols = benchmarks
    if resume:
        current = lane.snapshot().get("frontier", {}).get("day")
        lane.resume_native(str(args.as_of) if args.as_of else current)
    lane.continuous = continuous
    lane.local_updates = local_updates
    lane.brief_at = briefing
    lane.method_memory = getattr(args, "method_memory", None)
    lane.review_lessons = bool(lane.method_memory or getattr(args, "review_lessons", False))
    return lane, anchor


def extend(lane, day, anchor):
    plan = lane.plan
    period = _next_period(plan.period, day)
    if lane.is_stopping and lane.is_stopping():
        raise PermissionError("supervisor stopped")
    plan = plan.model_copy(update={"sessions": [*plan.sessions, day], "period": period})
    _extend_window(lane.service, lane.bot_id, plan, None, anchor=anchor, native=lane.native_research)
    lane.plan = plan


def run(service, config, args):
    with calendar_root(service.data_dir):
        calendar = CalendarSync(service.data_dir, lambda: False) if args.watch and not args.as_of else None
        if calendar:
            calendar.poll()
        return _run(service, config, args, calendar)


def _run(service, config, args, calendar):
    lane, anchor = bind(service, config, args)
    local_updates, continuous, live_web = lane.local_updates, lane.continuous, lane.live_web
    plan = lane.plan
    while True:
        if calendar:
            calendar.poll()
        waiting_for_brief = False
        if local_updates:
            from trade_compass_agent.bots.discovery_delivery import drain
            waiting_for_brief = drain(service, args.bot_id, notify=config.notifications.enabled,
                                      max_records=config.notifications.max_records)
        now = datetime.now(shadow.ZONE)
        state = lane.snapshot()
        stage = phase(state)
        if args.watch and stage == "paused" and state.get("owner_paused"):
            with service.connect() as db:
                if not lane.authorized(service._bot(db, lane.bot_id)):
                    return history(service, lane.bot_id)
            time.sleep(30)
            continue
        if stage not in {"waiting", "pending", "fetch", "stopped"}:
            return history(service, lane.bot_id)
        index = state["index"] + int(stage in {"waiting", "stopped"})
        if index == len(plan.sessions):
            if continuous:
                day = next_trading_day(plan.sessions[-1])
                if day > now.date() or (day == now.date() and now.hour < 19):
                    time.sleep(30)
                    continue
                if day < now.date():
                    raise ValueError(f"错过 {day} 的观察窗口。请明确回放，不能跳日。")
                extend(lane, day, anchor)
                plan = lane.plan
                continue
            if args.watch and waiting_for_brief:
                time.sleep(30)
                continue
            return history(service, lane.bot_id)
        day = args.as_of or plan.sessions[index]
        if calendar and stage in {"waiting", "stopped"} and not is_trading_day(day):
            raise ValueError("观察窗口包含新公布的休市日，请核对原计划。")
        if day > now.date() or (day == now.date() and now.hour < 19):
            if not args.watch:
                raise ValueError("尚未到观察日上海时间 19 时。")
            time.sleep(30)
            continue
        if live_web:
            from trade_compass_agent.evaluation.discovery_sources import latest_close
            if day != latest_close():
                raise ValueError("实时网页只用于最近已收盘交易日。")
        if not live_web and not args.as_of and day < now.date() and stage not in {"pending", "fetch"}:
            raise ValueError(f"错过 {day} 的观察窗口。可用 --as-of 明确回放该日。")
        result = cycle(lane, config, day, watch=args.watch)
        if not args.watch or result["status"] not in {"stopped", "paused"}:
            return result


def _local_comparison(pool, held, movement):
    """Descriptive differences only. The account and its symbols never enter public prompts."""
    reference = pool[held]
    rows = {}
    def delta(own, other):
        if shadow._numeric(own) and shadow._numeric(other):
            return round(other-own, 4)
        return None

    for peer, values in pool.items():
        if peer == held:
            continue
        pe = None
        if all(shadow._numeric(v) and v > 0 for v in (values[2], reference[2])):
            pe = round(100*(values[2]/reference[2]-1), 4)
        pair = [movement.get(k) for k in (held, peer)]
        moves = ([delta(a, b) for a, b in zip(pair[0].values(), pair[1].values(), strict=True)]
                 if all(pair) else None)
        rows[peer] = dict(relative_pe_pct=pe, revenue_growth_diff_pp=delta(reference[4], values[4]),
                          profit_growth_diff_pp=delta(reference[5], values[5]), movement_diff_pp=moves)
    return rows


def portfolio_context(data_dir, account_id, before, current, state=None):
    """Local comparison pool only. Never use a later ledger as an earlier holding."""
    from trade_compass_agent.evaluation.discovery_market import groups

    day = date.fromisoformat(current["day"])
    if (before["day"] != str(prev_trading_day(day)) or not shadow.compatible_periods(before, current, state or {})
            or date.fromisoformat(current["period"]) >= day):
        raise ValueError("持仓比较需要财务期可核验的相邻交易日。")
    files = [data_dir/"accounts.json", data_dir/"paper_trades.jsonl"]
    if not all(f.is_file() for f in files):
        raise ValueError("缺少账户或模拟成交账本。")
    versions = portfolio_view.account_version(data_dir)
    positions = portfolio_view.account_positions(data_dir, account_id, day)
    universe = groups(before, current)
    window = None
    if "repricing" in current:
        from trade_compass_agent.evaluation.discovery_repricing import Window
        window = Window.model_validate(current["repricing"])
        if window.day != day or any(current["market"].get(k, {}).get("BOARD_NAME") != r.board
                                    for k, r in window.rows.items()):
            raise ValueError("持仓比较的估值窗口与行情不符。")
    rows, missing = {}, []
    for position in positions:
        hits = [(b, k) for b, pool in universe.items() for k in pool if k.split(".")[0] == position.symbol]
        if len(hits) != 1:
            missing.append(position.symbol)
            continue
        board, code = hits[0]
        pool = universe[board]
        rows[code] = dict(board=board, reference=pool[code], peers={k: v for k, v in pool.items() if k != code},
                          differences=_local_comparison(pool, code, window.rows if window else {}),
                          driver="unverified", advantage="unverified")
    details = portfolio_view.project(before, current, rows, universe)
    if versions != portfolio_view.account_version(data_dir):
        raise ValueError("读取期间账户发生变化。")
    return dict(day=current["day"], source="paper_trades", period=current["period"], positions=rows, **details,
                comparison_basis="same_industry", unmatched=missing,
                movement_status=window.status if window else "not_captured",
                movement_start=str(window.first) if window else None)


def portfolio_history(service, bot_id, account_id, *, cost_bps=None, growth_range=None, criteria=None):
    """Bind an explicit local account to the Bot's most recent frozen pair."""
    from trade_compass_agent.bots.discovery_review import _active, _load

    if cost_bps is not None and (type(cost_bps) not in (int, float) or not 0 <= cost_bps < 10000):
        raise ValueError("一次性换仓成本须为 0 至不足 10000 个基点。")

    if growth_range is not None and (
            not isinstance(growth_range, (tuple, list)) or len(growth_range) != 2 or cost_bps is None
            or not all(shadow._numeric(v) and v > 0 for v in growth_range) or growth_range[0] > growth_range[1]):
        raise ValueError("请明确换仓成本，并按从小到大指定两个正数作为同期限候选与持仓盈利增长因子之比。")

    def authorized_pair():
        with service.connect() as db:
            if not db.in_transaction:
                db.execute("BEGIN")
            bot, s = _load(service, db, bot_id)
            if (not BotDiscovery.authorized(bot) or not bot["spec"]["capabilities"]["portfolio_readonly"]
                    or s and not _active(bot, s)):
                raise PermissionError("当前未授权读取持仓做研究比较。")
            if not s or not s.get("scan") or not (s.get("native_research") or s.get("gap_mode")):
                raise ValueError("尚无可比较的行情快照。")
            if s.get("native_research") and (s["scan"]["day"] != s["frontier"]["day"]
                    or s["scan"]["market"]["receipts"] != s["receipts"]):
                raise ValueError("持仓比较与当前观察不匹配。")
            from trade_compass_agent.bots.discovery_delivery import receipts

            return bot, s, receipts(db, bot_id)

    original, state, _ = authorized_pair()
    snapshots = []
    day = state["frontier"]["day"]
    for expected in (state["scan"]["market"]["before"], day):
        path = service.data_dir/"discovery"/bot_id/(date.fromisoformat(expected).isoformat()+".json")
        receipt = json.loads(path.read_text(encoding="utf-8"))
        data = receipt["data"]
        if data["day"] != expected or shadow._hash(data) != receipt["digest"]:
            raise ValueError("行情日期或内容已改变。")
        snapshots.append(data)
    if [shadow._hash(d) for d in snapshots] != state["receipts"]:
        raise ValueError("行情快照已改变。")
    ledger = portfolio_view.account_version(service.data_dir)
    context = portfolio_context(service.data_dir, account_id, *snapshots, state)

    def verify_current():
        latest, again, deliveries = authorized_pair()
        if (latest["revision"] != original["revision"] or again["receipts"] != state["receipts"] or again["events"] != state["events"]
                or ledger != portfolio_view.account_version(service.data_dir)):
            raise ValueError("读取期间授权、账户、行情或研究发生变化，请重新核对。")
        return latest, again, deliveries

    if state.get("native_research"):
        from trade_compass_agent.evaluation.discovery_market import groups

        # Native books never emitted legacy driver studies. Keep the public
        # response field for older CLI clients without reconstructing that plan.
        if state.get("compare_drivers") or not state.get("gap_mode"):
            context["operating_comparison"] = portfolio_view.compare_drivers(context, {}, {}, {})
        result = portfolio_view.native_projection(context, state, snapshots[1], bot_id, (account_id, ledger),
                                                 cost_bps, growth_range, groups(*snapshots), criteria=criteria)
        verify_current()
        return result

    from trade_compass_agent.bots.discovery_review import _studies
    from trade_compass_agent.evaluation import discovery_drivers

    covered = {k: row["board"] for held, row in context["positions"].items()
               for k in (held, *row["peers"])}
    # Join public research to the account locally after decisions. No future or stale substitution.
    notes = discovery_drivers.checked(state, state["index"], day) if state.get("compare_drivers") else None
    for note in (notes or {}).values():
        for link in note["links"]:
            other = notes[link["ref"]]
            if note["subject"] in context["positions"] or other["subject"] in context["positions"]:
                for end in (note, other):
                    covered.setdefault(end["subject"], end["board"])
    matches = {}
    maintenance = {}
    visible = shadow._visible(snapshots[1])
    for identity, observed, topic, result, source, *_ in _studies(bot_id, state):
        key = topic["subject"]
        if key in context["positions"] and observed <= day and key not in maintenance:
            changes = portfolio_view.changes_since(key, observed, day, source, visible) if observed < day else {}
            status = "review_due" if changes else "historical"
            if observed == day:
                status = "observed"
            if topic.get("taken_over"):
                status = "taken_over"
            maintenance[key] = dict(study_id=identity, observed=observed, status=status, changes=changes,
                                    invalidate=result["expectation"]["invalidate"])
        if observed == day and key in covered and key not in matches:
            matches[key] = portfolio_view.study_match(identity, result, source, snapshots[1], covered[key], key)
    if state.get("compare_drivers"):
        from trade_compass_agent.evaluation.discovery_market import groups

        context["operating_comparison"] = portfolio_view.compare_drivers(
            context, matches, notes, groups(*snapshots) if notes else {}, cost_bps=cost_bps,
            growth_range=growth_range)
    latest, again, deliveries = verify_current()
    if criteria is not None:
        raise ValueError("本机比较条件仅适用于日常自主研究。")
    from trade_compass_agent.bots.discovery_review import project

    items = project(bot_id, latest, again, deliveries, {})["items"]
    by_id = {item["id"]: item for item in items}
    for row in [*maintenance.values(), *matches.values()]:
        item = by_id[row["study_id"]]
        row["tracking"] = {k: item.get(k) for k in ("condition", "until", "follow_up", "previous", "delivery")}
    for key in context["positions"]:
        maintenance.setdefault(key, dict(status="not_studied"))
    return dict(context, public_studies=matches, judgment_history=maintenance)
