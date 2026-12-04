"""Portfolio management tools — analyze, trade, and monitor positions."""

from __future__ import annotations

import json
import logging
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime, time
import math
from pathlib import Path
import threading
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from trade_compass_agent.domain import AccountKind, PaperTrade
from trade_compass_agent.evaluation.signal_store import latest_signals_by_symbol
from trade_compass_agent.llm.providers import check_execution_active
from trade_compass_agent.portfolio import JsonPaperPortfolio
from trade_compass_agent.portfolio.accounts import AccountStore
from trade_compass_agent.portfolio.lot_sizing import (
    pnl_exit_review_candidate,
    suggest_rebalance_for_pnl,
)
from trade_compass_agent.portfolio.market_rules import infer_market_rules
from trade_compass_agent.portfolio.simulator import PaperPortfolio, execution_timestamp
from trade_compass_agent.portfolio.trading_policy import (
    AutonomousTradingStore,
    TradeRejected,
    account_balances,
    buying_power,
    require_single_account,
)
from trade_compass_agent.runtime.market_stack import MarketStack

logger = logging.getLogger(__name__)
_journal_read: ContextVar[tuple[date, bool] | None] = ContextVar("journal_read", default=None)


def is_historical_journal(day: date, timezone: str) -> bool:
    return day < datetime.now(ZoneInfo(timezone)).date()


@contextmanager
def journal_ledger_read(day: date, *, ledger_only: bool = True):
    """Carry the reporting cutoff through every portfolio read in the journal turn."""
    token = _journal_read.set((day, ledger_only))
    try:
        yield
    finally:
        _journal_read.reset(token)

_EXECUTION_PRICE_SOURCES = {
    "market_quote",
    "broker_fill",
    "user_confirmed",
    "provided_execution",
    "external_import",
}
_REVOKED_LOCK = threading.Lock()
_REVOKED_TRADE_IDS: OrderedDict[str, None] = OrderedDict()
_MAX_REVOKED_IDS = 1024


def _mark_trade_revoked(trade_id: str) -> None:
    with _REVOKED_LOCK:
        _REVOKED_TRADE_IDS[trade_id] = None
        while len(_REVOKED_TRADE_IDS) > _MAX_REVOKED_IDS:
            _REVOKED_TRADE_IDS.popitem(last=False)


def _is_trade_revoked(trade_id: str) -> bool:
    with _REVOKED_LOCK:
        return trade_id in _REVOKED_TRADE_IDS


def _invalid_order_response(message: str) -> str:
    return json.dumps(
        {
            "error": message,
            "trade_rejected": True,
            "error_type": "invalid_arguments",
            "execution_started": False,
        },
        ensure_ascii=False,
    )


def revoke_and_reconcile_paper_trade(
    data_dir: Path,
    costs: Any,
    trade_id: str | None,
    *,
    memory_dir: Path | None = None,
    sync_projections: bool = True,
    blocking: bool = True,
) -> str | None:
    """Revoke an interrupted order's permit and look up its original ledger ID."""
    if not trade_id:
        return None
    from trade_compass_agent.portfolio.trading_policy import portfolio_transaction

    ledger_path = data_dir / "paper_trades.jsonl"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    _mark_trade_revoked(trade_id)
    try:
        with portfolio_transaction(ledger_path, blocking=blocking):
            portfolio = JsonPaperPortfolio(ledger_path, costs=costs)
            index = next((i for i, trade in enumerate(portfolio.trades) if trade.trade_id == trade_id), None)
            if index is None:
                return None
            matched = portfolio.trades[index]
            at_execution = PaperPortfolio(portfolio.costs)
            at_execution.trades = portfolio.trades[:index + 1]
            acct_str = matched.account.value if hasattr(matched.account, "value") else str(matched.account)
            held = next((p for p in at_execution.positions() if p.symbol == matched.symbol and p.account == acct_str), None)
            if matched.side == "sell":
                position_after = {"quantity": held.quantity if held else 0, "closed": held is None}
            else:
                position_after = {
                    "quantity": held.quantity if held else 0,
                    "avg_cost": round(held.avg_cost, 3) if held else 0,
                }
            settlement = {}
            if matched.side == "sell":
                closed = [row for row in at_execution.realized_trades() if row.exit_trade_id == trade_id]
                settlement = {
                    "realized_pnl": round(sum(row.pnl for row in closed), 2),
                    "realized_pnl_basis": "fifo_after_entry_and_exit_fees",
                }
            signal_fields = {"signal_id": matched.signal_id} if matched.signal_id else {}
            receipt = json.dumps(
                {
                    "status": "executed",
                    "symbol": matched.symbol,
                    "side": matched.side,
                    "quantity": matched.quantity,
                    "price": matched.price,
                    "fee": portfolio.estimate_fee(matched),
                    "account": acct_str,
                    "reason": matched.reason,
                    "trade_id": matched.trade_id,
                    "decision_id": matched.decision_id,
                    **signal_fields,
                    "timestamp": matched.timestamp.isoformat(),
                    "price_source": matched.price_source,
                    "price_as_of": matched.price_as_of.isoformat() if matched.price_as_of else None,
                    "requested_price": matched.requested_price,
                    "position_after": position_after,
                    **settlement,
                },
                ensure_ascii=False,
            )
        if not sync_projections:
            return receipt
        try:
            _update_signal_tracker(data_dir, portfolio)
        except Exception:
            pass
        if memory_dir is not None:
            try:
                _sync_decision_journal(data_dir, memory_dir, costs, matched)
            except Exception:
                pass
        return receipt
    except BlockingIOError:
        return None
    except Exception as exc:
        logger.warning("Could not reconcile interrupted paper trade %s: %s", trade_id, exc)
        return None


