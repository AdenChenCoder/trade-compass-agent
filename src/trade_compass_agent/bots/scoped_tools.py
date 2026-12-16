"""Scoped read-only workbench adapters exposed to authorized Bots."""
from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from trade_compass_agent.bots.store import BotError
from trade_compass_agent.runtime.market_stack import MarketStack


def read_portfolio_snapshot(stack: MarketStack, *, account: str | None = None, include_concentration: bool = False) -> str:
    """Read the ledger and optionally mark held positions against the account limits."""
    from trade_compass_agent.domain import AccountKind
    from trade_compass_agent.portfolio.trading_policy import account_balances
    from trade_compass_agent.runtime.tools.portfolio import _get_portfolio

    selected = AccountKind(account).value if account else None
    portfolio = _get_portfolio(stack)
    at = datetime.now(ZoneInfo("Asia/Shanghai"))
    positions = [row for row in portfolio.positions() if selected is None or selected == row.account.value]
    balances = [row for row in account_balances(portfolio, stack.config.data_dir) if selected is None or row["account"] == selected]
    snapshot = {
        "as_of": at.isoformat(),
        "filtered_account": selected,
        "positions": [
            {"symbol": row.symbol, "account": row.account.value, "quantity": row.quantity, "avg_cost": row.avg_cost}
            for row in positions
        ],
        "position_count": len(positions),
        "account_balances": balances,
        "source": "本机模拟账本",
    }
    if include_concentration:
        snapshot.update(_portfolio_concentration(stack, positions, balances, at))
    return json.dumps(snapshot, ensure_ascii=False)


def _portfolio_concentration(stack, positions, balances, at):
    from trade_compass_agent.bots.observations import _market_phase
    from trade_compass_agent.llm.providers import check_execution_active
    from trade_compass_agent.ops.trading_calendar import prev_trading_day
    from trade_compass_agent.portfolio.planning import planning_close_references
    from trade_compass_agent.portfolio.trading_policy import TradeRejected, account_capital_weight_pct
    from trade_compass_agent.runtime.tools.portfolio import read_verified_minute_bar

    quotes, quote_gaps = {}, {}
    phase = _market_phase(at)
    symbols = dict.fromkeys(position.symbol for position in positions)
    if phase == "trading":
        for symbol in symbols:
            check_execution_active()
            try:
                bar = read_verified_minute_bar(stack, symbol, market_now=lambda: at.replace(tzinfo=None))
            except TradeRejected as exc:
                quote_gaps[symbol] = {
                    "stale_quote": "分钟行情已过期",
                    "sample_quote": "只取得样例行情",
                }.get(exc.payload["code"], "缺少适用的未复权行情")
                continue
            except Exception:
                check_execution_active()
                continue
            if bar.source and bar.source.lower() not in {"sample", "synthetic", "mock"} and not bar.adjusted:
                stamp = bar.timestamp.replace(tzinfo=at.tzinfo) if bar.timestamp.tzinfo is None else bar.timestamp.astimezone(at.tzinfo)
                quotes[symbol] = (bar.close, stamp.isoformat(), bar.source, "market_quote")
    else:
        day = at.date() if phase == "post_close" else prev_trading_day(at.date())
        for symbol, reference in planning_close_references(stack.provider, symbols, day).items():
            if not reference["adjusted"]:
                quotes[symbol] = (reference["close"], reference["date"], reference["source"], "planning_reference")
    check_execution_active()

    rows, warnings = [], []
    for position in positions:
        account = position.account.value
        row = {"symbol": position.symbol, "account": account}
        candidates = [balance["capital"] for balance in balances if balance["account"] == account]
        quote = quotes.get(position.symbol)
        if not quote:
            reason = quote_gaps.get(position.symbol, "缺少适用的未复权行情") + "，集中度暂不可核实"
        else:
            price, stamp, provider, price_type = quote
            capital = candidates[0] if len(candidates) == 1 else None
            weight = account_capital_weight_pct(position.quantity * price, capital)
            if weight is not None:
                rows.append({**row, "account_capital_pct": weight, "as_of": stamp, "provider": provider,
                             "price_type": price_type, "basis_price": price, "basis_quantity": position.quantity,
                             "basis_account_capital": capital})
                continue
            reason = "无法确认唯一有效的账户额度，集中度暂不可核实"
        rows.append({**row, "unavailable": True, "reason": reason})
        warnings.append(f"{account} {position.symbol}：{reason}")
    return {"concentration_basis": "account_capital", "concentration": rows, "warnings": warnings}


