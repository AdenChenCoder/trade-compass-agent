"""Bound Order Cards and same-day Conditional Orders.

All order cards and conditional orders settle strictly within the same A-share
trading day (never carried overnight):
- short_stock: min(now + 1h of trading, current half-day close 11:30 or 15:00)
- mid_term / long_term / etf_rotation / mixed: today 15:00 close
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator, model_validator

from trade_compass_agent.bots.models import Contract
from trade_compass_agent.data.providers import ProviderError
from trade_compass_agent.domain import AccountKind
from trade_compass_agent.ops.trading_calendar import is_trading_day, prev_trading_day
from trade_compass_agent.portfolio.market_rules import daily_price_limits, infer_market_rules, price_decimals, security_quantity_unit
from trade_compass_agent.portfolio.trading_policy import AutonomousTradingStore, TradeRejected, require_single_account
from trade_compass_agent.runtime.market_stack import MarketStack

SHANGHAI = ZoneInfo("Asia/Shanghai")


def order_card_block_reason(data_dir: Path) -> str | None:
    try:
        enabled = AutonomousTradingStore(data_dir).read()
    except (ValueError, OSError):
        return "自主交易设置暂时无法读取。请在模拟持仓页重新保存设置。"
    if enabled:
        return "Agent 自主交易已开启。要生成待确认的订单，请先在模拟持仓页关闭自主交易。"
    return None


def order_caption(symbol: str, side: str, quantity: int) -> str:
    direction = "买入" if side == "buy" else "卖出"
    return f"{direction} {symbol} {quantity} {security_quantity_unit(symbol)}"


def display_order_title(title: str, order: dict) -> str:
    """Correct the earlier generated title in the read view without rewriting history."""
    symbol, side, quantity = order.get("symbol"), order.get("side"), order.get("quantity")
    if not isinstance(symbol, str) or side not in ("buy", "sell") or not isinstance(quantity, int):
        return title
    caption = order_caption(symbol, side, quantity)
    if not caption.endswith("份"):
        return title
    old_caption = caption.removesuffix("份") + "股"
    for suffix in (" · 订单卡片", "（已按你的修改更新）"):
        if title == old_caption + suffix:
            return caption + suffix
    return title


class OrderProposal(Contract):
    account: Literal["short_stock", "etf_rotation", "mid_term", "long_term", "mixed"] = "short_stock"
    symbol: str = Field(pattern=r"^[0-9]{6}$")
    name: str = Field(default="", max_length=80)
    side: Literal["buy", "sell"]
    quantity: int = Field(gt=0, le=100_000_000)
    price_min: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    price_max: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    expires_at: datetime | None = None
    rationale: str = Field(min_length=1, max_length=4000)
    risks: list[str] = Field(default_factory=list, max_length=20)
    evidence_refs: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("rationale")
    @classmethod
    def _nonblank_rationale(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("订单理由不能为空白")
        return value.strip()

    @model_validator(mode="after")
    def _check_band(self):
        if (self.price_min is None) != (self.price_max is None):
            raise ValueError("自定义价格区间须同时给出下限和上限")
        if self.price_min is not None and self.price_max is not None and self.price_min > self.price_max:
            raise ValueError("价格区间下限不能高于上限")
        return self


class OrderCardPayload(Contract):
    schema_version: Literal[1] = 1
    account: Literal["short_stock", "etf_rotation", "mid_term", "long_term", "mixed"]
    symbol: str = Field(pattern=r"^[0-9]{6}$")
    account_id: str = ""
    account_name: str = ""
    name: str = ""
    board: str = ""
    side: Literal["buy", "sell"]
    quantity: int = Field(gt=0)
    price_min: float = Field(gt=0, allow_inf_nan=False)
    price_max: float = Field(gt=0, allow_inf_nan=False)
    reference_price: float = Field(gt=0, allow_inf_nan=False)
    reference_price_source: str = Field(min_length=1, max_length=80)
    reference_price_as_of: str = Field(min_length=1, max_length=80)
    previous_close: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    expires_at: str = Field(min_length=1, max_length=80)
    rationale: str = Field(min_length=1, max_length=4000)
    risks: list[str] = Field(default_factory=list, max_length=20)
    evidence_refs: list[str] = Field(default_factory=list, max_length=20)
    bot_id: str
    work_id: str | None = None
    supersedes_attention_id: str | None = None


@dataclass(frozen=True)
class PreparedOrder:
    """One worker's market read, never a tool argument or a saved authorization."""

    run_id: str
    draft_json: str
    payload_json: str