def _get_portfolio(stack: MarketStack) -> JsonPaperPortfolio:
    return JsonPaperPortfolio(
        stack.config.data_dir / "paper_trades.jsonl",
        costs=stack.config.trading_costs,
    )


def _fetch_exit_review_market_context(symbols: list[str]) -> dict[str, Any]:
    """Optional sector/main-force context for exit_review positions."""
    try:
        from trade_compass_agent.data.fund_flow import FundFlowProvider

        provider = FundFlowProvider()
        industry = provider.get_sector_flow("industry", limit=5)
        main = provider.get_stock_main_flow(limit=80)
        ctx: dict[str, Any] = {}
        if industry:
            ctx["industry_flow_top5"] = [
                {"name": s.sector_name, "pct": s.change_pct, "net_inflow_yi": s.net_inflow}
                for s in industry
            ]
        by_symbol = {s.symbol: s.main_net_inflow for s in main}
        sym_ctx = {sym: {"main_net_inflow_yi": by_symbol[sym]} for sym in symbols if sym in by_symbol}
        if sym_ctx:
            ctx["symbol_main_flow"] = sym_ctx
        return ctx
    except Exception as exc:
        logger.debug("exit_review market context unavailable: %s", exc)
        return {}


def tool_analyze_portfolio(stack: MarketStack, *, planning_reference_date: date | None = None) -> str:
    """Return comprehensive portfolio analysis: positions, P&L, and stats."""
    read_scope = _journal_read.get()
    journal_day, ledger_only = read_scope if read_scope else (None, False)
    timezone = stack.config.scheduler.timezone
    historical = journal_day is not None and is_historical_journal(journal_day, timezone)
    local_only = ledger_only or historical
    ledger_path = stack.config.data_dir / "paper_trades.jsonl"
    if read_scope and not ledger_path.is_file():
        return json.dumps({"error": "本地成交账本不可用，无法核实当日成交", "ledger_available": False},
                          ensure_ascii=False)
    try:
        portfolio = _get_portfolio(stack)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        if not read_scope:
            raise
        logger.warning("Journal ledger unavailable (%s)", type(exc).__name__)
        return json.dumps({"error": "本地成交账本不可用，无法核实当日成交", "ledger_available": False},
                          ensure_ascii=False)
    if journal_day is not None:
        portfolio.restrict_executions(journal_day, ZoneInfo(timezone))
    try:
        positions = (portfolio.positions() if planning_reference_date or local_only else
                     portfolio.positions_with_market_prices(provider=stack.provider))
        if positions and not isinstance(positions[0].market_value, (int, float)):
            raise TypeError("non-numeric position data")
    except Exception:
        positions = portfolio.positions()
    summaries = portfolio.account_summaries(positions)
    realized = portfolio.realized_trades()
    journal_facts = _journal_trade_facts(portfolio, realized, ZoneInfo(timezone), journal_day) if journal_day else {}
    references = {}
    if planning_reference_date:
        from trade_compass_agent.portfolio.planning import planning_close_references
        references = planning_close_references(stack.provider, [p.symbol for p in positions], planning_reference_date)

    stale_journal_accounts = {p.account.value for p in positions if read_scope and not p.price_is_fresh}
    position_data = []
    review_symbols: list[str] = []
    for p in positions:
        rules = infer_market_rules(p.symbol)
        pnl_pct = round((p.last_price / p.avg_cost - 1) * 100, 2) if p.avg_cost > 0 else 0
        is_min_lot = p.quantity <= rules.min_lot
        rebalance = suggest_rebalance_for_pnl(p.quantity, rules.min_lot, pnl_pct)
        exit_review = pnl_exit_review_candidate(pnl_pct)
        if exit_review and not planning_reference_date and not local_only:
            review_symbols.append(p.symbol)
        entry = {
            "symbol": p.symbol,
            "name": p.name,
            "account": p.account.value,
            "quantity": p.quantity,
            "min_lot": rules.min_lot,
            "is_min_lot": is_min_lot,
            "avg_cost": p.avg_cost,
            "last_price": p.last_price,
            "price_source": p.price_source,
            "price_is_fresh": p.price_is_fresh,
            "market_value": p.market_value,
            "unrealized_pnl": p.unrealized_pnl,
            "pnl_pct": pnl_pct,
        }
        if not p.price_is_fresh:
            if read_scope:
                for field in ("last_price", "price_source", "market_value", "unrealized_pnl", "pnl_pct"):
                    entry.pop(field)
                entry["price_warning"] = "当前行情、持仓市值与浮动盈亏未核实。"
            else:
                entry["price_warning"] = "未获取到实时/最新行情，last_price 来自最近成交或成本回退；不要据此判断成本价持平"
        if p.symbol in references:
            entry["planning_reference"] = references[p.symbol]
            entry["price_warning"] = "盘前参考价见 planning_reference（含日期）；last_price 和盈亏字段不代表实时估值，交易前须重新核验报价"
        if is_min_lot:
            entry["lot_note"] = f"持仓{p.quantity}股=最小手数，无法部分减仓，只能全部卖出或继续持有"
        if rebalance and not planning_reference_date and not local_only:
            entry["rebalance_hint"] = rebalance
        if exit_review and not planning_reference_date and not local_only:
            entry["exit_review"] = exit_review
            entry["exit_review_suggested"] = True
        position_data.append(entry)

    if review_symbols:
        market_ctx = _fetch_exit_review_market_context(review_symbols)
        if market_ctx:
            for entry in position_data:
                if not entry.get("exit_review_suggested"):
                    continue
                sym = entry["symbol"]
                sym_ctx: dict[str, Any] = {}
                if "industry_flow_top5" in market_ctx:
                    sym_ctx["industry_flow_top5"] = market_ctx["industry_flow_top5"]
                sym_flow = (market_ctx.get("symbol_main_flow") or {}).get(sym)
                if sym_flow:
                    sym_ctx["symbol_main_flow"] = sym_flow
                if sym_ctx:
                    entry["exit_review_context"] = sym_ctx

    summary_data = [
        {
            "account": s.account.value,
            "position_count": s.position_count,
            "market_value": s.market_value,
            "cost_basis": s.cost_basis,
            "unrealized_pnl": s.unrealized_pnl,
            "realized_pnl": s.realized_pnl,
            "fees": s.fees,
            "win_rate": s.win_rate,
            "payoff_ratio": s.payoff_ratio,
            "max_drawdown": s.max_drawdown,
        }
        for s in summaries
        if s.position_count > 0 or s.realized_pnl != 0
    ]
    for row in summary_data:
        if row["account"] in stale_journal_accounts:
            row["market_value"] = row["unrealized_pnl"] = None

    recent_closed = [
        {
            "symbol": r.symbol,
            "account": r.account.value,
            "quantity": r.quantity,
            "entry_trade_id": r.entry_trade_id,
            "exit_trade_id": r.exit_trade_id,
            "pnl": r.pnl,
            "fees": r.fees,
            "pnl_basis": "fifo_after_entry_and_exit_fees",
            "entry": r.entry_price,
            "exit": r.exit_price,
            "closed_at": r.closed_at.isoformat(),
        }
        for r in realized[-10:]
    ]

    if historical:
        return json.dumps({
            **_journal_ledger_facts(portfolio, journal_day, timezone),
            **journal_facts,
            "positions": [{key: row[key] for key in (
                "symbol", "name", "account", "quantity", "avg_cost", "price_is_fresh",
            )} for row in position_data],
            "recent_trades": portfolio.trade_history(limit=20),
            "recent_closed_trades": recent_closed,
            "total_trade_count": len(portfolio.trades),
            "trade_history_truncated": len(portfolio.trades) > 20,
            "total_positions": len(positions),
            "valuation_scope": "历史账本截至日记日期，历史行情估值和账户资金未核实",
        }, ensure_ascii=False)

    total_value = sum(p.market_value for p in positions)
    accounts = AccountStore(stack.config.data_dir / "accounts.json").list()
    total_capital = sum(
        account.capital
        for account in accounts
        if math.isfinite(account.capital) and account.capital > 0
    )
    accounts_by_kind = {
        kind: [account for account in accounts if account.kind == kind]
        for kind in AccountKind
    }
    concentration = []
    for p in positions:
        matching_accounts = accounts_by_kind[p.account]
        account_capital = None
        concentration_error = None
        if len(matching_accounts) != 1:
            concentration_error = (
                f"账户类型 {p.account.value} 对应 {len(matching_accounts)} 个账户，集中度不可计算"
            )
        elif not math.isfinite(matching_accounts[0].capital) or matching_accounts[0].capital <= 0:
            concentration_error = f"账户 {matching_accounts[0].name} 的额度无效，集中度不可计算"
        else:
            account_capital = matching_accounts[0].capital

        account_capital_pct = (
            round(p.market_value / account_capital * 100, 2)
            if account_capital is not None
            else None
        )
        item = {
            "symbol": p.symbol,
            "account": p.account.value,
            # Keep weight_pct for API compatibility, but give it the same explicit
            # account-capital meaning used by the risk-control consumer.
            "weight_pct": account_capital_pct,
            "account_capital_pct": account_capital_pct,
            "total_capital_pct": (
                round(p.market_value / total_capital * 100, 2) if total_capital > 0 else None
            ),
            "invested_mix_pct": (
                round(p.market_value / total_value * 100, 2) if total_value > 0 else None
            ),
        }
        if concentration_error:
            item["concentration_error"] = concentration_error
        concentration.append(item)

    concentration.sort(
        key=lambda item: item["account_capital_pct"]
        if item["account_capital_pct"] is not None
        else -math.inf,
        reverse=True,
    )
    concentration = concentration[:5]

    balances = account_balances(portfolio, stack.config.data_dir)
    total_available = round(sum(row["available_cash"] for row in balances), 4) if all(
        isinstance(row.get("available_cash"), (int, float)) and math.isfinite(row["available_cash"])
        for row in balances
    ) else None

    return json.dumps(
        {
            **_journal_ledger_facts(portfolio, journal_day, timezone),
            **({"valuation_scope": "仅用本地账本，当前行情估值未核实"} if ledger_only else {}),
            **journal_facts,
            "positions": position_data,
            "account_summaries": summary_data,
            "recent_closed_trades": recent_closed,
            "recent_trades": portfolio.trade_history(limit=20),
            "total_trade_count": len(portfolio.trades),
            "trade_history_truncated": len(portfolio.trades) > 20,
            "trades_as_of": _market_now().isoformat(),
            "trade_history_note": "total_trade_count 是完整本地账本的成交总数，不代表券商全部历史。recent_trades 是按成交时间倒序的最近20笔实际流水，数量和 trade_id 以此为准；recent_closed_trades 是 FIFO 分批结算，同一卖出可能对应多条，不代表多笔成交。更早成交可用 search_decisions 的 execution_trades 核对，未查询到不能推算或编造。",
            "total_market_value": None if stale_journal_accounts else round(total_value, 2),
            "total_account_capital": round(total_capital, 2),
            "total_available_cash": total_available,
            "total_positions": len(positions),
            "concentration_basis": "account_capital",
            "concentration_top5": None if stale_journal_accounts else concentration,
            "autonomous_trading_enabled": AutonomousTradingStore(stack.config.data_dir).read(),
            "account_balances": balances,
        },
        ensure_ascii=False,
    )


