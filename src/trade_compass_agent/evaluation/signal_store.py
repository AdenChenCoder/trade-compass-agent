"""Persistence and event-time ordering for the shared trading signal log."""

from datetime import datetime
from itertools import groupby
from operator import itemgetter
from pathlib import Path

from trade_compass_agent.append_log import append_log_record, read_append_log
from trade_compass_agent.domain.signals import TradingSignal, signal_time


def append_signal(data_dir: Path, signal: TradingSignal) -> None:
    append_log_record(data_dir / "signals.jsonl", signal.model_dump_json())


def load_signals(data_dir: Path, *, skip_invalid: bool = False) -> list[dict]:
    return read_append_log(data_dir / "signals.jsonl", skip_invalid=skip_invalid)


def _ordering_time(row: dict) -> datetime | None:
    timestamp = row.get("timestamp")
    if not isinstance(timestamp, str):
        return None
    try:
        recorded = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    # The legacy L5 writer used the host's local clock. Other named writers recorded Shanghai time.
    if recorded.tzinfo is None and row.get("source_specialist") in (None, "", "screener"):
        return None
    return signal_time(recorded)


def _in_event_order(rows: list[dict]) -> list[dict]:
    """Reorder comparable runs without moving a row across an ambiguous legacy timestamp."""
    order = []
    entries = ((row, _ordering_time(row)) for row in rows)
    for comparable, run in groupby(entries, key=lambda entry: entry[1] is not None):
        ordered_run = sorted(run, key=itemgetter(1)) if comparable else run
        order.extend(row for row, _ in ordered_run)
    return order


def recent_signals(data_dir: Path) -> list[dict]:
    return _in_event_order(load_signals(data_dir, skip_invalid=True))


def latest_signals_by_symbol(data_dir: Path) -> dict[str, dict]:
    by_symbol: dict[str, list[dict]] = {}
    for row in load_signals(data_dir, skip_invalid=True):
        symbol = row.get("symbol")
        if isinstance(symbol, str):
            by_symbol.setdefault(symbol, []).append(row)
    return {symbol: _in_event_order(rows)[-1] for symbol, rows in by_symbol.items()}
