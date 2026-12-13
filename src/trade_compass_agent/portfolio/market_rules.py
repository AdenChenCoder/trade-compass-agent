"""Auto-detect A-share market rules based on symbol code prefix."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Literal

from trade_compass_agent.data.providers import infer_instrument_kind
from trade_compass_agent.domain import InstrumentKind


@dataclass(frozen=True)
class MarketRules:
    board: str
    price_limit_pct: float
    min_lot: int
    is_t0: bool


def security_quantity_unit(symbol: str) -> Literal["股", "份"]:
    return "份" if infer_instrument_kind(symbol) == InstrumentKind.ETF else "股"


def price_decimals(symbol: str) -> int:
    """Price precision for the stocks and ETFs supported by the simulator."""
    return 3 if symbol.startswith(("159", "510", "511", "512", "513", "515", "516", "518", "56", "58")) else 2


def daily_price_limits(symbol: str, previous_close: float, price_limit_pct: float) -> tuple[float, float]:
    tick = Decimal(1).scaleb(-price_decimals(symbol))
    try:
        close = Decimal(str(previous_close))
        distance = close * Decimal(str(price_limit_pct))
        if 0 < distance < tick:
            distance = tick
        lower = (close - distance).quantize(tick, rounding=ROUND_HALF_UP)
        upper = (close + distance).quantize(tick, rounding=ROUND_HALF_UP)
        return float(max(tick, lower)), float(upper)
    except InvalidOperation as exc:
        raise ValueError("前收盘价或涨跌幅比例无效") from exc


def infer_market_rules(symbol: str) -> MarketRules:
    """Infer trading rules from symbol code prefix.

    Returns board name, price limit %, minimum lot size, and T+0 eligibility.
    """
    if not symbol or len(symbol) < 3:
        return MarketRules(board="主板", price_limit_pct=0.10, min_lot=100, is_t0=False)

    prefix3 = symbol[:3]
    prefix2 = symbol[:2]

    # STAR Market (科创板)
    if prefix3 in ("688", "689"):
        return MarketRules(board="科创板", price_limit_pct=0.20, min_lot=200, is_t0=False)

    # ChiNext (创业板)
    if prefix3 in ("300", "301"):
        return MarketRules(board="创业板", price_limit_pct=0.20, min_lot=100, is_t0=False)

    # BSE (北交所)
    if symbol[0] == "8" and len(symbol) == 6:
        return MarketRules(board="北交所", price_limit_pct=0.30, min_lot=100, is_t0=False)

    # Bond ETF (T+0)
    if prefix3 == "511":
        return MarketRules(board="债券ETF", price_limit_pct=0.10, min_lot=100, is_t0=True)

    # Cross-border ETF (T+0)
    if prefix3 == "513":
        return MarketRules(board="跨境ETF", price_limit_pct=0.10, min_lot=100, is_t0=True)

    # Gold ETF (T+0)
    if prefix3 == "518":
        return MarketRules(board="黄金ETF", price_limit_pct=0.10, min_lot=100, is_t0=True)

    # Currency ETF (T+0)
    if symbol in ("511880", "511990", "511660"):
        return MarketRules(board="货币ETF", price_limit_pct=0.10, min_lot=100, is_t0=True)

    # Other ETFs (T+1)
    if prefix3 in ("510", "512", "515", "516", "159", "560", "588"):
        return MarketRules(board="ETF", price_limit_pct=0.10, min_lot=100, is_t0=False)

    # Convertible bonds (T+0, 10 units)
    if prefix2 in ("11", "12"):
        return MarketRules(board="可转债", price_limit_pct=0.20, min_lot=10, is_t0=True)

    # Default: main board SH/SZ
    return MarketRules(board="主板", price_limit_pct=0.10, min_lot=100, is_t0=False)