def default_order_expiry(account_kind: str, now_utc: datetime | None = None) -> datetime:
    """Compute same-day expiry in UTC according to account type; reject after close / holidays."""
    current = (now_utc or datetime.now(timezone.utc)).astimezone(SHANGHAI)
    if not is_trading_day(current.date()):
        raise ValueError("当前不是 A 股交易日，无法签发当日订单卡片")
    close_today = current.replace(hour=15, minute=0, second=0, microsecond=0)
    if current >= close_today:
        raise ValueError("今日 A 股已收盘（15:00），无法签发当日订单卡片")

    if account_kind == AccountKind.SHORT_STOCK.value:
        morning_open = current.replace(hour=9, minute=30, second=0, microsecond=0)
        morning_close = current.replace(hour=11, minute=30, second=0, microsecond=0)
        afternoon_open = current.replace(hour=13, minute=0, second=0, microsecond=0)
        if current < morning_open:
            target = morning_open + timedelta(hours=1)
        elif current < morning_close:
            target = min(current + timedelta(hours=1), morning_close)
        elif current < afternoon_open:
            target = afternoon_open + timedelta(hours=1)
        else:
            target = min(current + timedelta(hours=1), close_today)
        return target.astimezone(timezone.utc)

    return close_today.astimezone(timezone.utc)


def validate_same_day_expiry(expires_at: datetime, now_utc: datetime | None = None) -> datetime:
    """Ensure any explicit/user-edited expiry is timezone-aware, in the future, and <= today 15:00."""
    if expires_at.tzinfo is None:
        raise ValueError("订单卡片截止时间必须包含时区")
    current = (now_utc or datetime.now(timezone.utc)).astimezone(SHANGHAI)
    local_exp = expires_at.astimezone(SHANGHAI)
    if not is_trading_day(current.date()):
        raise ValueError("当前不是 A 股交易日，无法设置当日订单有效期")
    if local_exp.date() != current.date():
        raise ValueError("订单卡片与待成交条件单不支持跨交易日，有效期须在当日 15:00 收盘前")
    close_today = current.replace(hour=15, minute=0, second=0, microsecond=0)
    if local_exp > close_today:
        raise ValueError("订单卡片截止时间不能晚于当日 15:00 收盘")
    if local_exp <= current:
        raise ValueError("订单卡片截止时间已过，请重新生成或选择未来时间")
    return local_exp.astimezone(timezone.utc)


def compute_price_band(
    *,
    symbol: str,
    reference_price: float,
    price_limit_pct: float,
    previous_close: float | None = None,
    bars_1d: list | None = None,
) -> tuple[float, float]:
    """Compute a two-sided execution band [price_min, price_max] clamped inside daily price limits."""
    decimals = price_decimals(symbol)
    half_pct = 0.015
    if bars_1d:
        amps = [
            (float(b.high) - float(b.low)) / float(b.close)
            for b in bars_1d[-10:]
            if getattr(b, "close", 0) > 0 and getattr(b, "high", 0) >= getattr(b, "low", 0) > 0
        ]
        if amps:
            half_pct = max(0.01, min(0.03, 0.35 * (sum(amps) / len(amps))))
    low = round(reference_price * (1.0 - half_pct), decimals)
    high = round(reference_price * (1.0 + half_pct), decimals)
    if previous_close and previous_close > 0:
        down_limit, up_limit = daily_price_limits(symbol, previous_close, price_limit_pct)
        low = max(low, down_limit)
        high = min(high, up_limit)
    low = max(round(10 ** (-decimals), decimals), low)
    if low > high:
        raise ValueError("参考行情的建议区间与当日可用价格范围没有交集，请核对行情后重新拟单")
    return low, high