def _trade_day(trade: PaperTrade, zone: ZoneInfo) -> date:
    return execution_timestamp(trade.timestamp, trade.price_source, zone).date()


def _journal_trade_facts(portfolio: JsonPaperPortfolio, realized: list, zone: ZoneInfo, day: date) -> dict:
    """Project full-close/reopen pairs from fills in the same symbol and account."""
    quantities = {}
    exits = {}
    result = []
    facts = []
    settled = {}
    for row in realized:
        if row.exit_trade_id:
            settled.setdefault((row.symbol, row.account, row.exit_trade_id), []).append(row)

    for trade in sorted(portfolio.trades, key=lambda row: execution_timestamp(
            row.timestamp, row.price_source, zone).astimezone(UTC)):
        key = (trade.symbol, trade.account)
        before = quantities.get(key, 0)
        role = trade.side
        previous_exit_id = None
        if trade.side == "sell":
            quantities[key] = max(0, before - trade.quantity)
            if trade.quantity == before and trade.trade_id:
                exits[key] = trade
                role = "close"
        elif trade.side == "buy":
            quantities[key] = before + trade.quantity
            exit_trade = exits.pop(key, None) if before == 0 else None
            if exit_trade is not None and trade.trade_id:
                role = "reentry"
                previous_exit_id = exit_trade.trade_id
                lots = settled.get((*key, exit_trade.trade_id), [])
                cost = (round(sum(lot.entry_price * lot.quantity for lot in lots) / exit_trade.quantity, 3)
                        if sum(lot.quantity for lot in lots) == exit_trade.quantity else None)
                result.append({
                    "symbol": trade.symbol, "account": trade.account.value,
                    "sold_on": _trade_day(exit_trade, zone).isoformat(), "bought_on": _trade_day(trade, zone).isoformat(),
                    "exit_trade_id": exit_trade.trade_id, "entry_trade_id": trade.trade_id,
                    "exit_price": exit_trade.price, "entry_price": trade.price, "prior_cost": cost,
                })
        lots = settled.get((*key, trade.trade_id), []) if trade.side == "sell" else []
        fact = {"symbol": trade.symbol, "account": trade.account.value,
                "date": _trade_day(trade, zone).isoformat(), "side": trade.side, "role": role,
                "price": trade.price, "quantity": trade.quantity, "trade_id": trade.trade_id,
                "previous_exit_id": previous_exit_id}
        if lots and sum(lot.quantity for lot in lots) == trade.quantity:
            fact["realized_pnl"] = round(sum(lot.pnl for lot in lots), 4)
            fact["settlement_fees"] = round(sum(lot.fees for lot in lots), 4)
        facts.append(fact)
    pairs = result[-20:]
    endpoints = {(pair["symbol"], pair["account"], pair[key])
                 for pair in pairs for key in ("exit_trade_id", "entry_trade_id")}
    report_date = day.isoformat()
    return {"reentry_records": pairs, "journal_trade_facts": [
        row for index, row in enumerate(facts) if index >= len(facts) - 20 or row["date"] == report_date
        or (row["symbol"], row["account"], row["trade_id"]) in endpoints
    ]}


