"""Read-only minute observations owned by a Bot conversation work item."""

from __future__ import annotations

import json
import math
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from itertools import groupby
from statistics import mean

from trade_compass_agent.bots.models import IntradayWatch, PullbackWatch
from trade_compass_agent.bots.observations import SHANGHAI, trading_windows
from trade_compass_agent.bots.store import BotError, encode, now
from trade_compass_agent.ops.trading_calendar import next_trading_day, prev_trading_day

MINUTE = timedelta(minutes=1)
FRESHNESS = 3 * MINUTE
BAR_SETTLE = timedelta(seconds=5)
BASELINE_SESSIONS = 3
WATCH_EVENT = "intraday_watch_observation"

_ACTIVE = """
    SELECT o.* FROM bot_intraday_watches o
    JOIN bot_work_items w ON w.id=o.work_id AND w.revision=o.work_revision AND w.bot_id=o.bot_id
    JOIN bots b ON b.id=o.bot_id
    WHERE w.state='waiting_source' AND b.lifecycle='active' AND b.owner_id=?
      AND json_extract(b.spec,'$.autonomy_enabled')=1
      AND json_extract(b.spec,'$.capabilities.market_data')=1
"""


def _polling(local):
    windows = trading_windows(local.date())
    active = any(start + MINUTE + BAR_SETTLE <= local <= end + FRESHNESS for start, end in windows)
    rounded = (local - BAR_SETTLE).replace(second=0, microsecond=0) + MINUTE + BAR_SETTLE
    for start, end in windows:
        candidate = max(rounded, start + MINUTE + BAR_SETTLE)
        if candidate <= end + BAR_SETTLE:
            return active, candidate.astimezone(timezone.utc).isoformat()
    day = next_trading_day(local.date())
    first, _ = trading_windows(day)[0]
    return active, (first + MINUTE + BAR_SETTLE).astimezone(timezone.utc).isoformat()


def direct_instruction(db, claim):
    """Return direct, persisted user input rather than an assistant proposal or an attachment."""
    event = claim.get("event")
    if event and event["kind"] == "user_message":
        row = db.execute(
            "SELECT id,payload FROM bot_events WHERE id=? AND bot_id=? AND kind='user_message'",
            (event["id"], claim["bot"]["id"]),
        ).fetchone()
    elif work := claim.get("work"):
        row = db.execute(
            "SELECT id,payload FROM bot_events WHERE bot_id=? AND kind='user_message' "
            "AND json_extract(payload,'$.work_id')=? AND json_extract(payload,'$.work_revision')=? "
            "ORDER BY seq DESC LIMIT 1",
            (claim["bot"]["id"], work["id"], work["revision"]),
        ).fetchone()
    else:
        row = None
    if row:
        payload = json.loads(row["payload"])
        if payload.get("taint") != "external":
            return row["id"], payload


def mentioned_numbers(text):
    return re.findall(r"(?<![0-9.])[0-9]+(?:\.[0-9]+)?(?![0-9.])", text)


def _price(value: float) -> str:
    return format(Decimal(str(value)).normalize(), "f")


def _description(plan):
    conditions = []
    for rule in plan.rules:
        if isinstance(rule, PullbackWatch):
            basis = "最低价" if rule.floor_basis == "low" else "分钟收盘价"
            conditions.append(
                f"回踩 {_price(rule.floor)}–{_price(rule.ceiling)}，以{basis}核对下沿，"
                f"随后连续 {rule.confirmation_bars} 个完整分钟收在区间上方"
            )
        else:
            condition = f"连续 {rule.confirmation_bars} 个完整分钟收在 {_price(rule.threshold)} 上方"
            if rule.min_volume_ratio is not None:
                condition += f"，确认分钟成交量达到前 {BASELINE_SESSIONS} 个交易日同时段均量的 {_price(rule.min_volume_ratio)} 倍"
            conditions.append(condition)
    expiry = f"观察截止 {plan.expires_at.astimezone(SHANGHAI):%Y-%m-%d %H:%M}（上海时间）。" if plan.expires_at else ""
    return f"{plan.symbol} 盘中盯盘。{'；或'.join(conditions)}时提醒。{expiry}只提醒。"


