"""Deterministic due-date replay for audited signals and finalized cached prices."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
import json
import math

from trade_compass_agent.bots.models import SignalReviewTrigger
from trade_compass_agent.bots.observations import SHANGHAI, record_observation
from trade_compass_agent.data import LocalBarCacheProvider
from trade_compass_agent.data.providers import ProviderError, split_symbol
from trade_compass_agent.evaluation.follow_through import closing_return
from trade_compass_agent.ops.audit import JsonAuditLog
from trade_compass_agent.ops.trading_calendar import is_trading_day, next_trading_day, prev_trading_day

CHECK_AFTER = time(15, 15)
_ACTIVE = """
FROM bot_signal_observers o JOIN bot_responsibilities r ON r.id=o.responsibility_id
JOIN bots b ON b.id=r.bot_id
WHERE b.owner_id=? AND b.lifecycle='active' AND r.state='active'
AND json_extract(b.spec,'$.autonomy_enabled')=1
AND json_extract(b.spec,'$.capabilities.signal_evaluations')=1
AND json_extract(b.spec,'$.capabilities.market_data')=1
"""


def _shanghai_time(day):
    return datetime.combine(day, CHECK_AFTER, SHANGHAI).astimezone(timezone.utc)


def signal_read_days():
    local = datetime.now(SHANGHAI)
    today = local.date()
    through = today if is_trading_day(today) and local.time() >= CHECK_AFTER else prev_trading_day(today)
    return today, through


def signal_session_date(event):
    stamp = event.timestamp
    return (stamp.astimezone(SHANGHAI) if stamp.tzinfo else stamp).date()


def signal_session_dates(signal_date):
    first_session = signal_date if is_trading_day(signal_date) else next_trading_day(signal_date)
    entry = next_trading_day(first_session)
    end = entry
    checkpoints = {}
    for days in range(1, 6):
        end = next_trading_day(end)
        checkpoints[days] = end
    return entry, checkpoints


def cached_signal_series(cache, symbol, until):
    market, code = split_symbol(symbol)
    aliases = (symbol, f"{code}.{market.upper()}", f"{code}.{market}",
               f"{market}{code}", f"{market.upper()}{code}", f"{market}.{code}", f"{market.upper()}.{code}")
    symbols = {alias.upper() for alias in aliases}
    series = []
    for alias in dict.fromkeys(aliases):
        try:
            bars = cache.read_closed_daily_history(alias, until)
        except (ProviderError, OSError, ValueError, KeyError, TypeError, OverflowError):
            continue
        if daily := {
            bar.timestamp.date(): bar for bar in bars
            if bar.symbol.upper() in symbols and isinstance(bar.source, str) and bar.source not in {"", "sample", "synthetic"}
            and math.isfinite(bar.close) and bar.close > 0 and math.isfinite(bar.volume) and bar.volume > 0
        }:
            series.append(daily)
    return series


def audited_signal_symbol(event):
    if event.event_type not in {"trading_signal", "recommendation"}:
        return None
    symbol = str(event.payload.get("symbol", ""))
    if len(symbol) != 6 or not symbol.isascii() or not symbol.isdigit():
        return None
    if event.payload.get("provider") in ("sample", "synthetic"):
        return None
    return symbol


def signal_price_return(entry, close):
    if not entry or not close or (entry.source, entry.adjusted) != (close.source, close.adjusted):
        return None
    change = closing_return(entry.close, close.close)
    return change if math.isfinite(change) else None


def signal_series_for_session(series, entry_day, through, due_dates):
    selected, verified = {}, {}
    for bars in series:
        entry = bars.get(entry_day)
        if entry is None:
            continue
        dates = [entry_day, *(
            due for due in due_dates if due <= through and signal_price_return(entry, bars.get(due)) is not None
        )]
        values = {
            day: (bars[day].source, bars[day].adjusted, bars[day].close, bars[day].high, bars[day].low)
            for day in dates
        }
        # Use one series for the whole signal. An alias can add dates only
        # if it agrees with the already verified baseline and observations.
        if len(values) > len(verified) and verified.items() <= values.items():
            selected, verified = bars, values
    return selected


def _scan(row, events, schedule_by_day, read_bars, at, known):
    spec = row["spec"]
    trigger = SignalReviewTrigger.model_validate(spec["trigger"])
    approved = datetime.fromisoformat(row["created_at"])
    earliest = approved.astimezone(SHANGHAI).date()
    market_day = at.astimezone(SHANGHAI).date()
    for _ in range(7):
        earliest = prev_trading_day(earliest)
    prefix = f"signal-review:{row['responsibility_id']}:"
    base = {"condition": trigger.model_dump(mode="json"), "objective": spec["objective"],
            "market_phase": "post_close", "actual_wake_at": at.isoformat(), "hop_count": 0, "taint": "external"}
    if events is None:
        yield f"{prefix}log:{market_day}", "observation_gap", {
            **base, "reason": "signal_log_unavailable", "scheduled_for": _shanghai_time(market_day).isoformat(),
        }
        return

    for event in events:
        symbol = audited_signal_symbol(event)
        if not symbol or (trigger.symbol and symbol != trigger.symbol):
            continue
        signal_day = signal_session_date(event)
        if signal_day < earliest:
            continue
        if signal_day not in schedule_by_day:
            schedule_by_day[signal_day] = signal_session_dates(signal_day)
        entry_day, horizons = schedule_by_day[signal_day]
        bars = None
        for days in trigger.horizons:
            due_day = horizons[days]
            scheduled = _shanghai_time(due_day)
            key = f"{prefix}{event.id}:{days}"
            if not approved < scheduled <= at or key in known:
                continue
            evidence = {
                **base, "symbol": symbol, "audit_id": event.id, "signal_date": signal_day.isoformat(),
                "horizon": days, "entry_date": entry_day.isoformat(), "due_date": due_day.isoformat(),
                "scheduled_for": scheduled.isoformat(),
            }
            if bars is None:
                series = read_bars(symbol)
                bars = signal_series_for_session(series, entry_day, market_day, horizons.values())
            entry, close = bars.get(entry_day), bars.get(due_day)
            change = signal_price_return(entry, close)
            if change is None:
                if f"{key}:gap" not in known:
                    yield f"{key}:gap", "observation_gap", {**evidence, "reason": "signal_close_unavailable"}
                continue
            yield key, "signal_reviewed", {
                **evidence, "source": entry.source, "adjusted": entry.adjusted,
                "entry_close": entry.close, "measured_close": close.close,
                "price_return": change,
            }


def maintain_signal_observers(service, *, config=None):
    from trade_compass_agent.bots.watchdog import source_status

    at = datetime.now(timezone.utc)
    local = at.astimezone(SHANGHAI)
    stamp = at.isoformat()
    with service.connect() as db:
        rows = [dict(row) for row in db.execute(
            "SELECT o.*,r.bot_id,r.revision,r.created_at,r.spec " + _ACTIVE + " AND o.next_due_at<=?",
            (service.owner_id, stamp),
        )]
    if not rows:
        return
    trading = is_trading_day(local.date())
    checking = trading and local.time() >= CHECK_AFTER
    if checking:
        due = at + timedelta(minutes=5)
        try:
            events = JsonAuditLog(service.data_dir / "audit.jsonl", repair_tail=False).events
        except (OSError, ValueError, KeyError, TypeError):
            events = None
        cache = LocalBarCacheProvider(service.data_dir / "market_cache")
        schedules = {}
        daily = {}

        def read_bars(symbol):
            if symbol not in daily:
                daily[symbol] = cached_signal_series(cache, symbol, local.date())
            return daily[symbol]
    else:
        day = local.date() if trading else next_trading_day(local.date())
        due = _shanghai_time(day)

    for row in rows:
        records = []
        if checking:
            with service.connect() as db:
                seen = {item[0] for item in db.execute(
                    "SELECT e.dedupe_key FROM bot_event_dispositions d JOIN bot_events e ON e.id=d.event_id WHERE d.responsibility_id=?",
                    (row["responsibility_id"],),
                )}
            row["spec"] = json.loads(row["spec"])
            records = list(_scan(row, events, schedules, read_bars, at, seen))
        with service.connect(write=True) as db:
            if not db.execute(
                "SELECT 1 " + _ACTIVE + " AND r.id=? AND r.revision=? AND o.next_due_at=?",
                (service.owner_id, row["responsibility_id"], row["revision"], row["next_due_at"]),
            ).fetchone():
                continue
            db.execute("UPDATE bot_signal_observers SET next_due_at=? WHERE responsibility_id=?",
                       (due.isoformat(), row["responsibility_id"]))
            if checking:
                source_status(db, row["responsibility_id"], "signal_log", unavailable=events is None, at=stamp)
            for key, outcome, evidence in records:
                record_observation(service, db, row, "signal_observation", key, outcome, evidence, observed_at=stamp)