def _journal_ledger_facts(portfolio: JsonPaperPortfolio, day: date | None, timezone: str) -> dict:
    if day is None:
        return {}
    zone = ZoneInfo(timezone)
    trades = [
        trade for trade in portfolio.trades
        if _trade_day(trade, zone) == day
    ]
    return {
        "ledger_available": True,
        "ledger_date": day.isoformat(),
        "day_trade_count": len(trades),
    }


def tool_place_paper_trade(stack: MarketStack, **kwargs: Any) -> str:
    """Execute a validated paper trade."""
    portfolio = _get_portfolio(stack)

    symbol = str(kwargs.get("symbol") or "")
    side = str(kwargs.get("side") or "")
    quantity = int(kwargs.get("quantity") or 0)
    requested_price = float(kwargs.get("price") or 0)
    reason = str(kwargs.get("reason") or "")
    account = str(kwargs.get("account") or "short_stock")
    trade_id = str(kwargs.get("trade_id") or uuid4().hex[:16])
    record_decision = bool(kwargs.get("record_decision", True))
    decision_id = (
        str(kwargs.get("decision_id") or uuid4().hex[:8])
        if side == "buy" and record_decision
        else None
    )
    price_source = str(kwargs.get("price_source") or "provided_execution")
    autonomous = bool(kwargs.get("_autonomous", False))

    if price_source not in _EXECUTION_PRICE_SOURCES:
        return _invalid_order_response(f"无效价格来源: {price_source}")

    if not symbol or not side or quantity <= 0:
        return _invalid_order_response("缺少必要参数: symbol, side, quantity, price")

    price_as_of = None
    price = requested_price
    if price_source == "market_quote":
        try:
            price, price_as_of = _latest_execution_price(stack, symbol)
        except TradeRejected as exc:
            return json.dumps(exc.payload, ensure_ascii=False)
        except Exception as exc:
            return json.dumps(
                {"error": f"无法获取 {symbol} 的市场成交价: {exc}", "trade_rejected": True},
                ensure_ascii=False,
            )
    elif price <= 0:
        return _invalid_order_response("缺少必要参数: price")

    if side not in ("buy", "sell"):
        return _invalid_order_response("side 必须为 'buy' 或 'sell'")

    try:
        acct = AccountKind(account)
    except ValueError:
        return _invalid_order_response(
            f"无效账户类型: {account}, 可选: {[a.value for a in AccountKind]}"
        )

    rules = infer_market_rules(symbol)
    previous_close = kwargs.get("previous_close")
    is_st = bool(kwargs.get("is_st", False))
    suspended = bool(kwargs.get("suspended", False))
    is_t0 = kwargs.get("is_t0")
    if is_t0 is None or price_source == "market_quote":
        is_t0 = rules.is_t0
    price_limit_pct = kwargs.get("price_limit_pct")
    if price_limit_pct is None or price_source == "market_quote":
        price_limit_pct = rules.price_limit_pct

    from trade_compass_agent.evaluation.signal_execution import resolve_signal_reference
    try:
        signal_ref = resolve_signal_reference(stack.config.data_dir, kwargs.get("signal_id"), symbol, acct.value)
    except ValueError as exc:
        return json.dumps({"error": str(exc), "trade_rejected": True}, ensure_ascii=False)

    auto_signal = None
    trade_ts = _market_now() if price_source == "market_quote" else datetime.now()
    if side == "buy" and autonomous and record_decision and not signal_ref:
        from trade_compass_agent.domain.signals import SignalRating, TradingSignal

        raw_skills = [str(s) for s in (kwargs.get("_loaded_skills") or []) if str(s).strip()]
        analytical_skills = [s for s in raw_skills if s != "autonomous-paper-trading"]
        effective_skills = analytical_skills or raw_skills
        auto_signal = TradingSignal(
            account=acct,
            symbol=symbol,
            rating=SignalRating.BUY,
            confidence=0.7,
            entry_price=price,
            reasoning=reason or f"{symbol} 自主模拟买入 {quantity}股",
            source_specialist="autonomous_paper_trade",
            source_tools=["place_paper_trade"],
            source_skills=effective_skills,
            timestamp=trade_ts.isoformat(),
        )
        signal_ref = {
            "signal_id": auto_signal.signal_id,
            "source_skills": tuple(auto_signal.source_skills),
        }

    trade = PaperTrade(
        **signal_ref,
        execution_signal=auto_signal.model_dump(mode="json") if auto_signal is not None else None,
        symbol=symbol,
        account=acct,
        side=side,
        quantity=quantity,
        price=price,
        timestamp=trade_ts,
        reason=reason,
        trade_id=trade_id,
        decision_id=decision_id,
        price_source=price_source,
        price_as_of=price_as_of,
        requested_price=requested_price if requested_price > 0 else None,
        previous_close=float(previous_close) if previous_close is not None else None,
        suspended=suspended,
        is_st=is_st,
        is_t0=bool(is_t0),
        price_limit_pct=float(price_limit_pct),
    )

    ok, msg = portfolio.validate_trade(trade)
    if not ok:
        return json.dumps({"error": msg, "trade_rejected": True}, ensure_ascii=False)

    user_authorization = kwargs.get("_user_authorization_guard")
    if user_authorization is not None:
        # Judge the actual execution price, not a model's requested price that a
        # market quote replaced. Freshness is checked again inside the commit.
        user_authorization({"symbol": symbol, "side": side, "quantity": quantity,
                            "price": price, "price_source": price_source, "account": acct.value})
    fee = portfolio.estimate_fee(trade)
    execution_guard = kwargs.get("_execution_guard")

    def check_order_active():
        check_execution_active()
        if _is_trade_revoked(trade_id):
            raise TradeRejected("工具执行已超时中止，本次订单未提交", "execution_timed_out_before_commit")
        if execution_guard is not None:
            execution_guard()
        if price_source == "market_quote":
            _validate_quote_time(price_as_of, _market_now())

    def validate_execution(current_portfolio):
        if any(previous.trade_id == trade_id for previous in current_portfolio.trades):
            raise TradeRejected("原成交编号已存在，请核对已保存回执。", "trade_already_recorded", trade_id=trade_id)
        check_order_active()
        require_single_account(stack.config.data_dir, acct)
        if autonomous and not AutonomousTradingStore(stack.config.data_dir).read():
            raise TradeRejected("自主交易已关闭，本次交易未成交", "autonomous_trading_disabled")
        if price_source == "market_quote":
            if side == "buy":
                if quantity < rules.min_lot or (
                    rules.board not in ("科创板", "北交所") and quantity % rules.min_lot
                ):
                    raise TradeRejected("买入数量不符合该标的最小交易单位", "invalid_lot_size")
                available = buying_power(current_portfolio, stack.config.data_dir, acct)
                required = round(price * quantity + fee, 4)
                if required > available + 0.000001:
                    raise TradeRejected(
                        f"可用资金不足：需要 {required:.2f}，可用 {available:.2f}",
                        "insufficient_funds", available_cash=available, required_cash=required,
                    )
            elif rules.board not in ("科创板", "北交所") and quantity % rules.min_lot:
                if quantity != current_portfolio._position_qty(symbol, acct):
                    raise TradeRejected("零股卖出须一次性卖出该标的剩余持仓", "invalid_lot_size")
        if before_trade_commit := kwargs.get("_before_trade_commit"):
            before_trade_commit(trade)

    try:
        portfolio.record(trade, before_record=validate_execution, check_active=check_order_active)
    except TradeRejected as exc:
        return json.dumps(exc.payload, ensure_ascii=False)
    except ValueError as exc:
        return json.dumps({"error": str(exc), "trade_rejected": True}, ensure_ascii=False)

    # Publish recoverable signal records only after the authoritative fill is committed.
    try:
        _update_signal_tracker(stack.config.data_dir, portfolio)
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        logger.warning("Trade %s executed but signal synchronization failed: %s", trade_id, exc)

    try:
        _sync_decision_journal(
            stack.config.data_dir,
            stack.config.memory_dir,
            stack.config.trading_costs,
            trade,
        )
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        logger.warning("Trade %s executed but decision journal sync failed: %s", trade_id, exc)

    held = next((p for p in portfolio.positions() if p.symbol == symbol and p.account == account), None)
    if side == "sell":
        position_after = {"quantity": held.quantity if held else 0, "closed": held is None}
    else:
        position_after = {"quantity": held.quantity if held else 0, "avg_cost": round(held.avg_cost, 3) if held else 0}

    settlement = {}
    if side == "sell":
        closed = [row for row in portfolio.realized_trades() if row.exit_trade_id == trade_id]
        settlement = {
            "realized_pnl": round(sum(row.pnl for row in closed), 2),
            "realized_pnl_basis": "fifo_after_entry_and_exit_fees",
        }

    return json.dumps(
        {
            "status": "executed",
            "symbol": symbol,
            "side": side,
            "quantity": quantity,
            "price": price,
            "fee": fee,
            "account": account,
            "reason": reason,
            "trade_id": trade_id,
            "decision_id": decision_id,
            **signal_ref,
            "timestamp": trade.timestamp.isoformat(),
            "price_source": price_source,
            "price_as_of": price_as_of.isoformat() if price_as_of else None,
            "requested_price": requested_price if requested_price > 0 else None,
            "position_after": position_after,
            **settlement,
        },
        ensure_ascii=False,
    )