def validate_registration(service, db, claim, plan):
    bot = service._bot(db, claim["bot"]["id"])
    direct = direct_instruction(db, claim)
    if not direct:
        raise BotError("watch_scope", "当前运行没有关联的用户交办记录。", 403)
    event_id, payload = direct
    if not plan.user_quote or plan.user_quote not in payload["content"]:
        raise BotError("watch_scope", "盘中提醒需要本轮用户直接交办。", 403)
    numbers = mentioned_numbers(plan.user_quote)
    quoted = {Decimal(value) for value in numbers}
    prices = {Decimal(str(value)) for rule in plan.rules
              for value in ((rule.floor, rule.ceiling) if isinstance(rule, PullbackWatch) else (rule.threshold,))}
    if plan.symbol not in numbers or not prices <= quoted:
        raise BotError("watch_scope", "标的和价位须对应本轮交办的原话。", 403)
    if not bot["spec"]["capabilities"]["market_data"] or not bot["spec"]["autonomy_enabled"] or bot["lifecycle"] != "active":
        raise BotError("watch_unavailable", "盘中盯盘需要 Bot 处于运行状态，并已启用行情和主动跟进。", 409)
    local = datetime.fromisoformat(now()).astimezone(SHANGHAI)
    if plan.expires_at is not None and plan.expires_at <= local:
        raise BotError("watch_expired", "指定的观察时间已经结束。", 409)
    work_id = payload.get("work_id")
    if work_id:
        work = service._owned(db, "bot_work_items", bot["id"], work_id)
        if work["revision"] != payload.get("work_revision") or work["state"] in {"completed", "cancelled", "paused"}:
            raise BotError("stale_run", "原工作已变化，旧观察未启用。", 409)
        if claim.get("work") and work_id != claim["work"]["id"]:
            raise BotError("watch_scope", "只能在本轮所属工作中启用盯盘。", 403)
    return bot, event_id, payload, local


def registration_receipts(db, bot_id, event_id):
    return [json.loads(row["payload"]) for row in db.execute(
        "SELECT payload FROM bot_events WHERE bot_id=? AND kind='intraday_watch_registered' "
        "AND json_extract(payload,'$.request_event_id')=? ORDER BY seq",
        (bot_id, event_id),
    )]


def register(service, db, claim, plan):
    bot, event_id, payload, local = validate_registration(service, db, claim, plan)
    work_id = payload.get("work_id")
    # The persisted user event is the provenance. An Agent-supplied excerpt
    # cannot change the origin or grant additional authority.
    quote = payload["content"][:4000]
    # Older readers require at least three characters in this storage field.
    plan = plan.model_copy(update={"user_quote": quote if len(quote) >= 3 else f"用户回复：{quote}"})
    identity = plan.registration_identity()
    for receipt in registration_receipts(db, bot["id"], event_id):
        if IntradayWatch.model_validate(receipt["plan"]).registration_identity() == identity:
            return receipt["work_id"], receipt["title"]
    if work_id:
        work = service._owned(db, "bot_work_items", bot["id"], work_id)
    else:
        work_id = service._new_work(db, bot["id"], f"{plan.symbol} 盘中盯盘", payload["content"], event_id=event_id)
        work = service._owned(db, "bot_work_items", bot["id"], work_id)

    from trade_compass_agent.bots.cascades import withdraw_timers

    withdraw_timers(db, work_id, keep_recurring=True)
    stamp = local.astimezone(timezone.utc).isoformat()
    _, due = _polling(local)
    if plan.expires_at:
        due = min(due, plan.expires_at.astimezone(timezone.utc).isoformat())
    db.execute(
        "INSERT INTO bot_intraday_watches(work_id,work_revision,bot_id,event_id,spec,next_due_at,started_at) VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(work_id) DO UPDATE SET work_revision=excluded.work_revision, event_id=excluded.event_id, "
        "spec=excluded.spec,next_due_at=excluded.next_due_at,started_at=excluded.started_at,cursor=NULL, progress='{}',status='awaiting_data'",
        (work_id, work["revision"], bot["id"], event_id, plan.model_dump_json(), due, stamp),
    )
    text = f"已登记{_description(plan)}"
    db.execute("UPDATE bot_work_items SET state='waiting_source',outcome=?,updated_at=? WHERE id=?", (text, stamp, work_id))
    service._event(db, bot["id"], "intraday_watch_registered", f"intraday-watch:{work_id}:{work['revision']}",
                   {"work_id": work_id, "request_event_id": event_id, "plan": plan.model_dump(mode="json"), "title": text}, state="consumed")
    return work_id, text


