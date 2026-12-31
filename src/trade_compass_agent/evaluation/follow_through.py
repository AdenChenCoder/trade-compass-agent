from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, timedelta

from trade_compass_agent.data import MarketDataProvider
from trade_compass_agent.domain import AuditEvent, Bar, EvaluationMetric, SignalFollowThrough
from trade_compass_agent.evaluation.metrics import MetricsEngine
from trade_compass_agent.ops.audit import select_signal_audit_events


NEUTRAL_SIGNAL_ACTIONS = frozenset({"hold", "observe", "neutral", "wait_pullback", "观望"})
BEARISH_SIGNAL_ACTIONS = frozenset(
    {"avoid", "sell", "strong_sell", "short", "reduce", "reject", "exit_trigger", "回避"}
)


def extract_signal_action(payload: dict) -> str:
    raw = payload.get("grade_out") or payload.get("action") or payload.get("rating") or ""
    val = raw.value if hasattr(raw, "value") else str(raw)
    if "." in val:
        val = val.rsplit(".", 1)[-1]
    return val.strip()


@dataclass(frozen=True)
class FollowThroughReport:
    results: list[SignalFollowThrough]
    metrics: list[EvaluationMetric]
    warnings: list[str]


class FollowThroughEvaluator:
    def __init__(self, provider: MarketDataProvider) -> None:
        self.provider = provider
        self.metrics = MetricsEngine()

    def evaluate(self, events: list[AuditEvent], limit: int = 200) -> FollowThroughReport:
        from trade_compass_agent.data.providers import _market_now, _prev_trading_date

        warnings: list[str] = []
        results: list[SignalFollowThrough] = []
        recommendations = select_signal_audit_events(events, limit=limit)
        now = _market_now()
        last_closed = _prev_trading_date(now.date(), now.hour)
        waiting = gaps = 0
        for event in recommendations:
            symbol = str(event.payload.get("symbol", ""))
            if not symbol:
                warnings.append(f"{event.id}: missing symbol")
                continue
            try:
                days_ago = max(0, (now.date() - event.timestamp.date()).days)
                bar_limit = 180 if days_ago <= 180 else min(1000, days_ago + 30)
                bars = self.provider.get_bars(symbol, timeframe="1d", limit=bar_limit)
                bars = [bar for bar in bars if bar.timestamp.date() <= last_closed]
                ft, missing_day = self._evaluate_event(event, bars)
                results.append(ft)
                if missing_day is None:
                    continue
                if missing_day > last_closed:
                    waiting += 1
                else:
                    gaps += 1
                    first_day = bars[0].timestamp.date() if bars else None
                    if first_day is not None and first_day > missing_day:
                        warnings.append(
                            f"{event.id}/{symbol}: cached bars start at {first_day}, after signal date {ft.signal_date}"
                        )
                    else:
                        warnings.append(
                            f"{event.id}/{symbol}: missing daily bar for trading session {missing_day}, follow-through incomplete"
                        )
            except Exception as exc:
                warnings.append(f"{event.id}/{symbol}: follow-through unavailable: {exc}")
        return FollowThroughReport(
            results=results,
            metrics=[
                *self.metrics.follow_through_metrics(results),
                EvaluationMetric(name="waiting_for_session_count", value=waiting, unit="signals"),
                EvaluationMetric(name="missing_daily_bar_count", value=gaps, unit="signals"),
                EvaluationMetric(name="unavailable_count", value=len(recommendations) - len(results), unit="signals"),
            ],
            warnings=warnings,
        )

    def _evaluate_event(self, event: AuditEvent, bars: list[Bar]) -> tuple[SignalFollowThrough, date | None]:
        from trade_compass_agent.ops.trading_calendar import next_trading_day

        payload = event.payload
        action = extract_signal_action(payload)
        signal_date = event.timestamp.date()
        result = SignalFollowThrough(
            audit_id=event.id,
            symbol=str(payload.get("symbol", "")),
            action=action,
            signal_date=signal_date,
            entry_close=0.0,
            return_1d=None,
            return_3d=None,
            return_5d=None,
            max_runup=None,
            max_drawdown=None,
            status="no_entry_bar",
        )
        # The first session on or after emission anchors the next-session entry.
        # A missing session never shifts the entry or the holding-period window.
        anchor_day = next_trading_day(signal_date - timedelta(days=1))
        entry_day = next_trading_day(anchor_day)
        by_date = {bar.timestamp.date(): bar for bar in bars}
        for day in (anchor_day, entry_day):
            if day not in by_date:
                return result, day

        entry_close = by_date[entry_day].close
        future = []
        missing_day = None
        day = entry_day
        for _ in range(5):
            day = next_trading_day(day)
            if day not in by_date:
                missing_day = day
                break
            future.append(by_date[day])

        is_bearish = action.lower() in BEARISH_SIGNAL_ACTIONS

        r1 = _return_at(future, entry_close, 1)
        r3 = _return_at(future, entry_close, 3)
        r5 = _return_at(future, entry_close, 5)
        runup = _max_runup(future, entry_close)
        drawdown = _max_drawdown(future, entry_close)

        if is_bearish:
            r1 = round(-r1, 4) if r1 is not None else None
            r3 = round(-r3, 4) if r3 is not None else None
            r5 = round(-r5, 4) if r5 is not None else None
            runup, drawdown = (
                round(-drawdown, 4) if drawdown is not None else None,
                round(-runup, 4) if runup is not None else None,
            )

        status = "complete" if len(future) >= 5 else "pending"

        return replace(
            result,
            entry_close=entry_close,
            return_1d=r1,
            return_3d=r3,
            return_5d=r5,
            max_runup=runup,
            max_drawdown=drawdown,
            status=status,
        ), missing_day


def _return_at(future: list[Bar], entry_close: float, days: int) -> float | None:
    if entry_close <= 0 or len(future) < days:
        return None
    return closing_return(entry_close, future[days - 1].close)


def closing_return(entry_close: float, measured_close: float) -> float:
    return round((measured_close - entry_close) / entry_close, 4)


def _max_runup(future: list[Bar], entry_close: float) -> float | None:
    if entry_close <= 0 or not future:
        return None
    return round((max(bar.high for bar in future) - entry_close) / entry_close, 4)


def _max_drawdown(future: list[Bar], entry_close: float) -> float | None:
    if entry_close <= 0 or not future:
        return None
    return round((min(bar.low for bar in future) - entry_close) / entry_close, 4)
