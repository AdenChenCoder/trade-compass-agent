"""Per-round stock research evidence, separate from trading authorization."""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from trade_compass_agent.data.network import run_with_timeout
from trade_compass_agent.llm.providers import LLMExecutionCancelled, _remaining_request_time, check_execution_active
from trade_compass_agent.ops.autonomous_trading import RUN_TIMES
from trade_compass_agent.ops.trading_calendar import prev_trading_day
from trade_compass_agent.portfolio.trading_policy import TradeRejected

TOOL = "record_short_stock_review"
SCHEMA = {
    "type": "function",
    "function": {
        "name": TOOL,
        "description": "记录本轮短线股票候选暂不建仓的判断与依据，或仍缺少的证据。此工具只记录分析。",
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string"},
                "outcome": {"type": "string", "enum": ["conditions_not_met", "data_unavailable"]},
                "reason": {"type": "string"},
            },
            "required": ["symbol", "outcome", "reason"],
        },
    },
}

_OUTCOME_LABELS = {
    "conditions_not_met": "入场条件不满足", "data_unavailable": "证据不足",
    "decision_unrecorded": "尚无入场判断", "executed": "已成交",
    "rejected": "下单被拒", "execution_unknown": "下单结果待核对",
}
_REPORT_LABELS = {
    **{key: label for key, label in _OUTCOME_LABELS.items() if key not in {"executed", "rejected"}},
    TOOL: "候选评估记录",
    "intraday_flow": "盘中资金榜",
    "morning_screening": "晨间筛选",
}
_REPORT_CODES = re.compile(r"(?<![A-Za-z0-9_-])`?(" + "|".join(_REPORT_LABELS) + r")`?(?![A-Za-z0-9_-])")


def short_stock_report_text(text: str) -> str:
    return _REPORT_CODES.sub(lambda m: _REPORT_LABELS[m[1]], text)



def daily_stock_review_text(review: dict) -> str:
    """Render the recorded round outcomes without asking a model to infer coverage."""
    rounds = review["rounds"]
    by_outcome = review.get("outcome_counts", {})
    lines = ["\n\n## 短线股票候选复盘\n"]
    if not rounds:
        lines.append("- 没有可用的候选评估记录。")
    if missing := sum(entry["discovery_status"] == "unrecorded" for entry in rounds):
        lines.append(f"- {missing} 轮缺少候选覆盖记录。")
    if incomplete := sum(entry["discovery_status"] == "unavailable" for entry in rounds):
        lines.append(f"- {incomplete} 轮未取得盘中新候选榜单。")
    if unreadable := review.get("unreadable_rows"):
        lines.append(f"- {unreadable} 条候选运行记录无法读取。")
    for outcome, label in _OUTCOME_LABELS.items():
        count = by_outcome.get(outcome, 0)
        if count:
            symbols = dict.fromkeys(
                row["symbol"] for entry in rounds for row in entry.get("candidates", [])
                if row.get("outcome") == outcome and row.get("symbol")
            )
            lines.append(f"- {label} {count} 次。涉及 {'、'.join(symbols)}。")
    return "\n".join(lines)



_SHANGHAI = ZoneInfo("Asia/Shanghai")
_STOCK_CODE = re.compile(r"(?:000|001|002|003|300|301|600|601|603|605|688)\d{3}")
_PER_SOURCE = 2
_HISTORY = 20