def current_watch(db, work):
    return db.execute(
        "SELECT * FROM bot_intraday_watches WHERE work_id=? AND work_revision=?", (work["id"], work["revision"]),
    ).fetchone()


def resume(db, work, stamp):
    watch = current_watch(db, work)
    if not watch:
        return False
    plan = IntradayWatch.model_validate_json(watch["spec"])
    at = datetime.fromisoformat(stamp)
    if plan.expires_at and plan.expires_at <= at:
        raise BotError("watch_expired", "这项观察已到期，请在对话里指定新的观察时间。", 409)
    db.execute("UPDATE bot_intraday_watches SET started_at=?,next_due_at=?,cursor=NULL,progress='{}',status='awaiting_data' WHERE work_id=?",
               (stamp, stamp, work["id"]))
    db.execute("UPDATE bot_work_items SET outcome=? WHERE id=?", (f"已恢复{_description(plan)}", work["id"]))
    return True


def resume_observation(db, bot):
    def enabled(lifecycle, spec):
        return (lifecycle == "active" and spec.get("autonomy_enabled", True)
                and spec.get("capabilities", {}).get("market_data", True))

    if not enabled(bot["lifecycle"], bot["spec"]):
        return
    # Schema migrations also save records owned by other accounts. Compare
    # against the same persisted owner, independent of the initiating session.
    previous = db.execute("SELECT lifecycle,spec FROM bots WHERE id=? AND owner_id=?",
                          (bot["id"], bot["owner_id"])).fetchone()
    if enabled(previous["lifecycle"], json.loads(previous["spec"])):
        return
    # Do not backfill signals from before the current authorization window.
    db.execute(
        "UPDATE bot_intraday_watches SET started_at=?,next_due_at=?,cursor=NULL,progress='{}',status='awaiting_data' "
        "WHERE bot_id=? AND EXISTS(SELECT 1 FROM bot_work_items w WHERE w.id=bot_intraday_watches.work_id "
        "AND w.revision=bot_intraday_watches.work_revision AND w.state='waiting_source')",
        (bot["updated_at"], bot["updated_at"], bot["id"]),
    )


def resume_for_bot(db, bot_id, stamp):
    rows = db.execute(
        "SELECT w.* FROM bot_work_items w JOIN bot_intraday_watches o "
        "ON o.work_id=w.id AND o.work_revision=w.revision WHERE w.bot_id=? AND w.state='queued'",
        (bot_id,),
    ).fetchall()
    for work in rows:
        try:
            resume(db, work, stamp)
        except BotError as exc:
            if exc.code != "watch_expired":
                raise
            db.execute("UPDATE bot_work_items SET state='completed',outcome=? WHERE id=?", (str(exc), work["id"]))
        else:
            db.execute("UPDATE bot_work_items SET state='waiting_source' WHERE id=?", (work["id"],))


