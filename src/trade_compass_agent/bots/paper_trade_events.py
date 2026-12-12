"""Archive committed main-account paper trades without executing or reconciling them."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import logging
import math
from pathlib import Path
import sqlite3

from trade_compass_agent.bots.store import BotService, encode
from trade_compass_agent.domain import PaperTrade
from trade_compass_agent.portfolio.simulator import JsonPaperPortfolio
from trade_compass_agent.portfolio.trading_policy import portfolio_transaction

KIND = "paper_trade_recorded"
FileVersion = tuple[int, int, int, int]
logger = logging.getLogger(__name__)


def _version(path: Path) -> FileVersion:
    status = path.stat()
    return status.st_dev, status.st_ino, status.st_mtime_ns, status.st_size


def _receipt(trade: PaperTrade) -> dict:
    return {
        "id": trade.trade_id, "symbol": trade.symbol, "account": trade.account.value, "side": trade.side,
        "quantity": trade.quantity, "price": trade.price, "recorded_at": trade.timestamp.isoformat(),
        "local_date": trade.timestamp.date().isoformat() if trade.timestamp.utcoffset() is None else None,
        "price_source": trade.price_source, "price_as_of": trade.price_as_of.isoformat() if trade.price_as_of else None,
    }


def _order_matches(db, keys):
    candidates = defaultdict(list)
    if not keys:
        return candidates
    # The full and shortened trade IDs are both written by supported versions.
    # Only a matching conditional-order record can link a fill to an approval.
    for row in db.execute(
        "SELECT o.*, a.work_id, b.owner_id FROM bot_conditional_orders o JOIN bot_attentions a ON a.id=o.attention_id "
        "JOIN bots b ON b.id=a.bot_id WHERE a.bot_id=o.bot_id AND a.kind='order_card'",
    ):
        for key in {row["trade_id"], f"card-{row['attention_id']}", f"card-{row['attention_id'][:12]}"} & keys:
            candidates[key].append(row)
    return candidates


def _archive(service, trades):
    receipts, conflicted = {}, set()
    for trade in trades:
        if (not trade.symbol or not trade.trade_id or trade.side not in {"buy", "sell"}
                or trade.quantity <= 0 or not math.isfinite(trade.price) or trade.price <= 0):
            conflicted.add(trade.trade_id)
            continue
        receipt = _receipt(trade)
        if receipts.setdefault(trade.trade_id, receipt) != receipt:
            conflicted.add(trade.trade_id)
    if conflicted:
        logger.warning("Skipping %d invalid or conflicting paper-trade receipts", len(conflicted))
    for key in conflicted:
        receipts.pop(key, None)
    if not receipts:
        return True

    with service.connect(write=True) as db:
        existing = {row[0] for row in db.execute(
            "SELECT e.dedupe_key FROM bot_events e JOIN bots b ON b.id=e.bot_id "
            "WHERE b.owner_id=? AND e.kind=? AND e.dedupe_key IN (SELECT value FROM json_each(?))",
            (service.owner_id, KIND, encode([f"paper-trade:{key}" for key in receipts])),
        )}
        pending = {key: receipt for key, receipt in receipts.items() if f"paper-trade:{key}" not in existing}
        orders = _order_matches(db, pending.keys())
        primary = service._primary_bot_id(db)
        if primary and service._bot(db, primary)["lifecycle"] == "archived":
            primary = None
        complete = True
        for trade_id, receipt in pending.items():
            candidates = orders.get(trade_id, ())
            if candidates:
                compatible = [row for row in candidates if row["owner_id"] == service.owner_id
                              and row["state"] in {"waiting_price", "filled"}
                              and all(row[key] == receipt[key] for key in
                              ("account", "symbol", "side", "quantity"))
                              and row["price_min"] <= receipt["price"] <= row["price_max"]
                              and row["trade_id"] in {None, trade_id}]
                if len(compatible) != 1:
                    logger.warning("Paper-trade receipt does not identify a unique matching order")
                    continue
                order = compatible[0]
                bot_id = order["bot_id"]
                relation = {"attention_id": order["attention_id"], "work_id": order["work_id"]}
            else:
                bot_id, relation = primary, {}
            if not bot_id:
                complete = False
                continue
            timestamp = datetime.fromisoformat(receipt["recorded_at"])
            created_at = timestamp.astimezone(timezone.utc).isoformat() if timestamp.utcoffset() is not None else None
            service._event(db, bot_id, KIND, f"paper-trade:{trade_id}", {
                "symbol": receipt["symbol"], "source": "paper_trades", "taint": "internal", "hop_count": 0,
                "paper_trade": receipt, **relation,
            }, state="consumed", created_at=created_at)
    return complete


def synchronize(data_dir: Path, memory_dir: Path, previous: FileVersion | None) -> FileVersion | None:
    path = data_dir / "paper_trades.jsonl"
    try:
        if _version(path) == previous:
            return previous
        with portfolio_transaction(path):
            version = _version(path)
            trades = JsonPaperPortfolio(path).trades
        # Releasing the portfolio lock before waiting on SQLite keeps the
        # checkpoint independent of paper execution and conditional-order recovery.
        if not trades or _archive(BotService(data_dir, memory_dir), trades):
            return version
    except FileNotFoundError:
        return None
    except (OSError, sqlite3.Error, KeyError, ValueError, TypeError, AttributeError) as exc:
        logger.warning("Paper-trade event synchronization incomplete: %s", type(exc).__name__)
    return previous
