"""Explicit signal references and ledger-derived, account-aware outcomes."""

import logging
from pathlib import Path

from trade_compass_agent.append_log import repair_append_log_tail
from trade_compass_agent.concurrency import file_transaction
from trade_compass_agent.domain.signals import TradingSignal
from trade_compass_agent.evaluation.research import ResearchStore
from trade_compass_agent.evaluation.signal_store import append_signal, load_signals
from trade_compass_agent.portfolio.trading_policy import portfolio_transaction

logger = logging.getLogger(__name__)


def validate_research_reference(data_dir: Path, data: dict) -> dict:
    keys = ("strategy_id", "strategy_version", "research_run_id")
    refs = {key: data.get(key) for key in keys}
    if bool(refs["strategy_id"]) != bool(refs["strategy_version"]):
        raise ValueError("strategy_id 与 strategy_version 必须同时提供")
    store = ResearchStore(data_dir)
    if refs["strategy_id"]:
        strategy = store.get_strategy(refs["strategy_id"], refs["strategy_version"])
        if strategy["definition"]["market"] != "CN":
            raise ValueError("当前模拟账户只能关联 A 股策略")
    if refs["research_run_id"]:
        run = store.get_run(refs["research_run_id"])
        if (run["strategy_id"], run["strategy_version"], run["symbol"]) != (
            refs["strategy_id"], refs["strategy_version"], data.get("symbol"),
        ):
            raise ValueError("研究记录与策略版本或标的不一致")
    return refs


def resolve_signal_reference(data_dir: Path, signal_id: str | None, symbol: str, account: str) -> dict:
    if not signal_id:
        return {}
    records = [
        record for record in load_signals(data_dir)
        if record.get("signal_id") == signal_id
    ]
    if len(records) != 1:
        raise ValueError("信号不存在或 ID 不唯一")
    signal = records[0]
    if signal.get("symbol") != symbol or (signal.get("account") and signal["account"] != account):
        raise ValueError("信号的标的或账户与成交不一致")
    refs = validate_research_reference(data_dir, signal)
    return {"signal_id": signal_id, "source_skills": tuple(signal.get("source_skills") or []), **refs}


def reconcile_signal_executions(data_dir: Path, portfolio=None, *, costs=None, blocking: bool = True) -> int:
    """Derived tracking is rebuildable; never infer links for legacy fills."""
    from trade_compass_agent.evaluation.signal_tracker import SignalTracker
    from trade_compass_agent.portfolio import JsonPaperPortfolio

    costs = portfolio.costs if portfolio is not None else costs
    tracker = SignalTracker(data_dir)
    changed = 0
    ledger_path = data_dir / "paper_trades.jsonl"
    # Serialize ledger snapshots against other rebuilds, then release the ledger before using derived stores.
    with file_transaction(tracker.path.with_suffix(".reconcile.lock"), blocking=blocking):
        with portfolio_transaction(ledger_path, blocking=blocking):
            portfolio = JsonPaperPortfolio(ledger_path, costs=costs)
            portfolio.remember_signal_metadata(portfolio.trades)
        with file_transaction(tracker.path.with_suffix(".lock"), blocking=blocking):
            repair_append_log_tail(tracker.path)
            signals = _restore_tracked_signals(portfolio.trades, tracker)
            with tracker._lock:
                allocations = portfolio.realized_trades()
                records = tracker._load_all()
                for record in records:
                    buys = [trade for trade in portfolio.trades if trade.side == "buy" and trade.signal_id == record.signal_id]
                    if not buys:
                        continue
                    accounts = {trade.account.value for trade in buys}
                    if len(accounts) != 1 or (record.account and record.account not in accounts):
                        record.attribution_status = "ambiguous_accounts"
                        record.status = "pending"
                        record.actual_entry = record.actual_exit = record.actual_pnl = None
                        record.net_pnl = record.fees = None
                        record.outcome = ""
                        record.closed_at = None
                        changed += 1
                        continue
                    record.account = next(iter(accounts))
                    record.entry_trade_ids = [trade.trade_id for trade in buys]
                    fills = [fill for fill in allocations if fill.entry_trade_id in record.entry_trade_ids]
                    record.exit_trade_ids = list(dict.fromkeys(fill.exit_trade_id for fill in fills))
                    record.entry_quantity = sum(trade.quantity for trade in buys)
                    record.resolved_quantity = sum(fill.quantity for fill in fills)
                    record.actual_entry = sum(trade.quantity * trade.price for trade in buys) / record.entry_quantity
                    record.net_pnl = round(sum(fill.pnl for fill in fills), 4)
                    record.fees = round(sum(fill.fees for fill in fills), 4)
                    entry_fee_by_id = {trade.trade_id: portfolio.estimate_fee(trade) / trade.quantity for trade in buys}
                    basis = sum(fill.quantity * (fill.entry_price + entry_fee_by_id[fill.entry_trade_id]) for fill in fills)
                    record.actual_pnl = round(record.net_pnl / basis * 100, 4) if basis else None
                    record.actual_exit = (sum(fill.exit_price * fill.quantity for fill in fills) / record.resolved_quantity
                                          if record.resolved_quantity else None)
                    record.status = "closed" if record.resolved_quantity == record.entry_quantity else "active"
                    record.outcome = ("win" if record.net_pnl > 0 else "loss" if record.net_pnl < 0 else "breakeven") if record.status == "closed" else ""
                    record.closed_at = max(fill.closed_at for fill in fills).isoformat() if record.status == "closed" else None
                    if record.closed_at:
                        record.days_held = (max(fill.closed_at for fill in fills).date() - min(trade.timestamp for trade in buys).date()).days
                    if any(trade.signal_attribution == "migrated_historical" for trade in buys):
                        record.attribution_status = "migrated_historical"
                    elif record.attribution_status != "migrated_historical":
                        record.attribution_status = "explicit_ledger"
                    record.outcome_basis = "execution_net_pnl"
                    changed += 1
                if changed:
                    tracker._save_all(records)
    _publish_execution_signals(data_dir, signals)
    return changed


