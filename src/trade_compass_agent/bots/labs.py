"""Isolated experimental paper sandboxes ('bot_lab') created on-demand by Bots.

Each lab uses its own ledger under data_dir/bots/<bot_id>/labs/<lab_id>/trades.jsonl,
reusing PaperPortfolio's exact FIFO/fee/T+1/lot-size/market-quote rules without
touching user main accounts and without arbitrary position/order-count/drawdown caps.
"""
from __future__ import annotations

import math
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator

from trade_compass_agent.bots.models import Contract
from trade_compass_agent.bots.store import BotError, encode, now
from trade_compass_agent.data.providers import ProviderError
from trade_compass_agent.domain import AccountKind, PaperTrade
from trade_compass_agent.portfolio import JsonPaperPortfolio
from trade_compass_agent.portfolio.market_rules import infer_market_rules, security_quantity_unit
from trade_compass_agent.portfolio.trading_policy import TradeRejected
from trade_compass_agent.runtime.market_stack import MarketStack


class CreateLabInput(Contract):
    name: str = Field(min_length=1, max_length=100)
    hypothesis: str = Field(min_length=1, max_length=2000)
    initial_capital: float = Field(default=1_000_000.0, gt=0, le=1_000_000_000.0, allow_inf_nan=False)

    @field_validator("name", "hypothesis")
    @classmethod
    def _nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("实验仓名称与验证假设不能为空白")
        return value.strip()


class TradeLabInput(Contract):
    lab_id: str = Field(min_length=1, max_length=80)
    symbol: str = Field(pattern=r"^[0-9]{6}$")
    side: Literal["buy", "sell"]
    quantity: int = Field(gt=0, le=100_000_000)
    reason: str = Field(min_length=1, max_length=2000)

    @field_validator("reason")
    @classmethod
    def _nonblank_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("交易理由不能为空白")
        return value.strip()


class ReadLabInput(Contract):
    lab_id: str | None = Field(default=None, max_length=80)


def lab_ledger_path(data_dir: Path, bot_id: str, lab_id: str) -> Path:
    if not lab_id or not bot_id or any(
        len(value) != 32 or any(char not in "0123456789abcdef" for char in value)
        for value in (bot_id, lab_id)
    ):
        raise BotError("invalid_lab_path", "实验仓路径无效", 422)
    root = data_dir.resolve()
    target = root / "bots" / bot_id / "labs" / lab_id / "trades.jsonl"
    if target.resolve() != target:
        raise BotError("invalid_lab_path", "实验仓路径无效", 422)
    return target


def _check_lab_write(service, db, claim, *, operation_id=None):
    if not service._valid(db, claim):
        raise BotError("stale_run", "执行状态已失效")
    service.require_internal_authority(db, claim)
    if service.interrupted_lab_trades(db, claim.get("work"), exclude_operation=operation_id):
        raise BotError("lab_trade_review", "请先核对原实验仓流水。这项工作的恢复只读取记录。", 409)


def create_lab(service, claim: dict, args: dict) -> dict:
    req = CreateLabInput.model_validate(args)
    bot_id = claim["bot"]["id"]
    work_id = claim["work"]["id"] if claim.get("work") else None
    lab_id = uuid4().hex
    stamp = now()
    ledger = lab_ledger_path(service.data_dir, bot_id, lab_id)
    with service.connect(write=True) as db:
        _check_lab_write(service, db, claim)
        ledger.parent.mkdir(parents=True, exist_ok=True)
        db.execute(
            "INSERT INTO bot_labs(id,bot_id,work_id,name,hypothesis,initial_capital,state,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,'active',?,?)",
            (lab_id, bot_id, work_id, req.name, req.hypothesis, float(req.initial_capital), stamp, stamp),
        )
        receipt = {
            "status": "created",
            "lab_id": lab_id,
            "bot_id": bot_id,
            "work_id": work_id,
            "name": req.name,
            "hypothesis": req.hypothesis,
            "initial_capital": round(float(req.initial_capital), 2),
            "available_cash": round(float(req.initial_capital), 2),
            "created_at": stamp,
        }
        db.execute(
            "INSERT INTO bot_operations VALUES(?,?,?,?,?,?,?)",
            (uuid4().hex, claim["run_id"], "bot_create_lab", lab_id, "completed", encode(receipt), stamp),
        )
    return receipt