def _reference_quote(stack: MarketStack, symbol: str) -> tuple[float, str, str, float | None, list]:
    """Obtain a non-sample reference price (live 1m if available, else dated prior close) + 1d bars."""
    from trade_compass_agent.runtime.tools.portfolio import _latest_execution_price

    try:
        raw_daily = stack.provider.get_bars(symbol, timeframe="1d", limit=15) or []
    except (OSError, ProviderError, ValueError):
        raw_daily = []
    if getattr(stack.provider, "name", None) in {"sample", "synthetic"} or getattr(
        stack.provider, "last_resolved_provider", None,
    ) in {"sample", "synthetic"}:
        raw_daily = []
    bars_1d = sorted(
        (bar for bar in raw_daily if bar.symbol == symbol and bar.source not in {"sample", "synthetic"}
         and math.isfinite(bar.close) and bar.close > 0),
        key=lambda bar: bar.timestamp,
    )
    prior_day = prev_trading_day(datetime.now(SHANGHAI).date())
    prior = next((bar for bar in reversed(bars_1d) if bar.timestamp.date() == prior_day), None)
    prev_close = float(prior.close) if prior else None
    try:
        price, stamp = _latest_execution_price(stack, symbol)
        stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=SHANGHAI)
        source = getattr(stack.provider, "last_resolved_provider", None) or getattr(stack.provider, "name", None)
        return price, source or "市场分钟线", stamp.isoformat(), prev_close, bars_1d
    except (OSError, ProviderError, ValueError):
        if prior is not None:
            return float(prior.close), prior.source or "前交易日收盘", prior_day.isoformat(), prev_close, bars_1d
    raise ValueError(f"无法获取 {symbol} 的有效非样例参考行情")


def validate_order_quantity(stack, proposal, matched_account=None):
    acct = AccountKind(proposal.account)
    rules = infer_market_rules(proposal.symbol)
    unit = security_quantity_unit(proposal.symbol)
    from trade_compass_agent.runtime.tools.portfolio import _get_portfolio

    if proposal.side == "buy":
        if proposal.quantity < rules.min_lot or (
            rules.board not in ("科创板", "北交所") and proposal.quantity % rules.min_lot
        ):
            raise ValueError(f"买入数量须符合 {rules.board} 最小交易单位（{rules.min_lot} {unit}）")
    else:
        if matched_account is None:
            matched_account = require_single_account(stack.config.data_dir, acct)
        held_qty = _get_portfolio(stack)._position_qty(proposal.symbol, acct)
        if proposal.quantity > held_qty:
            raise ValueError(f"卖出数量超过账户 {matched_account.name} 当前持仓（{held_qty} {unit}）")
        if rules.board not in ("科创板", "北交所") and proposal.quantity % rules.min_lot and proposal.quantity != held_qty:
            raise ValueError("零股卖出须一次性卖出该标的剩余全部持仓")


def build_order_card_payload(
    stack: MarketStack,
    proposal: OrderProposal,
    *,
    bot_id: str,
    work_id: str | None = None,
    now_utc: datetime | None = None,
) -> OrderCardPayload:
    acct = AccountKind(proposal.account)
    matched_account = require_single_account(stack.config.data_dir, acct)
    rules = infer_market_rules(proposal.symbol)
    validate_order_quantity(stack, proposal, matched_account)

    ref_price, ref_source, ref_as_of, prev_close, bars_1d = _reference_quote(stack, proposal.symbol)
    decimals = price_decimals(proposal.symbol)
    prev_close = round(prev_close, decimals) if prev_close else None
    if proposal.price_min is not None and proposal.price_max is not None:
        p_min, p_max = round(proposal.price_min, decimals), round(proposal.price_max, decimals)
        if prev_close and prev_close > 0:
            down_limit, up_limit = daily_price_limits(proposal.symbol, prev_close, rules.price_limit_pct)
            if p_min < down_limit - 1e-9 or p_max > up_limit + 1e-9:
                raise ValueError(f"价格区间超出当日涨跌停范围 [{down_limit}, {up_limit}]")
    else:
        p_min, p_max = compute_price_band(
            symbol=proposal.symbol,
            reference_price=ref_price,
            price_limit_pct=rules.price_limit_pct,
            previous_close=prev_close,
            bars_1d=bars_1d,
        )

    name = ""
    read_instrument = getattr(stack.provider, "get_instrument", None)
    if read_instrument is not None:
        try:
            instrument = read_instrument(proposal.symbol)
            if instrument.symbol == proposal.symbol:
                name = instrument.name
        except (OSError, ProviderError, ValueError):
            pass

    expiry_dt = (
        validate_same_day_expiry(proposal.expires_at, now_utc=now_utc)
        if proposal.expires_at is not None
        else default_order_expiry(acct.value, now_utc=now_utc)
    )
    return OrderCardPayload(
        account=proposal.account,
        account_id=matched_account.id,
        account_name=matched_account.name,
        symbol=proposal.symbol,
        name=name,
        board=rules.board,
        side=proposal.side,
        quantity=proposal.quantity,
        price_min=p_min,
        price_max=p_max,
        reference_price=round(ref_price, decimals),
        reference_price_source=ref_source,
        reference_price_as_of=ref_as_of,
        previous_close=prev_close,
        expires_at=expiry_dt.isoformat(),
        rationale=proposal.rationale,
        risks=proposal.risks,
        evidence_refs=proposal.evidence_refs,
        bot_id=bot_id,
        work_id=work_id,
    )