def _restore_tracked_signals(trades, tracker) -> dict[str, TradingSignal]:
    """Register signals from authoritative fill snapshots for outcome tracking."""
    signals = {}
    for trade in trades:
        if trade.side != "buy" or not trade.execution_signal:
            continue
        try:
            signal = TradingSignal.model_validate(trade.execution_signal)
        except ValueError:
            logger.warning("Invalid committed execution signal snapshot")
            continue
        if signal.signal_id == trade.signal_id and signal.symbol == trade.symbol:
            signals[signal.signal_id] = signal
    if signals:
        tracked = {record.signal_id for record in tracker._load_all()}
        for signal_id, signal in signals.items():
            if signal_id not in tracked:
                tracker.track_signal(signal.model_dump(mode="json"))
    return signals


def _publish_execution_signals(data_dir: Path, signals: dict[str, TradingSignal]) -> None:
    """Fill missing log records under each log's own lock, without waiting behind readers."""
    if not signals:
        return

    from trade_compass_agent.ops.audit import JsonAuditLog
    from trade_compass_agent.runtime.tools.signals import _record_audit

    try:
        with file_transaction(data_dir / "signals.append.lock", blocking=False):
            signal_ids = {row["signal_id"] for row in load_signals(data_dir, skip_invalid=True)
                          if isinstance(row.get("signal_id"), str)}
            for signal_id, signal in signals.items():
                if signal_id not in signal_ids:
                    append_signal(data_dir, signal)
    except OSError as exc:
        logger.warning("Committed signal log recovery unavailable (%s)", type(exc).__name__)

    try:
        with file_transaction(data_dir / "audit.append.lock", blocking=False):
            audit = JsonAuditLog(data_dir / "audit.jsonl", skip_invalid=True)
            audited = {event.payload["signal_id"] for event in audit.events
                       if event.event_type == "trading_signal" and isinstance(event.payload.get("signal_id"), str)}
            for signal_id, signal in signals.items():
                if signal_id not in audited:
                    _record_audit(data_dir, signal, audit=audit)
    except OSError as exc:
        logger.warning("Committed signal audit recovery unavailable (%s)", type(exc).__name__)