def _previous_close_from_provider(stack: MarketStack, symbol: str, today_sh) -> float | None:
    try:
        bars = stack.provider.get_bars(symbol, timeframe="1d", limit=5)
    except Exception:
        return None
    prior = [b for b in (bars or []) if b.symbol == symbol and b.timestamp.date() < today_sh and b.close > 0]
    if not prior:
        return None
    prior.sort(key=lambda b: b.timestamp)
    return float(prior[-1].close)


def trade_lab(service, claim: dict, stack: MarketStack, args: dict) -> dict:
    """Execute a simulated trade inside an isolated bot_lab using live market quotes."""
    from trade_compass_agent.llm.providers import check_execution_active
    from trade_compass_agent.portfolio.trading_policy import portfolio_transaction
    from trade_compass_agent.runtime.tools.portfolio import _market_now, _validate_quote_time, read_execution_quote, reject_active_suspension

    req = TradeLabInput.model_validate(args)
    bot_id = claim["bot"]["id"]
    with service.connect() as db:
        _check_lab_write(service, db, claim)
        lab = db.execute("SELECT * FROM bot_labs WHERE id=? AND bot_id=?", (req.lab_id, bot_id)).fetchone()
        if lab is None:
            raise BotError("not_found", "找不到该实验模拟仓", 404)
        if lab["state"] != "active":
            raise BotError("lab_archived", "该实验模拟仓已归档，不能继续下单", 409)
        lab_row = dict(lab)

    try:
        price, price_as_of, suspensions = read_execution_quote(stack, req.symbol)
    except TradeRejected as exc:
        return {**exc.payload, "lab_id": req.lab_id}
    except Exception as exc:
        return {"error": f"无法获取 {req.symbol} 实时有效行情: {exc}", "trade_rejected": True, "lab_id": req.lab_id}

    market_now = _market_now()
    rules = infer_market_rules(req.symbol)
    prev_close = _previous_close_from_provider(stack, req.symbol, market_now.date())
    ledger = lab_ledger_path(service.data_dir, bot_id, req.lab_id)
    portfolio = JsonPaperPortfolio(ledger, costs=stack.config.trading_costs)
    trade_id = f"lab-{uuid4().hex[:14]}"
    # All trades inside this isolated ledger belong to this single lab; MIXED is an
    # internal slot key for PaperPortfolio's FIFO engine, never touching main accounts.
    trade = PaperTrade(
        symbol=req.symbol,
        account=AccountKind.MIXED,
        side=req.side,
        quantity=req.quantity,
        price=price,
        timestamp=market_now,
        reason=req.reason,
        trade_id=trade_id,
        decision_id=f"labdec-{uuid4().hex[:8]}" if req.side == "buy" else None,
        price_source="market_quote",
        price_as_of=price_as_of,
        previous_close=prev_close,
        is_t0=bool(rules.is_t0),
        price_limit_pct=float(rules.price_limit_pct),
    )

    ok, msg = portfolio.validate_trade(trade)
    if not ok:
        return {"error": msg, "trade_rejected": True, "lab_id": req.lab_id}

    fee = portfolio.estimate_fee(trade)
    capital = float(lab_row["initial_capital"])

    def _validate_in_lock(db, current: JsonPaperPortfolio) -> None:
        check_execution_active()
        _check_lab_write(service, db, claim, operation_id=operation_id)
        live_lab = service._owned(db, "bot_labs", bot_id, req.lab_id)
        if live_lab["state"] != "active":
            raise TradeRejected("该实验仓已归档，本次交易未提交", "lab_archived")
        checked = _market_now()
        _validate_quote_time(price_as_of, checked)
        reject_active_suspension(suspensions, req.symbol, checked)
        ok_inner, msg_inner = current.validate_trade(trade)
        if not ok_inner:
            raise TradeRejected(msg_inner, "invalid_trade")
        if req.side == "buy":
            if req.quantity < rules.min_lot or (
                rules.board not in ("科创板", "北交所") and req.quantity % rules.min_lot
            ):
                raise TradeRejected("买入数量不符合该标的最小交易单位", "invalid_lot_size")
            available = current.cash_balance(AccountKind.MIXED, capital)
            required = round(price * req.quantity + fee, 4)
            if required > available + 1e-6:
                raise TradeRejected(
                    f"实验仓可用资金不足：需要 {required:.2f}，可用 {available:.2f}",
                    "insufficient_funds",
                    available_cash=round(available, 2),
                    required_cash=round(required, 2),
                )
        elif rules.board not in ("科创板", "北交所") and req.quantity % rules.min_lot:
            if req.quantity != current._position_qty(req.symbol, AccountKind.MIXED):
                raise TradeRejected("零股卖出须一次性卖出该标的剩余持仓", "invalid_lot_size")

    operation_id = uuid4().hex
    stamp = now()
    receipt = {
        "status": "executed",
        "lab_id": req.lab_id,
        "lab_name": lab_row["name"],
        "trade_id": trade_id,
        "symbol": req.symbol,
        "side": req.side,
        "quantity": req.quantity,
        "quantity_unit": security_quantity_unit(req.symbol),
        "price": price,
        "fee": fee,
        "reason": req.reason,
        "timestamp": trade.timestamp.isoformat(),
        "price_source": "market_quote",
        "price_as_of": price_as_of.isoformat() if price_as_of else None,
    }
    registered = False
    # The run can stop between the JSONL append and SQLite commit. Persist the
    # intent first, while holding the same lock that excludes archive and writes.
    with portfolio_transaction(ledger):
        try:
            with service.connect(write=True) as db:
                _validate_in_lock(db, JsonPaperPortfolio(ledger, costs=stack.config.trading_costs))
                identity = {"lab_id": req.lab_id, "trade_id": trade_id, "symbol": req.symbol, "side": req.side,
                            "quantity": req.quantity}
                db.execute("INSERT INTO bot_operations VALUES(?,?,?,?,?,?,?)",
                           (operation_id, claim["run_id"], "bot_trade_lab", trade_id, "unknown", encode(identity), stamp))
            registered = True
            with service.connect(write=True) as db:
                portfolio.record(trade, before_record=lambda current: _validate_in_lock(db, current))
                held = next((p for p in portfolio.positions() if p.symbol == req.symbol), None)
                receipt.update(available_cash_after=round(portfolio.cash_balance(AccountKind.MIXED, capital), 2),
                               position_after={"quantity": held.quantity if held else 0,
                                               "avg_cost": round(held.avg_cost, 3) if held else 0.0})
                db.execute("UPDATE bot_labs SET updated_at=? WHERE id=?", (now(), req.lab_id))
                db.execute("UPDATE bot_operations SET state='completed',receipt=? WHERE id=?", (encode(receipt), operation_id))
        except (TradeRejected, BotError, ValueError) as exc:
            if isinstance(exc, TradeRejected):
                rejection = {**exc.payload, "lab_id": req.lab_id}
            else:
                rejection = {"error": str(exc), "trade_rejected": True, "lab_id": req.lab_id}
                if isinstance(exc, BotError):
                    rejection["code"] = exc.code
            if registered:
                # These exceptions are normally raised before append. If the
                # second write failed after the trade, keep its durable intent.
                if any(row.trade_id == trade_id for row in JsonPaperPortfolio(ledger).trades):
                    raise
                with service.connect(write=True) as db:
                    db.execute("UPDATE bot_operations SET state='rejected',receipt=? WHERE id=?",
                               (encode(rejection), operation_id))
            return rejection
    return receipt