def _bar_time(bar):
    return bar.timestamp.replace(tzinfo=SHANGHAI) if bar.timestamp.tzinfo is None else bar.timestamp.astimezone(SHANGHAI)


def _bar_evidence(bar):
    return {
        "at": _bar_time(bar).isoformat(), "source": bar.source,
        "open": bar.open, "high": bar.high, "low": bar.low, "close": bar.close, "volume": bar.volume,
    }


def _complete_bars(bars, symbol, local):
    cutoff = (local - BAR_SETTLE).replace(second=0, microsecond=0)
    rows = {}
    conflicted = set()
    for bar in bars:
        at = _bar_time(bar)
        if at > cutoff or at.second or at.microsecond or bar.symbol != symbol or bar.adjusted:
            continue
        if not bar.source or bar.source in {"cache", "sample", "synthetic"}:
            continue
        if not all(math.isfinite(v) for v in (bar.open, bar.high, bar.low, bar.close, bar.volume)):
            continue
        if not 0 < bar.low <= min(bar.close, bar.open) <= max(bar.close, bar.open) <= bar.high or bar.volume < 0:
            continue
        if at in rows and _bar_evidence(rows[at]) != _bar_evidence(bar):
            conflicted.add(at)
        rows[at] = bar
    return {at: bar for at, bar in sorted(rows.items()) if at not in conflicted}


def _volume_comparison(bars, at, bar):
    samples = []
    day = at.date()
    for _ in range(BASELINE_SESSIONS):
        day = prev_trading_day(day)
        sample = bars.get(datetime.combine(day, at.time(), SHANGHAI))
        if not sample or sample.source != bar.source or sample.volume <= 0:
            return None
        samples.append(sample)
    baseline = mean(b.volume for b in samples)
    return {"ratio": bar.volume / baseline, "baseline_volume": baseline,
            "sample_dates": [_bar_time(b).date().isoformat() for b in samples]}


def _pullback(rule, bar, previous_close, progress):
    current = progress.get("candidate")
    price = bar.low if rule.floor_basis == "low" else bar.close
    if current and price < rule.floor:
        return {}, "invalidated", None
    if current:
        progress["low"] = min(progress["low"], price)
        progress["count"] = progress["count"] + 1 if bar.close > rule.ceiling else 0
        if progress["count"] >= rule.confirmation_bars:
            return {}, "confirmed", {**progress, "basis": rule.floor_basis}
        return progress, None, None
    if previous_close is not None and previous_close > rule.ceiling and bar.low <= rule.ceiling and bar.high >= rule.floor:
        if price < rule.floor:
            return {}, "invalidated", None
        return {"candidate": _bar_evidence(bar), "low": price, "count": 0}, "candidate", None
    return {}, None, None


def _breakout(rule, bar, previous_close, progress, comparison):
    if bar.close <= rule.threshold:
        return {}, "invalidated" if progress.get("candidate") and not progress.get("notified") else None, None
    if progress.get("notified"):
        return progress, None, None
    if not progress:
        if previous_close is None or previous_close > rule.threshold:
            return {}, None, None
        progress = {"candidate": _bar_evidence(bar), "count": 0}
    progress["count"] += 1
    ready = progress["count"] >= rule.confirmation_bars
    if ready and (rule.min_volume_ratio is None or (comparison and comparison["ratio"] >= rule.min_volume_ratio)):
        return {**progress, "notified": True}, "confirmed", {**progress, "volume": comparison}
    return progress, "candidate" if progress["count"] == 1 else None, None