def tool_check_exit_signals(stack: MarketStack) -> str:
    """Check each held position for potential exit signals."""
    portfolio = _get_portfolio(stack)
    positions = portfolio.positions()
    if not positions:
        return json.dumps({"alerts": [], "message": "无持仓"}, ensure_ascii=False)

    signal_map = latest_signals_by_symbol(stack.config.data_dir)

    alerts: list[dict[str, Any]] = []
    for pos in positions:
        symbol = pos.symbol
        reasons: list[str] = []

        signal = signal_map.get(symbol)
        if signal:
            if signal.get("stop_loss") and pos.last_price <= signal["stop_loss"]:
                reasons.append(f"触发止损: 当前价{pos.last_price} <= 止损价{signal['stop_loss']}")
            if signal.get("target_price") and pos.last_price >= signal["target_price"]:
                reasons.append(f"到达目标: 当前价{pos.last_price} >= 目标价{signal['target_price']}")

        if pos.avg_cost > 0:
            drawdown_pct = (pos.last_price / pos.avg_cost - 1) * 100
            if drawdown_pct <= -8.0:
                reasons.append(f"亏损过大: {drawdown_pct:.1f}% 从成本")

        if reasons:
            rules = infer_market_rules(symbol)
            is_min_lot = pos.quantity <= rules.min_lot
            alerts.append({
                "symbol": symbol,
                "quantity": pos.quantity,
                "min_lot": rules.min_lot,
                "is_min_lot": is_min_lot,
                "avg_cost": pos.avg_cost,
                "last_price": pos.last_price,
                "unrealized_pnl": pos.unrealized_pnl,
                "exit_reasons": reasons,
                "suggested_action": "sell_all" if is_min_lot else "reduce_or_sell",
                "note": f"持仓={pos.quantity}股=最小手数，只能全卖或不卖" if is_min_lot else None,
            })

    return json.dumps(
        {
            "alerts": alerts,
            "total_positions": len(positions),
            "positions_with_alerts": len(alerts),
        },
        ensure_ascii=False,
    )