def live_quote_status(stack: MarketStack, card: OrderCardPayload) -> dict[str, Any]:
    """Read-only live price check used when opening a card in Web or Mobile PWA."""
    from trade_compass_agent.runtime.tools.portfolio import read_execution_quote

    try:
        price, as_of, _ = read_execution_quote(stack, card.symbol)
        in_band = card.price_min <= price <= card.price_max
        return {
            "available": True,
            "market_open": True,
            "current_price": price,
            "price_as_of": (as_of if as_of.tzinfo else as_of.replace(tzinfo=SHANGHAI)).isoformat(),
            "in_band": in_band,
            "status_text": (
                f"当前价 {price} 在区间 [{card.price_min}, {card.price_max}] 内，同意时将重新取价并校验成交条件"
                if in_band
                else f"当前价 {price} 在区间 [{card.price_min}, {card.price_max}] 外，同意后将等待价格进入区间"
            ),
        }
    except TradeRejected as exc:
        code = exc.payload.get("code", "")
        return {
            "available": False,
            "market_open": code != "market_closed",
            "current_price": None,
            "price_as_of": None,
            "in_band": False,
            "code": code,
            **({"suspension": exc.payload["suspension"]} if code == "security_suspended" else {}),
            "status_text": (
                f"当前休市，同意后将在有效期内等待交易时段价格进入 [{card.price_min}, {card.price_max}]"
                if code == "market_closed"
                else "交易所记录显示该证券目前停牌" if code == "security_suspended" else str(exc)
            ),
        }
    except (OSError, ProviderError, ValueError):
        return {
            "available": False,
            "market_open": False,
            "current_price": None,
            "price_as_of": None,
            "in_band": False,
            "code": "quote_unavailable",
            "status_text": "暂无法读取实时价，请重试。",
        }


def execute_bound_order_card(
    stack: MarketStack,
    card: OrderCardPayload,
    *,
    trade_id: str,
    decision_id: str,
    execution_guard=None,
) -> dict[str, Any]:
    """Execute a verified bound order card through the authoritative paper-trade path."""
    from trade_compass_agent.runtime.tools.portfolio import _market_now, _validate_quote_time, tool_place_paper_trade

    def _bound_guard(actual: dict[str, Any]) -> None:
        if (
            actual["symbol"] != card.symbol
            or actual["side"] != card.side
            or int(actual["quantity"]) != card.quantity
            or actual["account"] != card.account
            or actual["price_source"] != "market_quote"
        ):
            raise TradeRejected("实际执行订单与绑定卡片要素不一致", "card_mismatch")
        price = float(actual["price"])
        if not (card.price_min - 1e-9 <= price <= card.price_max + 1e-9):
            raise TradeRejected(
                f"当前市场价 {price} 不在已批准区间 [{card.price_min}, {card.price_max}] 内",
                "outside_price_band",
                current_price=price,
                price_min=card.price_min,
                price_max=card.price_max,
            )

    def check_execution():
        matched = require_single_account(stack.config.data_dir, AccountKind(card.account))
        if not card.account_id or matched.id != card.account_id:
            raise TradeRejected("订单卡片所绑定的账户已变化，请重新拟单", "account_changed")
        if execution_guard is not None:
            execution_guard()

    try:
        market_now = _market_now()
        _validate_quote_time(market_now, market_now)
        raw = tool_place_paper_trade(
            stack,
            symbol=card.symbol,
            side=card.side,
            quantity=card.quantity,
            account=card.account,
            price_source="market_quote",
            previous_close=card.previous_close,
            reason=f"[已同意的订单卡片] {card.rationale[:300]}",
            trade_id=trade_id,
            decision_id=decision_id,
            _autonomous=False,
            _user_authorization_guard=_bound_guard,
            _execution_guard=check_execution,
        )
    except TradeRejected as exc:
        return exc.payload
    return json.loads(raw)