def _notify_text(plan, rule, bar, evidence):
    at = _bar_time(bar).strftime("%m月%d日 %H:%M")
    source = {"sina": "新浪行情", "tencent": "腾讯行情", "akshare": "东方财富行情"}.get(bar.source, bar.source)
    if isinstance(rule, PullbackWatch):
        basis = "最低价" if rule.floor_basis == "low" else "最低分钟收盘价"
        result = (
            f"回踩 {_price(rule.floor)}–{_price(rule.ceiling)} 后回稳。观察段{basis} "
            f"{_price(evidence['low'])}，随后 {evidence['count']} 分钟收在区间上方"
        )
    else:
        result = f"连续 {evidence['count']} 分钟站上 {_price(rule.threshold)}"
        if volume := evidence.get("volume"):
            result += f"，确认分钟成交量为前三个交易日同时段均量的 {volume['ratio']:.2f} 倍"
    return f"{plan.symbol} · {result}。{at} 分钟收盘 {_price(bar.close)}（{source}）。"


def _put_event(service, db, row, rule, bar, status, proof):
    instant = _bar_time(bar)
    return service._event(
        db, row["bot_id"], WATCH_EVENT, f"intraday:{row['work_id']}:{row['work_revision']}:{rule.kind}:{instant.isoformat()}:{status}",
        {"work_id": row["work_id"], "symbol": bar.symbol, "status": status, "rule": rule.model_dump(mode="json"),
         "bar": _bar_evidence(bar), "evidence": proof,
         "title": (f"{bar.symbol} · {_bar_time(bar):%H:%M} "
                   + {"candidate": "触及价位，开始核验", "invalidated": "观察条件失效",
                      "confirmed": "价量条件确认", "late_confirmed": "补录已过时的命中"}[status])},
        state="consumed",
    )


def _advance(service, db, row, bars, local):
    plan = IntradayWatch.model_validate_json(row["spec"])
    active, due = _polling(local)
    if plan.expires_at:
        if plan.expires_at <= local:
            db.execute("UPDATE bot_work_items SET state='completed',outcome=?,updated_at=? WHERE id=?",
                       (f"{plan.symbol} 盘中盯盘已到期。", local.isoformat(), row["work_id"]))
            return
        due = min(due, plan.expires_at.astimezone(timezone.utc).isoformat())
    if not active:
        db.execute("UPDATE bot_intraday_watches SET next_due_at=? WHERE work_id=?", (due, row["work_id"]))
        return

    bars = _complete_bars(bars, plan.symbol, local)
    windows = trading_windows(local.date())
    session = [(at, bar) for at, bar in bars.items() if any(start < at <= end for start, end in windows)]
    state = json.loads(row["progress"])
    cursor = datetime.fromisoformat(row["cursor"]) if row["cursor"] else None
    start = datetime.fromisoformat(row["started_at"])
    previous = None
    if cursor and (saved := state.get("bar")):
        previous = (cursor, saved["source"], saved["close"])
    # Backfill the current session in order. Only new, timely confirmations can notify.
    for at, bar in session:
        if at <= start:
            if cursor is None and bar.volume > 0:
                previous = (at, bar.source, bar.close)
            continue
        if cursor and at <= cursor:
            continue
        consecutive = previous and at - previous[0] == MINUTE and previous[1] == bar.source
        if not consecutive:
            state = {}
        if bar.volume > 0:
            for rule in plan.rules:
                progress = state.get(rule.kind, {}).copy()
                prev_close = previous[2] if consecutive else None
                if isinstance(rule, PullbackWatch):
                    next_state, event_state, proof = _pullback(rule, bar, prev_close, progress)
                else:
                    comparison = _volume_comparison(bars, at, bar) if rule.min_volume_ratio and bar.close > rule.threshold else None
                    next_state, event_state, proof = _breakout(rule, bar, prev_close, progress, comparison)
                    if next_state.get("candidate") and not next_state.get("notified") and rule.min_volume_ratio:
                        next_state["volume_missing"] = comparison is None
                state[rule.kind] = next_state
                if event_state:
                    late = event_state == "confirmed" and local - at > FRESHNESS
                    event_id = _put_event(service, db, row, rule, bar, "late_confirmed" if late else event_state,
                                          proof if proof is not None else next_state)
                    if event_state == "confirmed" and not late:
                        bot = service._bot(db, row["bot_id"])
                        service._publish(db, bot, f"intraday:{event_id}", "assistant", _notify_text(plan, rule, bar, proof),
                                         notify=True, work_id=row["work_id"], observation_event_id=event_id,
                                         watch_revision=row["work_revision"], watch_checked_at=at.isoformat())
            previous = (at, bar.source, bar.close)
            state["bar"] = _bar_evidence(bar)
        else:
            state = {}
            previous = None
        cursor = at
    latest = session[-1][0] if session else None
    status = ("quote_gap" if not latest or local - latest > FRESHNESS else
              "volume_gap" if state.get("breakout", {}).get("volume_missing") else "watching")
    if status != row["status"]:
        prefix = {
            "quote_gap": "暂无法核对最新完整分钟行情。已保留观察，行情恢复后继续。",
            "volume_gap": "已接近突破条件，历史同时段成交量不足，继续核验。",
            "watching": "正在按交易时段观察。",
        }[status]
        db.execute("UPDATE bot_work_items SET outcome=?,updated_at=? WHERE id=?",
                   (prefix + _description(plan), local.isoformat(), row["work_id"]))
    db.execute("UPDATE bot_intraday_watches SET next_due_at=?,cursor=?,progress=?,status=? WHERE work_id=?",
               (due, cursor.isoformat() if cursor else None, encode(state), status, row["work_id"]))