def _update_signal_tracker(data_dir: Path, portfolio: JsonPaperPortfolio) -> None:
    """Rebuild explicitly linked outcomes after a committed ledger mutation."""
    from trade_compass_agent.evaluation.signal_execution import reconcile_signal_executions
    reconcile_signal_executions(data_dir, portfolio)


def tool_batch_paper_trades(stack: MarketStack, **kwargs: Any) -> str:
    """Execute multiple paper trades in one call for bulk position sync."""
    portfolio = _get_portfolio(stack)
    trades_data = kwargs.get("trades", [])
    if not trades_data:
        return json.dumps({"error": "trades 列表不能为空"}, ensure_ascii=False)

    results: list[dict] = []
    for item in trades_data:
        symbol = str(item.get("symbol") or "")
        side = str(item.get("side") or "buy")
        quantity = int(item.get("quantity") or 0)
        price = float(item.get("price") or 0)
        reason = str(item.get("reason") or "批量录入")
        account = str(item.get("account") or "short_stock")
        trade_id = str(item.get("trade_id") or uuid4().hex[:16])
        record_decision = bool(item.get("record_decision", False))
        decision_id = (
            str(item.get("decision_id") or uuid4().hex[:8])
            if side == "buy" and record_decision
            else None
        )
        price_source = str(item.get("price_source") or "external_import")

        if not symbol or quantity <= 0 or price <= 0:
            results.append({"symbol": symbol, "status": "skipped", "error": "参数不完整"})
            continue

        if price_source not in _EXECUTION_PRICE_SOURCES - {"market_quote"}:
            results.append({"symbol": symbol, "status": "skipped", "error": f"无效价格来源: {price_source}"})
            continue

        try:
            acct = AccountKind(account)
        except ValueError:
            results.append({"symbol": symbol, "status": "skipped", "error": f"无效账户: {account}"})
            continue

        rules = infer_market_rules(symbol)
        is_t0 = item.get("is_t0")
        if is_t0 is None:
            is_t0 = rules.is_t0
        price_limit_pct = item.get("price_limit_pct")
        if price_limit_pct is None:
            price_limit_pct = rules.price_limit_pct
        previous_close = item.get("previous_close")

        trade = PaperTrade(
            symbol=symbol,
            account=acct,
            side=side,
            quantity=quantity,
            price=price,
            timestamp=datetime.now(),
            reason=reason,
            trade_id=trade_id,
            decision_id=decision_id,
            price_source=price_source,
            requested_price=price,
            previous_close=float(previous_close) if previous_close is not None else None,
            suspended=bool(item.get("suspended", False)),
            is_st=bool(item.get("is_st", False)),
            is_t0=bool(is_t0),
            price_limit_pct=float(price_limit_pct),
        )

        ok, msg = portfolio.validate_trade(trade)
        if not ok:
            results.append({"symbol": symbol, "status": "rejected", "error": msg})
            continue

        def validate_import(_portfolio):
            check_execution_active()
            require_single_account(stack.config.data_dir, acct)

        try:
            portfolio.record(
                trade,
                before_record=validate_import,
                check_active=check_execution_active,
            )
        except ValueError as exc:
            results.append({"symbol": symbol, "status": "rejected", "error": str(exc)})
            continue
        _sync_decision_journal(
            stack.config.data_dir,
            stack.config.memory_dir,
            stack.config.trading_costs,
            trade,
        )
        results.append({
            "symbol": symbol,
            "status": "executed",
            "account": account,
            "timestamp": trade.timestamp.isoformat(),
            "side": side,
            "quantity": quantity,
            "price": price,
            "trade_id": trade_id,
            "decision_id": decision_id,
            "price_source": price_source,
        })

    executed = sum(1 for r in results if r["status"] == "executed")
    if executed:
        try:
            from trade_compass_agent.evaluation.signal_execution import reconcile_signal_executions
            reconcile_signal_executions(stack.config.data_dir, portfolio)
        except Exception as exc:
            logger.warning("Imported trades executed but signal synchronization failed: %s", exc)
    return json.dumps(
        {"total": len(trades_data), "executed": executed, "results": results},
        ensure_ascii=False,
    )