def read_watchlists_and_catalysts(
    stack: MarketStack,
    *,
    symbols: list[str] | None = None,
    horizon_days: int = 14,
) -> str:
    """Read user's configured watchlists and any persisted catalyst calendar artifacts."""
    watchlists = stack.config.watchlists
    selected = [str(s).strip() for s in (symbols or []) if str(s).strip()]
    all_watched = list(dict.fromkeys([*watchlists.stocks, *watchlists.etfs, *watchlists.mid_term]))
    target_set = set(selected) if selected else set(all_watched)

    now_sh = datetime.now(ZoneInfo("Asia/Shanghai"))
    today = now_sh.date()
    horizon = max(1, min(int(horizon_days or 14), 60))
    cutoff = today + timedelta(days=horizon)
    catalysts: list[dict[str, Any]] = []
    latest_as_of: str | None = None
    coverage_warnings: list[str] = []
    catalyst_dir = stack.config.data_dir / "catalysts"
    for path in sorted(catalyst_dir.glob("*.jsonl"), reverse=True):
        for line in reversed(path.read_text(encoding="utf-8").splitlines()):
            try:
                record = json.loads(line)
                payload = record.get("output", record)
                events = payload["events"]
                as_of = date.fromisoformat(payload["as_of"])
                if not isinstance(events, list) or as_of > today:
                    continue
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            latest_as_of = as_of.isoformat()
            coverage_warnings = [str(text) for text in payload.get("warnings") or []]
            for item in events:
                if not isinstance(item, dict) or item.get("stale_status") in {"stale", "archived"}:
                    continue
                try:
                    event_day = date.fromisoformat(item.get("event_date", ""))
                except (ValueError, TypeError):
                    continue
                symbol = str(item.get("symbol") or "")
                related = {str(x) for x in item.get("related_symbols") or []}
                if today <= event_day <= cutoff and (symbol in target_set or related & target_set):
                    event = dict(item)
                    security_name = event.pop("name", "")
                    if security_name:
                        event.setdefault("security_name", security_name)
                    catalysts.append(event)
            break
        if latest_as_of is not None:
            break

    return json.dumps(
        {
            "as_of": now_sh.date().isoformat(),
            "horizon_days": horizon,
            "watchlists": {
                "stocks": list(watchlists.stocks),
                "etfs": list(watchlists.etfs),
                "mid_term": list(watchlists.mid_term),
            },
            "catalyst_calendar_available": latest_as_of is not None,
            "catalyst_source_as_of": latest_as_of,
            "catalysts": catalysts[:50],
            "coverage_warnings": coverage_warnings,
            "coverage_note": (
                f"催化日历读取自本地最近一次运行记录（截至 {latest_as_of}）"
                if latest_as_of
                else "当前尚无已生成的本地催化日历记录；请勿将空列表当作今日无公告或无催化。"
            ),
        },
        ensure_ascii=False,
    )


def read_signal_evaluations(
    stack: MarketStack,
    *,
    symbol: str | None = None,
    limit: int = 30,
) -> str:
    """Read cached price follow-through separately from simulated settlement outcomes."""
    from dataclasses import asdict
    from trade_compass_agent.bots import signal_observations
    from trade_compass_agent.data import LocalBarCacheProvider
    from trade_compass_agent.evaluation.signal_tracker import SignalTracker
    from trade_compass_agent.ops.audit import JsonAuditLog

    capped = max(1, min(int(limit or 30), 100))
    audit = JsonAuditLog(stack.config.data_dir / "audit.jsonl", repair_tail=False)
    signals = [
        (event, instrument) for event in audit.events
        if (instrument := signal_observations.audited_signal_symbol(event)) and (not symbol or instrument == symbol)
    ][-capped:]
    today, through = signal_observations.signal_read_days()
    cache = LocalBarCacheProvider(stack.config.data_dir / "market_cache")
    daily = {}
    follow_through = []
    for event, instrument in signals:
        if instrument not in daily:
            daily[instrument] = signal_observations.cached_signal_series(cache, instrument, through)
        follow_through.append(_dated_signal_performance(event, instrument, daily[instrument], through))

    tracker = SignalTracker(stack.config.data_dir)
    records = tracker._load_all() if tracker.path.exists() else []
    records = sorted((row for row in records if not symbol or row.symbol == symbol), key=lambda row: row.emitted_at, reverse=True)
    closed = [asdict(row) for row in records if row.status == "closed"]
    pending = [asdict(row) for row in records if row.status in {"pending", "active"}]
    return json.dumps(
        {
            "as_of": today.isoformat(),
            "symbol_filter": symbol or None,
            "limit": capped,
            "follow_through": follow_through,
            "follow_through_warnings": [
                f"{row['audit_id']}/{row['symbol']}：到期日收盘价或同口径基准价缺失"
                for row in follow_through if row["status"] in {"data_gap", "no_entry_bar"}
            ],
            "follow_through_available": any(
                check["state"] == "available" for row in follow_through for check in row["horizons"].values()
            ),
            "total_tracked": len(records),
            "matured_closed_count": len(closed),
            "pending_unmatured_count": len(pending),
            "matured_wins": sum(row.get("outcome") == "win" for row in closed),
            "matured_losses": sum(row.get("outcome") == "loss" for row in closed),
            "matured_signals": closed[:capped],
            "pending_signals": pending[:capped],
            "evaluation_note": "price_return 是固定到期交易日的标的涨跌幅（小数），return_1d/3d/5d 则按信号方向计分。缺失收盘和尚未到期分开记录。matured_signals 是独立结算台账。",
        },
        ensure_ascii=False,
        default=str,
    )