def maintain(service, *, config, at=None):
    at = at or datetime.now(timezone.utc)
    local = at.astimezone(SHANGHAI)
    with service.connect() as db:
        due = db.execute(_ACTIVE + " AND o.next_due_at<=? ORDER BY o.next_due_at,o.work_id LIMIT 20",
                         (service.owner_id, at.astimezone(timezone.utc).isoformat())).fetchall()
    if not due:
        return
    from trade_compass_agent.runtime.market_stack import MarketStack

    stack = None
    if _polling(local)[0]:
        try:
            stack = MarketStack.from_config(replace(config, data_dir=service.data_dir, memory_dir=service.memory_dir))
        except (OSError, ValueError, RuntimeError):
            pass
    rows = sorted(due, key=lambda row: json.loads(row["spec"])["symbol"])
    for symbol, matches in groupby(rows, key=lambda row: json.loads(row["spec"])["symbol"]):
        matches = list(matches)
        bars = []
        if stack:
            with_volume = any(rule.get("min_volume_ratio") for row in matches for rule in json.loads(row["spec"])["rules"])
            try:
                bars = stack.provider.get_bars(symbol, timeframe="1m", limit=1100 if with_volume else 245)
            except (OSError, ValueError, RuntimeError):
                pass
        with service.connect(write=True) as db:
            for before in matches:
                current = db.execute(
                    _ACTIVE + " AND o.work_id=? AND o.work_revision=? AND o.next_due_at=?",
                    (service.owner_id, before["work_id"], before["work_revision"], before["next_due_at"]),
                ).fetchone()
                if current and current["started_at"] == before["started_at"]:
                    _advance(service, db, current, bars, local)


def materialize_notice(service, row, payload):
    """Serialize the first chat publication with controls for the same watch."""
    checked = datetime.fromisoformat(payload["watch_checked_at"])
    with service.connect(write=True) as db:
        active = db.execute(_ACTIVE + " AND o.work_id=? AND o.work_revision=?",
                            (service.owner_id, payload["work_id"], payload["watch_revision"])).fetchone()
        session = service.sessions.get(row["session_id"])
        already_written = session and any(message.message_id == row["id"] for message in session.messages)
        fresh = (active and checked > datetime.fromisoformat(active["started_at"])
                 and datetime.fromisoformat(now()) - checked <= FRESHNESS)
        if already_written or fresh:
            return service._materialize_publication(row, payload, bot=service._bot(db, row["bot_id"]))
        db.execute("UPDATE bot_outbox SET state='withdrawn' WHERE id=?", (row["id"],))
        return None