def _sync_decision_journal(
    data_dir: Path,
    memory_dir: Path,
    trading_costs: Any,
    trade: PaperTrade,
) -> None:
    """Rebuild decision outcomes from the persisted ledger and update the instrument page."""
    try:
        from trade_compass_agent.memory.decision_reconciler import reconcile_decisions

        reconcile_decisions(data_dir, trading_costs)
    except Exception as exc:
        logger.warning("Decision journal reconciliation failed: %s", exc)

    try:
        from trade_compass_agent.memory.instrument_store import InstrumentStore

        inst_store = InstrumentStore(memory_dir)
        inst_store.append_trade(
            trade.symbol,
            trade.side,
            trade.quantity,
            trade.price,
            trade.reason,
        )
    except Exception as exc:
        logger.warning("Instrument page update failed: %s", exc)


def _latest_execution_price(stack: MarketStack, symbol: str) -> tuple[float, datetime]:
    bars = stack.provider.get_bars(symbol, timeframe="1m", limit=1)
    if not bars:
        raise ValueError("行情源未返回数据")
    latest = max(bars, key=lambda bar: bar.timestamp)
    sources = {latest.source, getattr(stack.provider, "name", None),
               getattr(stack.provider, "last_resolved_provider", None)}
    if sources.intersection({"sample", "synthetic"}):
        raise TradeRejected("样例或合成行情不能作为市场成交报价，本次模拟交易未成交", "sample_quote")
    price = float(latest.close)
    if not math.isfinite(price) or price <= 0:
        raise ValueError("行情价格无效")
    _validate_quote_time(latest.timestamp, _market_now())
    if not math.isfinite(float(latest.volume)) or latest.volume <= 0:
        raise TradeRejected("最新行情没有有效成交量，请重新获取行情后判断", "no_market_trades")
    return price, latest.timestamp


def _market_now() -> datetime:
    return datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)


def _validate_quote_time(timestamp: datetime, now: datetime) -> None:
    from trade_compass_agent.ops.trading_calendar import is_trading_day

    clock = now.time()
    if not is_trading_day(now.date()) or not (
        time(9, 30) <= clock <= time(11, 30) or time(13) <= clock <= time(15)
    ):
        raise TradeRejected("当前不在交易时段，本次模拟交易未成交", "market_closed")
    local_timestamp = (
        timestamp.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
        if timestamp.tzinfo is not None else timestamp
    )
    age = (now - local_timestamp).total_seconds()
    if not -60 <= age <= 120:
        raise TradeRejected(
            "行情已过期或时间无效，请重新获取有效市场行情后决定是否交易",
            "stale_quote", price_as_of=timestamp.isoformat(), quote_age_seconds=age,
        )