def _dated_signal_performance(event, symbol, series, through):
    from trade_compass_agent.bots import signal_observations as signals

    day = signals.signal_session_date(event)
    entry_day, dates = signals.signal_session_dates(day)
    bars = signals.signal_series_for_session(series, entry_day, through, dates.values())
    entry = bars.get(entry_day)
    action = str(event.payload.get("grade_out") or event.payload.get("action") or event.payload.get("rating") or "")
    bearish = action.lower() in {"avoid", "sell", "strong_sell", "short", "reduce", "观望", "回避"}
    row = {
        "audit_id": event.id, "event_type": event.event_type, "symbol": symbol, "action": action,
        "signal_date": day, "entry_date": entry_day, "entry_close": entry.close if entry else None,
        "source": entry.source if entry else None, "adjusted": entry.adjusted if entry else None,
        "horizons": {},
    }
    changes = {days: signals.signal_price_return(entry, bars.get(due)) for days, due in dates.items()}
    for days in (1, 3, 5):
        due, change = dates[days], changes[days]
        state = "awaiting_close" if due > through else "missing_close" if change is None else "available"
        check = {"due_date": due, "state": state, "price_return": change}
        if state == "available":
            check["measured_close"] = bars[due].close
        row["horizons"][str(days)] = check
        row[f"return_{days}d"] = -change if bearish and change is not None else change
    row["status"] = (
        "pending" if through < entry_day else "no_entry_bar" if entry is None
        else "data_gap" if any(h["state"] == "missing_close" for h in row["horizons"].values())
        else "pending" if through < dates[5] else "complete"
    )
    window = [bars[due] for days, due in dates.items() if changes[days] is not None]
    if len(window) == 5 and all(math.isfinite(b.high) and math.isfinite(b.low) and b.high >= b.low > 0 for b in window):
        runup = round((max(b.high for b in window) - entry.close) / entry.close, 4)
        drawdown = round((min(b.low for b in window) - entry.close) / entry.close, 4)
        row["max_runup"], row["max_drawdown"] = (-drawdown, -runup) if bearish else (runup, drawdown)
    else:
        row["max_runup"] = row["max_drawdown"] = None
    return row


def inspect_pdf_source(service, bot_id: str, source_id: str, *, symbol: str = "") -> str:
    """Return structured PDF page/table extraction with sha256, coordinates, and limitations."""
    with service.connect() as db:
        source = service._owned(db, "bot_sources", bot_id, source_id)
        if source["media_type"] != "application/pdf":
            raise BotError("invalid_source_type", "该资料不是 PDF 文档，请使用 bot_read_source 读取文本资料", 422)
        asset = db.execute("SELECT * FROM bot_source_assets WHERE source_id=?", (source_id,)).fetchone()
    if asset is None:
        raise BotError("source_unavailable", "PDF 原始解析记录不存在", 404)
    extraction = json.loads(asset["extraction"])
    packet = {
        **extraction,
        "source_id": source_id,
        "name": source["name"],
        "source_sha256": asset["sha256"],
    }
    if symbol and symbol.strip():
        packet["symbol"] = symbol.strip()
    return json.dumps(
        {
            "source_id": source_id,
            "name": source["name"],
            "sha256": asset["sha256"],
            "status": extraction.get("status", "unknown"),
            "page_count": extraction.get("page_count", 0),
            "limitations": extraction.get("limitations", []),
            "pdf_evidence": packet,
        },
        ensure_ascii=False,
    )