def snapshot_lab(service, bot_id: str, lab_row: dict, stack: MarketStack | None = None) -> dict:
    ledger = lab_ledger_path(service.data_dir, bot_id, lab_row["id"])
    costs = stack.config.trading_costs if stack else None
    portfolio = JsonPaperPortfolio(ledger, costs=costs)
    positions = portfolio.positions()
    if stack is not None:
        from trade_compass_agent.runtime.tools.portfolio import _latest_execution_price

        for index, position in enumerate(positions):
            try:
                price, _ = _latest_execution_price(stack, position.symbol)
            except (ProviderError, ValueError, OSError):
                continue
            positions[index] = replace(
                position, last_price=price, price_source="market_quote", price_is_fresh=True,
                market_value=round(position.quantity * price, 2),
                unrealized_pnl=round(position.unrealized_pnl + (price - position.last_price) * position.quantity, 2),
            )

    capital = float(lab_row["initial_capital"])
    cash = round(portfolio.cash_balance(AccountKind.MIXED, capital), 2)
    summary = next((s for s in portfolio.account_summaries(positions) if s.account == AccountKind.MIXED), None)
    market_value = round(sum(p.market_value for p in positions), 2)
    all_fresh = all(p.price_is_fresh for p in positions) if positions else True
    total_equity = round(cash + market_value, 2)
    return_pct = round((total_equity / capital - 1.0) * 100, 2) if capital > 0 and math.isfinite(total_equity) else 0.0

    pos_rows = [
        {
            "symbol": p.symbol,
            "name": p.name,
            "quantity": p.quantity,
            "quantity_unit": security_quantity_unit(p.symbol),
            "avg_cost": p.avg_cost,
            "last_price": p.last_price,
            "price_source": p.price_source,
            "price_is_fresh": p.price_is_fresh,
            "market_value": p.market_value,
            "unrealized_pnl": p.unrealized_pnl,
        }
        for p in positions
    ]
    return {
        "lab_id": lab_row["id"],
        "bot_id": bot_id,
        "work_id": lab_row.get("work_id"),
        "name": lab_row["name"],
        "hypothesis": lab_row["hypothesis"],
        "state": lab_row["state"],
        "initial_capital": round(capital, 2),
        "available_cash": cash,
        "market_value": market_value,
        "total_equity": total_equity,
        "total_return_pct": return_pct,
        "valuation_is_fresh": all_fresh,
        "realized_pnl": summary.realized_pnl if summary else 0.0,
        "unrealized_pnl": summary.unrealized_pnl if summary else 0.0,
        "fees": summary.fees if summary else 0.0,
        "trade_count": len(portfolio.trades),
        "positions": pos_rows,
        "recent_trades": [
            {**trade, "quantity_unit": security_quantity_unit(trade["symbol"])}
            for trade in portfolio.trade_history(limit=20)
        ],
        "as_of": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
        "created_at": lab_row["created_at"],
        "updated_at": lab_row["updated_at"],
    }


