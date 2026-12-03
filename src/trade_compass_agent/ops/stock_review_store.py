"""Durable, run-owned evidence for intraday short-stock candidate reviews."""

from __future__ import annotations

import json
import logging
import re
from datetime import date
from pathlib import Path

from trade_compass_agent.concurrency import atomic_write, file_transaction

logger = logging.getLogger(__name__)


def review_directory(data_dir: Path, day: date) -> Path:
    return data_dir / "workflows" / "short_stock_assessments" / day.isoformat()


def review_path(data_dir: Path, day: date, run_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
        raise ValueError("Invalid stock review run ID")
    return review_directory(data_dir, day) / f"{run_id}.json"


def write_review(path: Path, review: dict, orders_in_commit: dict, *, initial: bool = False) -> None:
    content = json.dumps({
        "schema_version": 1, "run_id": path.stem, "as_of": path.parent.name,
        "review": review, "orders_in_commit": orders_in_commit,
    }, ensure_ascii=False) + "\n"
    if initial:
        with file_transaction(path.with_suffix(".lock")):
            if path.exists():
                raise FileExistsError("本轮已有候选评估记录")
            atomic_write(path, content)
    else:
        atomic_write(path, content)


def load_review(data_dir: Path, path: Path) -> dict:
    from trade_compass_agent.portfolio import JsonPaperPortfolio

    record = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict) or (record.get("schema_version"), record.get("run_id"), record.get("as_of")) != (
        1, path.stem, path.parent.name,
    ):
        raise ValueError("Unrecognized stock review record")
    review = record.get("review")
    if (not isinstance(review, dict) or review.get("discovery_status") not in ("available", "unavailable")
            or not isinstance(review.get("candidates"), list) or not all(
                isinstance(row, dict) and isinstance(row.get("symbol"), str)
                and row.get("outcome") in ("conditions_not_met", "data_unavailable", "decision_unrecorded",
                                           "executed", "rejected", "execution_unknown")
                and all(isinstance(row.get(key, ""), str) for key in ("reason", "trade_id"))
                and isinstance(row.get("gaps", []), list) and all(isinstance(gap, str) for gap in row.get("gaps", []))
                for row in review["candidates"]
            )):
        raise ValueError("Invalid candidate review")
    pending = record.get("orders_in_commit")
    if not isinstance(pending, dict) or not all(
        isinstance(trade_id, str) and isinstance(order, dict)
        and isinstance(order.get("symbol"), str) and isinstance(order.get("timestamp"), str)
        for trade_id, order in pending.items()
    ):
        raise ValueError("Invalid candidate trade links")
    if not pending:
        return review
    try:
        trades = JsonPaperPortfolio(data_dir / "paper_trades.jsonl").trades
    except (OSError, KeyError, TypeError, ValueError):
        logger.warning("Could not reconcile the candidate order against the paper ledger")
        return review
    ledger = {(trade.trade_id, trade.timestamp.isoformat()): trade for trade in trades}
    rows = {row.get("symbol"): row for row in review["candidates"] if isinstance(row.get("symbol"), str)}
    for trade_id, order in pending.items():
        row = rows.get(order["symbol"])
        trade = ledger.get((trade_id, order["timestamp"]))
        if (row is not None and row.get("outcome") != "executed" and trade
                and trade.symbol == order["symbol"] and trade.account == "short_stock" and trade.side == "buy"):
            _apply_ledger_fill(row, trade_id)
    return review


def _apply_ledger_fill(row: dict, trade_id: str) -> None:
    if row.get("outcome") in ("conditions_not_met", "data_unavailable") and row.get("reason") and "decision" not in row:
        keys = ("outcome", "reason", "decision_source", "decision_excerpt", "decision_basis")
        row["decision"] = {key: row[key] for key in keys if key in row}
    row.pop("reason", None)
    row.update(outcome="executed", trade_id=trade_id,
               execution={"outcome": "executed", "trade_id": trade_id, "source": "paper_ledger"})


def merge_reviews(finalized: dict | None, journal: dict | None) -> dict | None:
    """Use committed workflow results and recover only additional candidate or ledger facts."""
    if not finalized or not journal:
        return finalized or journal
    candidates = {row["symbol"]: dict(row) for row in finalized.get("candidates", [])
                  if isinstance(row, dict) and isinstance(row.get("symbol"), str)}
    for saved in journal["candidates"]:
        symbol = saved["symbol"]
        if symbol not in candidates:
            candidates[symbol] = saved
        elif (candidates[symbol].get("outcome") != "executed"
              and isinstance(execution := saved.get("execution"), dict)
              and execution.get("source") == "paper_ledger" and saved.get("trade_id")):
            _apply_ledger_fill(candidates[symbol], saved["trade_id"])
    return {**journal, **finalized, "candidates": list(candidates.values())}


def read_saved_review(data_dir: Path, day: date, run_id: str) -> dict | None:
    try:
        return load_review(data_dir, review_path(data_dir, day, run_id))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("Could not read durable stock review for %s", day.isoformat())
        return None
