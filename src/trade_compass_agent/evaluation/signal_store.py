"""Persistence and event-time ordering for the shared trading signal log."""

from pathlib import Path

from trade_compass_agent.append_log import append_log_record, read_append_log
from trade_compass_agent.domain.signals import TradingSignal, signal_time


def append_signal(data_dir: Path, signal: TradingSignal) -> None:
    append_log_record(data_dir / "signals.jsonl", signal.model_dump_json())


def load_signals(data_dir: Path, *, skip_invalid: bool = False) -> list[dict]:
    return read_append_log(data_dir / "signals.jsonl", skip_invalid=skip_invalid)


def recent_signals(data_dir: Path) -> list[dict]:
    # Stable ordering retains append order among legacy undated records and equal timestamps.
    return sorted(load_signals(data_dir, skip_invalid=True), key=lambda row: signal_time(row.get("timestamp")))


def latest_signals_by_symbol(data_dir: Path) -> dict[str, dict]:
    return {row["symbol"]: row for row in recent_signals(data_dir) if isinstance(row.get("symbol"), str)}