def read_lab_trade_records(service, bot_id: str, lab_id: str, trade_ids: set[str]) -> dict:
    from trade_compass_agent.portfolio.trading_policy import portfolio_transaction

    with service.connect() as db:
        lab = service._owned(db, "bot_labs", bot_id, lab_id)
    ledger = lab_ledger_path(service.data_dir, bot_id, lab_id)
    with portfolio_transaction(ledger):
        matches = JsonPaperPortfolio(ledger).trade_history(trade_ids=trade_ids)
    return {
        "lab_id": lab_id,
        "name": lab["name"],
        "recent_trades": [{**trade, "quantity_unit": security_quantity_unit(trade["symbol"])} for trade in matches],
        "unconfirmed_trade_ids": sorted(trade_ids - {trade["trade_id"] for trade in matches}),
    }


def recovery_document(evidence, review, scope):
    """Prepare a ledger reconciliation only after every affected lab has its receipt."""
    import json

    from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog, Observation, ReportDocument

    expected = {(row["lab_id"], row["trade_id"]) for row in review}
    checked = set()
    confirmed = set()
    for tool, raw in evidence:
        if tool != "bot_read_lab":
            continue
        receipt = json.loads(raw)
        if "unconfirmed_trade_ids" not in receipt:
            continue
        lab = receipt["lab_id"]
        confirmed.update((lab, fill["trade_id"]) for fill in receipt["recent_trades"])
        checked.update((lab, trade_id) for trade_id in receipt["unconfirmed_trade_ids"])
    if not expected <= checked | confirmed:
        return None

    catalog = EvidenceCatalog.build(evidence, run_scope=scope)
    items = []
    reviewed_labs = {lab_id for lab_id, _ in expected}
    matched = expected & confirmed
    missing = expected - confirmed
    for fact in catalog.facts.values():
        facts_scope = json.loads(fact.scope or "{}")
        if ((fact.metric == "lab_id" and fact.value in reviewed_labs)
                or (facts_scope.get("lab_id"), facts_scope.get("trade_id")) in matched):
            items.append(Observation(id=f"fill-{fact.id}", section="execution", type="fact", ref=fact.id))
        elif fact.metric == "lab_trade_unconfirmed" and (facts_scope.get("lab_id"), fact.value) in missing:
            items.append(Observation(id=f"unconfirmed-{fact.id}", section="gaps", type="fact", ref=fact.id))
    return ReportDocument(schema_version=1, items=items)


def read_labs(service, bot_id: str, *, stack: MarketStack | None = None, lab_id: str | None = None) -> dict:
    with service.connect() as db:
        service._bot(db, bot_id)
        if lab_id:
            row = db.execute("SELECT * FROM bot_labs WHERE id=? AND bot_id=?", (lab_id, bot_id)).fetchone()
            if row is None:
                raise BotError("not_found", "找不到该实验模拟仓", 404)
            return snapshot_lab(service, bot_id, dict(row), stack)
        rows = [dict(r) for r in db.execute("SELECT * FROM bot_labs WHERE bot_id=? ORDER BY created_at DESC", (bot_id,))]
    return {"labs": [snapshot_lab(service, bot_id, r, stack) for r in rows]}
