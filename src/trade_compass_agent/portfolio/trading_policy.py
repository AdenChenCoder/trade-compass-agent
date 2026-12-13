"""Shared autonomous-trading state and paper-account buying power."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from trade_compass_agent.concurrency import atomic_write, file_transaction
from trade_compass_agent.domain import AccountKind
from trade_compass_agent.portfolio.accounts import AccountStore

if TYPE_CHECKING:
    from trade_compass_agent.portfolio.simulator import PaperPortfolio


class TradeRejected(ValueError):
    def __init__(self, message: str, code: str, **details) -> None:
        super().__init__(message)
        self.payload = {"error": message, "code": code, "trade_rejected": True, **details}


def portfolio_transaction(ledger_path: Path, *, blocking: bool = True, check: Callable[[], None] | None = None):
    """Serialize ledger commits and switch changes across threads and processes."""
    return file_transaction(ledger_path.with_suffix(".lock"), blocking=blocking, check=check)


class AutonomousTradingStore:
    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "autonomous_trading.json"
        self.ledger_path = data_dir / "paper_trades.jsonl"

    def read(self) -> bool:
        if not self.path.exists():
            return False
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        enabled = payload.get("enabled") if isinstance(payload, dict) else None
        if type(enabled) is not bool:
            raise ValueError("自主交易设置无效，请在模拟持仓页重新设置")
        return enabled

    def set_enabled(self, enabled: bool) -> bool:
        if type(enabled) is not bool:
            raise ValueError("enabled 必须为布尔值")
        with portfolio_transaction(self.ledger_path):
            atomic_write(self.path, json.dumps({"enabled": enabled}) + "\n")
        return enabled


def require_single_account(data_dir: Path, account: AccountKind, *, initialize: bool = True):
    matches = [a for a in AccountStore(data_dir / "accounts.json", initialize=initialize).list() if a.kind == account]
    if len(matches) != 1:
        raise ValueError(f"账户类型 {account.value} 对应 {len(matches)} 个账户，无法确定持仓归属")
    return matches[0]


def buying_power(portfolio: PaperPortfolio, data_dir: Path, account: AccountKind) -> float:
    matched = require_single_account(data_dir, account)
    capital = matched.capital
    if not math.isfinite(capital) or capital < 0:
        raise ValueError(f"账户 {matched.name} 的总资金无效")
    return portfolio.cash_balance(account, capital)


def account_capital_weight_pct(market_value: float, capital: float | None) -> float | None:
    if capital is None or not math.isfinite(capital) or capital <= 0:
        return None
    return round(market_value / capital * 100, 2)


def account_balances(portfolio: PaperPortfolio, data_dir: Path) -> list[dict]:
    balances = []
    for account in AccountStore(data_dir / "accounts.json").list():
        item = {"id": account.id, "account": account.kind.value, "capital": account.capital}
        try:
            item["available_cash"] = buying_power(portfolio, data_dir, account.kind)
        except ValueError as exc:
            item.update(available_cash=None, cash_error=str(exc))
        balances.append(item)
    return balances