def _payload(raw: object) -> dict:
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _positive(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def _dated_quote(row: dict, now: datetime) -> bool:
    from trade_compass_agent.runtime.tools.portfolio import _validate_quote_time

    if not _positive(row.get("price")) or row.get("is_sample"):
        return False
    try:
        timestamp = datetime.fromisoformat(f"{row['date']}T{row['time']}")
        local = timestamp.astimezone(_SHANGHAI).replace(tzinfo=None) if timestamp.tzinfo else timestamp
        if local.date() != now.date() or local > now:
            return False
        _validate_quote_time(timestamp, now)
    except (KeyError, ValueError, TradeRejected):
        return False
    return True


@dataclass
class ShortStockReview:
    discovery_status: str
    candidates: dict[str, dict] = field(default_factory=dict)
    evidence: list[tuple[str, str]] = field(default_factory=list)
    observed_at: str | None = None
    decisions: dict[str, dict] = field(default_factory=dict)
    orders: dict[str, dict] = field(default_factory=dict)

    def record(self, args: dict) -> dict:
        symbol, outcome, reason = (args.get(key) for key in ("symbol", "outcome", "reason"))
        if not isinstance(symbol, str) or symbol not in self.candidates:
            return {"error": "请使用本轮评估列表中的股票代码"}
        if outcome not in ("conditions_not_met", "data_unavailable") or not isinstance(reason, str) or not reason.strip():
            return {"error": "请提供有效的评估结果及理由"}
        if self.candidates[symbol]["evidence_status"] != "ready" and outcome == "conditions_not_met":
            return {"error": "候选行情证据不完整，无法确认入场条件是否满足"}
        if symbol in self.orders:
            return {"error": "该标的已有下单回执，执行结果以回执为准"}
        self.decisions[symbol] = {"outcome": outcome, "reason": reason.strip()[:350]}
        return {"symbol": symbol, **self.decisions[symbol]}

    def record_order(self, arguments, result: str) -> None:
        args = _payload(arguments)
        receipt = _payload(result)
        symbol = receipt.get("symbol") or args.get("symbol")
        if (not isinstance(symbol, str) or symbol not in self.candidates
                or (receipt.get("account") or args.get("account", "short_stock")) != "short_stock"
                or (receipt.get("side") or args.get("side", "buy")) != "buy"):
            return
        if self.orders.get(symbol, {}).get("outcome") == "executed":
            return
        if (receipt.get("status") == "executed" and receipt.get("trade_id")
                and receipt.get("symbol") == symbol and receipt.get("account") == "short_stock"):
            self.orders[symbol] = {"outcome": "executed", "trade_id": receipt["trade_id"]}
        elif receipt.get("trade_rejected") is True and receipt.get("error"):
            if self.orders.get(symbol, {}).get("outcome") != "execution_unknown":
                self.orders[symbol] = {"outcome": "rejected", "reason": str(receipt["error"])[:350]}
        else:
            self.orders[symbol] = {"outcome": "execution_unknown"}

    def snapshot(self) -> dict:
        return {
            "discovery_status": self.discovery_status,
            "observed_at": self.observed_at,
            "candidates": [
                {**candidate, **(self.orders.get(symbol) or self.decisions.get(symbol) or {
                    "outcome": "decision_unrecorded" if candidate["evidence_status"] == "ready" else "data_unavailable"
                })}
                for symbol, candidate in self.candidates.items()
            ],
        }



    def report_section(self):
        from trade_compass_agent.runtime.report_contract import Finding

        snapshot = self.snapshot()
        candidates = snapshot["candidates"]
        lines = []
        findings = []
        if snapshot["discovery_status"] == "unavailable":
            message = "盘中新候选榜单未取得"
            lines.append(f"- {message}。")
            findings.append(Finding("data", "stock_discovery_unavailable", message))
        for row in candidates:
            outcome = row["outcome"]
            detail = row.get("reason") or row.get("trade_id") or "、".join(row.get("gaps", []))
            suffix = f"。{short_stock_report_text(' '.join(detail.split()))}" if detail else ""
            message = f"{row['symbol']} · {_OUTCOME_LABELS[outcome]}{suffix}"
            lines.append(f"- {message}")
            if outcome == "data_unavailable":
                findings.append(Finding("data", "stock_candidate_data_unavailable", message))
            if outcome == "decision_unrecorded":
                findings.append(Finding("report", "stock_candidate_decision_missing", message))
            if outcome == "execution_unknown":
                findings.append(Finding("execution", "outcome_unknown", message))
        return ("\n\n## 短线股票新建仓核对\n\n" + "\n".join(lines) if lines else ""), findings



def prepare_short_stock_review(config, plan: dict, *, now, execute=None) -> ShortStockReview:
    """Acquire current clues and validate a bounded shortlist before the model starts."""
    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.runtime.market_stack import MarketStack
    from trade_compass_agent.runtime.tools.registry import ToolRegistry

    if execute is None:
        execute = ToolRegistry(MarketStack.from_config(config)).execute

    portfolio = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl", costs=config.trading_costs)
    held = {position.symbol for position in portfolio.positions() if position.account == "short_stock"}
    clock = now()
    plan_data = _payload(plan.get("short_stock_candidates"))
    candidate_rows = plan_data.get("candidates") or []
    morning = [row.get("symbol") for row in candidate_rows if isinstance(row, dict)]
    slot = sum(clock.time() >= clock.replace(hour=h, minute=m, second=0, microsecond=0).time() for h, m in RUN_TIMES)
    offset = (max(slot - 1, 0) * _PER_SOURCE) % max(len(morning), 1)
    morning = morning[offset:] + morning[:offset]
    evidence = []

    def read(tool: str, arguments: dict, seconds: float) -> dict:
        remaining = _remaining_request_time()
        budget = min(remaining, seconds) if remaining is not None else seconds

        def cancelled() -> bool:
            try:
                check_execution_active()
            except (TimeoutError, LLMExecutionCancelled):
                return True
            return False

        try:
            raw = run_with_timeout(lambda: execute(tool, arguments), budget, tool, is_cancelled=cancelled)
        except TimeoutError:
            raw = json.dumps({"error": "候选行情查询超时", "error_type": "timeout"})
        check_execution_active()
        data = _payload(raw)
        if data:
            evidence.append((tool, raw if isinstance(raw, str) else json.dumps(data, ensure_ascii=False)))
        return data

    flow = read("get_fund_flow", {"category": "main_force", "limit": 15}, 8.0)
    flow_rows = flow.get("main_force_top") or []
    market = [row.get("symbol") for row in flow_rows if isinstance(row, dict) and _positive(row.get("net_inflow_yi"))]
    review = ShortStockReview("available" if flow_rows and not flow.get("error") else "unavailable",
                              evidence=evidence, observed_at=clock.isoformat())
    seen = set(held)
    selected = {}
    for source, symbols in (("intraday_flow", market), ("morning_screening", morning)):
        added = 0
        for symbol in symbols:
            if not isinstance(symbol, str) or not _STOCK_CODE.fullmatch(symbol) or symbol in seen:
                continue
            seen.add(symbol)
            selected[symbol] = source
            added += 1
            if added == _PER_SOURCE:
                break
    if not selected:
        return review

    symbols = ",".join(selected)
    bars = read("batch_get_bars", {"symbols": symbols, "timeframe": "1d", "limit": _HISTORY, "summary_only": False}, 23.0)
    quotes = read("sina_realtime_quote", {"symbols": symbols}, 6.0)
    observed_at = now()
    review.observed_at = observed_at.isoformat()
    previous = prev_trading_day(clock.date()).isoformat()
    quote_by_symbol = {row["symbol"]: row for row in quotes.get("quotes") or []
                       if isinstance(row, dict) and isinstance(row.get("symbol"), str)}
    results = _payload(bars.get("results"))
    for symbol, source in selected.items():
        bar_result = _payload(results.get(symbol))
        series = bar_result.get("bars") or []
        meta = _payload(bar_result.get("_meta"))
        quote = quote_by_symbol.get(symbol, {})
        valid_bars = (
            bars.get("timeframe") == "1d" and len(series) >= _HISTORY
            and meta.get("is_sample") is False and bar_result.get("source") not in (None, "", "sample", "synthetic", "mock")
            and all(isinstance(bar, dict) and isinstance(bar.get("date"), str)
                    and all(_positive(bar.get(key)) for key in ("O", "H", "L", "C")) for bar in series)
            and series[-1]["date"] == previous
            and all(left.get("date", "") < right.get("date", "") for left, right in zip(series, series[1:]))
        )
        valid_quote = (
            not _payload(quotes.get("_meta")).get("is_sample")
            and observed_at.date() == clock.date()
            and _dated_quote(quote, observed_at)
        )
        gaps = [label for missing, label in ((not valid_bars, "上一交易日有效日线"),
                                               (not valid_quote, "当轮有效实时行情")) if missing]
        candidate = {"symbol": symbol, "source": source, "evidence_status": "unavailable" if gaps else "ready"}
        if gaps:
            candidate["gaps"] = gaps
        if valid_bars:
            candidate["daily_bars"] = {
                "first_date": series[0]["date"], "last_date": previous, "source": bar_result["source"],
                "adjusted": bar_result.get("adjusted"), "recent": series[-5:],
                "ma20": round(math.fsum(bar["C"] for bar in series[-_HISTORY:]) / _HISTORY, 4),
            }
        if valid_quote:
            candidate["live_quote"] = quote
        review.candidates[symbol] = candidate
    return review
