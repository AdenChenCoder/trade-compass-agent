"""Per-round stock research evidence, separate from trading authorization."""
from __future__ import annotations

import json
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from operator import ge, gt, le, lt
from pathlib import Path
from threading import RLock
from uuid import uuid4
from zoneinfo import ZoneInfo

from trade_compass_agent.data.network import run_with_timeout
from trade_compass_agent.llm.providers import (
    LLMExecutionCancelled, _remaining_request_time, check_execution_active, llm_maintenance_mode,
)
from trade_compass_agent.ops.stock_review_store import review_path, write_review
from trade_compass_agent.ops.trading_calendar import prev_trading_day
from trade_compass_agent.portfolio.trading_policy import TradeRejected

logger = logging.getLogger(__name__)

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
_FLOW_LIMIT = 2
_HISTORY = 20
_RATING_PRIORITY = {rating: rank for rank, rating in enumerate(("strong_buy", "buy", "hold", "sell", "strong_sell"))}
_COMPLETION_SCHEMA = {
    "type": "object",
    "properties": {"decisions": {"type": "array", "items": {
        "type": "object",
        "properties": {**SCHEMA["function"]["parameters"]["properties"], "line": {"type": "integer"}},
        "required": ["symbol", "outcome", "reason", "line"],
        "additionalProperties": False,
    }}},
    "required": ["decisions"],
    "additionalProperties": False,
}
_ENTRY_METRICS = {
    "price": "当轮价", "low": "当日最低价", "high": "当日最高价",
    "prev_close": "昨收", "ma20": "上一交易日 20 日均线", "last_close": "上一交易日日线收盘价",
}
_FAILED_COMPARISONS = {"lt": (lt, "低于"), "lte": (le, "不高于"), "gt": (gt, "高于"), "gte": (ge, "不低于")}
_ENTRY_RULE_SCHEMA = {
    "type": "object",
    "properties": {"rules": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "symbol": {"type": "string"},
            "plan_line": {"type": "integer"},
            "metric": {"type": "string", "enum": list(_ENTRY_METRICS)},
            "failure_if": {"type": "string", "enum": list(_FAILED_COMPARISONS)},
            "threshold": {"type": "number"},
        },
        "required": ["symbol", "plan_line", "metric", "failure_if", "threshold"],
        "additionalProperties": False,
    }}},
    "required": ["rules"],
    "additionalProperties": False,
}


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


def _completed_daily_bars(result: dict, previous: date, session: date) -> dict | None:
    series = result.get("bars")
    if (not isinstance(series, list)
            or _payload(result.get("_meta")).get("is_sample") is not False
            or result.get("source") in (None, "", "sample", "synthetic", "mock")):
        return None
    try:
        dates = [date.fromisoformat(row["date"]) for row in series]
    except (KeyError, TypeError, ValueError):
        return None
    if (any(left >= right for left, right in zip(dates, dates[1:]))
            or any(day > previous and day != session for day in dates)):
        return None
    closed = [row for row, day in zip(series, dates) if day <= previous][-_HISTORY:]
    if (len(closed) != _HISTORY or closed[-1]["date"] != previous.isoformat()
            or any(not _positive(row.get(key)) for row in closed for key in ("O", "H", "L", "C"))):
        return None
    return {
        "first_date": closed[0]["date"], "last_date": closed[-1]["date"], "source": result["source"],
        "adjusted": result.get("adjusted"), "recent": closed[-5:],
        "ma20": round(math.fsum(row["C"] for row in closed) / _HISTORY, 4),
    }


@dataclass
class ShortStockReview:
    discovery_status: str
    candidates: dict[str, dict] = field(default_factory=dict)
    evidence: list[tuple[str, str]] = field(default_factory=list)
    observed_at: str | None = None
    decisions: dict[str, dict] = field(default_factory=dict)
    orders: dict[str, dict] = field(default_factory=dict)
    morning_analysis: str = field(default="", repr=False)
    _orders_in_commit: dict[str, dict] = field(default_factory=dict, init=False, repr=False)
    _journal: Path | None = field(default=None, init=False, repr=False)
    _lock: RLock = field(default_factory=RLock, init=False, repr=False)

    def persist(self, data_dir: Path, day: date, run_id: str) -> None:
        with self._lock:
            path = review_path(data_dir, day, run_id)
            write_review(path, self.snapshot(), self._orders_in_commit, initial=True)
            self._journal = path

    def _save(self) -> None:
        if self._journal is not None:
            write_review(self._journal, self.snapshot(), self._orders_in_commit)

    def record(self, args: dict, *, source: str | None = None, excerpt: str | None = None,
               basis: dict | None = None) -> dict:
        symbol, outcome, reason = (args.get(key) for key in ("symbol", "outcome", "reason"))
        if not isinstance(symbol, str) or symbol not in self.candidates:
            return {"error": "请使用本轮评估列表中的股票代码"}
        if outcome not in ("conditions_not_met", "data_unavailable") or not isinstance(reason, str) or not reason.strip():
            return {"error": "请提供有效的评估结果及理由"}
        if self.candidates[symbol]["evidence_status"] != "ready" and outcome == "conditions_not_met":
            return {"error": "候选行情证据不完整，无法确认入场条件是否满足"}
        with self._lock:
            if symbol in self.orders or any(row["symbol"] == symbol for row in self._orders_in_commit.values()):
                return {"error": "该标的已有下单记录，执行结果以回执为准"}
            previous = self.decisions.get(symbol)
            entry = {"outcome": outcome, "reason": reason.strip()[:350]}
            if source is not None:
                entry["decision_source"] = source
            if excerpt is not None:
                entry["decision_excerpt"] = excerpt
            if basis is not None:
                entry["decision_basis"] = basis
            self.decisions[symbol] = entry
            try:
                self._save()
            except OSError:
                if previous is None:
                    self.decisions.pop(symbol)
                else:
                    self.decisions[symbol] = previous
                logger.warning("Could not save intraday assessment for %s", symbol)
                return {"error": "候选评估暂未保存"}
            return {"symbol": symbol, **entry}

    def order_arguments(self, arguments):
        """Give the candidate review and the ledger the same attempt ID."""
        args = _payload(arguments)
        symbol = args.get("symbol")
        if (self._journal is None or not isinstance(symbol, str) or symbol not in self.candidates
                or args.get("side") != "buy" or args.get("account", "short_stock") != "short_stock"):
            return arguments, None
        trade_id = str(args.get("trade_id") or uuid4().hex[:16])
        return {**args, "trade_id": trade_id}, trade_id

    def before_trade_commit(self, trade) -> None:
        if (self._journal is None or trade.symbol not in self.candidates
                or trade.account != "short_stock" or trade.side != "buy"):
            return
        with self._lock:
            previous = self._orders_in_commit.get(trade.trade_id)
            self._orders_in_commit[trade.trade_id] = {"symbol": trade.symbol, "timestamp": trade.timestamp.isoformat()}
            try:
                self._save()
            except OSError as exc:
                if previous is None:
                    self._orders_in_commit.pop(trade.trade_id)
                else:
                    self._orders_in_commit[trade.trade_id] = previous
                raise TradeRejected("候选成交关联暂未保存，本次订单未提交", "stock_review_write_failed") from exc

    def record_order(self, arguments, result: str, *, attempt_id: str | None = None) -> None:
        args = _payload(arguments)
        receipt = _payload(result)
        symbol = receipt.get("symbol") or args.get("symbol")
        if (not isinstance(symbol, str) or symbol not in self.candidates
                or (receipt.get("account") or args.get("account", "short_stock")) != "short_stock"
                or (receipt.get("side") or args.get("side", "buy")) != "buy"):
            return
        with self._lock:
            trade_id = receipt.get("trade_id")
            previous = self.orders.get(symbol, {}).get("outcome")
            if (receipt.get("status") == "executed" and isinstance(trade_id, str) and trade_id
                    and receipt.get("symbol") == symbol and receipt.get("account") == "short_stock"):
                if previous != "executed":
                    self.orders[symbol] = {"outcome": "executed", "trade_id": trade_id}
                self._orders_in_commit.pop(trade_id, None)
            elif receipt.get("trade_rejected") is True and receipt.get("error"):
                if attempt_id is not None:
                    self._orders_in_commit.pop(attempt_id, None)
                if previous not in {"execution_unknown", "executed"}:
                    self.orders[symbol] = {"outcome": "rejected", "reason": str(receipt["error"])[:350]}
            elif previous != "executed":
                self.orders[symbol] = {"outcome": "execution_unknown"}
            try:
                self._save()
            except OSError:
                # The ledger may already have committed. Preserve its real receipt;
                # the previously saved association allows read-side recovery.
                logger.warning("Could not save intraday order receipt for %s", symbol)

    def complete_from_draft(self, draft: str, call) -> None:
        missing = {
            symbol for symbol, row in self.candidates.items()
            if row["evidence_status"] == "ready" and symbol not in self.decisions and symbol not in self.orders
            and re.search(rf"(?<!\d){symbol}(?!\d)", draft)
        }
        if not missing:
            return
        # A report may already contain a justified decision despite skipping the tool.
        # The extraction call has no tools and cannot adjudicate a new trade.
        lines = draft.splitlines()
        with llm_maintenance_mode(max_tokens=4096, response_schema=_COMPLETION_SCHEMA):
            raw = call(
                "从盘中报告逐只提取已明确作出的判断，只输出 JSON 对象，键 decisions 对应数组。"
                "每项包含 symbol、outcome、reason、line。outcome 只能是 conditions_not_met（有具体不买依据）"
                "或 data_unavailable（明确缺少的证据）。line 是含该股票代码和判断依据的原文行号。"
                "仅处理指定股票。没有明确逐只判断、仅写观望/无成交、或报告认为应买时，省略该项。"
                "reason 逐字摘录该行中一小段具体依据，无需复制整行，也不要换词或改数值。",
                json.dumps({"symbols": [symbol for symbol in self.candidates if symbol in missing],
                            "lines": {i: line for i, line in enumerate(lines, 1) if line.strip()}},
                           ensure_ascii=False),
            )
        check_execution_active()
        rows = _payload(raw).get("decisions")
        if not isinstance(rows, list):
            return
        rows = [row for row in rows if isinstance(row, dict) and isinstance(row.get("symbol"), str)]
        counts = Counter(row["symbol"] for row in rows)
        for row in rows:
            symbol, number, reason = row["symbol"], row.get("line"), row.get("reason")
            if symbol not in missing or counts[symbol] != 1 or type(number) is not int or not 1 <= number <= len(lines):
                continue
            excerpt = lines[number - 1]
            if (not isinstance(reason, str) or not reason.strip() or reason.strip() not in excerpt
                    or not re.search(rf"(?<!\d){symbol}(?!\d)", excerpt)):
                continue
            self.record(row, source="report_completion", excerpt=excerpt)

    def assess_unresolved(self, call) -> None:
        plan = {i: line for i, line in enumerate(self.morning_analysis.splitlines(), 1) if line.strip()}
        plan_symbols = {i: set(re.findall(r"(?<!\d)\d{6}(?!\d)", line)) for i, line in plan.items()}
        thresholds = {
            i: {float(number) for number in re.findall(r"(?<![\d.])\d+(?:\.\d+)?(?![\d.]|\s*[%％])", line)
                if number not in plan_symbols[i]}
            for i, line in plan.items()
        }
        if not any(thresholds.values()):
            return
        with self._lock:
            ordered = set(self.orders) | {row["symbol"] for row in self._orders_in_commit.values()}
        pending = {symbol: row for symbol, row in self.candidates.items()
                   if row["evidence_status"] == "ready" and symbol not in self.decisions and symbol not in ordered}
        if not pending:
            return
        market_values = {}
        for symbol, candidate in pending.items():
            daily = candidate["daily_bars"]
            quote = candidate["live_quote"]
            values = {key: quote.get(key) for key in ("price", "low", "high", "prev_close")}
            values.update(ma20=daily["ma20"], last_close=daily["recent"][-1]["C"])
            market_values[symbol] = {key: value for key, value in values.items() if _positive(value)}
        # The model extracts existing rules without seeing prices. The runtime evaluates each comparison.
        with llm_maintenance_mode(max_tokens=3072, response_schema=_ENTRY_RULE_SCHEMA):
            raw = call(
                "在盘中报告发布前补判需要逐只摘录晨间计划中已经写明的必要入场价格条件。只摘录，不做判断。"
                "只返回 JSON 对象 {rules: [...]}。每项包括 symbol、plan_line（原文行号）、"
                "metric（原文明示的价格指标）、threshold（原文中的价格阈值，单位为元）、"
                "failure_if（指标相对阈值为 lt/lte/gt/gte 时，该必要条件即未满足）。"
                "若原文要求当日最低价进入 5.80 至 5.90 元区间，"
                "可摘录 low、5.90、gt，因为高于上限时不曾触及区间。"
                "按证券代码使用 available_metrics；指标含义见 metric_labels。"
                "有替代入场条件、只有评级、需要猜测价格指标或没有明确适用的价格阈值时，省略该股票。"
                "每只至多摘录一条，禁止复用另一只股票的规则，无需输出订单。",
                json.dumps({"plan_lines": plan, "metric_labels": _ENTRY_METRICS,
                            "available_metrics": {symbol: list(values) for symbol, values in market_values.items()}},
                           ensure_ascii=False),
            )
        check_execution_active()
        rows = _payload(raw).get("rules")
        if not isinstance(rows, list):
            return
        rows = [row for row in rows if isinstance(row, dict) and isinstance(row.get("symbol"), str)]
        counts = Counter(row["symbol"] for row in rows)
        for row in rows:
            symbol = row["symbol"]
            if symbol not in pending or counts[symbol] != 1:
                continue
            number, metric = (row.get(key) for key in ("plan_line", "metric"))
            threshold, failure_if = row.get("threshold"), row.get("failure_if")
            if (type(number) is not int or number not in plan or not isinstance(metric, str)
                    or not _positive(threshold) or not isinstance(failure_if, str)):
                continue
            if plan_symbols[number] and symbol not in plan_symbols[number]:
                continue
            if threshold not in thresholds[number]:
                continue
            value = market_values[symbol].get(metric)
            comparison = _FAILED_COMPARISONS.get(failure_if)
            if value is None or comparison is None:
                continue
            compare, relation = comparison
            if not compare(value, threshold):
                continue
            reason = f"{_ENTRY_METRICS[metric]} {value:g} 元{relation}晨间计划阈值 {threshold:g} 元"
            self.record(
                {"symbol": symbol, "outcome": "conditions_not_met", "reason": reason},
                source="candidate_assessment", excerpt=plan[number],
                basis={"metric": metric, "value": value, "threshold": threshold, "failure_if": failure_if},
            )

    def snapshot(self) -> dict:
        with self._lock:
            pending = {row["symbol"] for row in self._orders_in_commit.values()}
            return {
                "discovery_status": self.discovery_status,
                "observed_at": self.observed_at,
                "candidates": [
                    {**candidate, **self._candidate_outcome(symbol, candidate, pending)}
                    for symbol, candidate in self.candidates.items()
                ],
            }

    def _candidate_outcome(self, symbol: str, candidate: dict, pending: set[str]) -> dict:
        order = self.orders.get(symbol)
        if symbol in pending and (not order or order["outcome"] != "executed"):
            return {"outcome": "execution_unknown"}
        return order or self.decisions.get(symbol) or {
            "outcome": "decision_unrecorded" if candidate["evidence_status"] == "ready" else "data_unavailable"
        }



    def report_section(self):
        return stock_review_section(self.snapshot())


def stock_review_section(snapshot: dict):
    from trade_compass_agent.runtime.report_contract import Finding

    lines = []
    findings = []
    if snapshot["discovery_status"] == "unavailable":
        message = "盘中新候选榜单未取得"
        lines.append(f"- {message}。")
        findings.append(Finding("data", "stock_discovery_unavailable", message))
    for row in snapshot["candidates"]:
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
    """Review the entire morning list in rating order and add leading intraday discoveries."""
    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.runtime.market_stack import MarketStack
    from trade_compass_agent.runtime.tools.registry import ToolRegistry

    if execute is None:
        execute = ToolRegistry(MarketStack.from_config(config)).execute

    portfolio = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl", costs=config.trading_costs)
    held = {position.symbol for position in portfolio.positions() if position.account == "short_stock"}
    clock = now()
    plan_data = _payload(plan.get("short_stock_candidates"))
    candidate_rows = (plan_data.get("candidates") or [])[:10]
    morning = [row.get("symbol") for row in candidate_rows
               if isinstance(row, dict) and isinstance(row.get("symbol"), str)]
    ratings = {
        row["symbol"]: row["rating"] for row in (_payload(plan_data.get("l5")).get("top_signals") or [])
        if isinstance(row, dict) and isinstance(row.get("symbol"), str)
        and isinstance(row.get("rating"), str) and row["rating"] in _RATING_PRIORITY
    }
    morning.sort(key=lambda symbol: _RATING_PRIORITY.get(ratings.get(symbol), len(_RATING_PRIORITY)))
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
    analysis = plan.get("analysis")
    review = ShortStockReview("available" if flow_rows and not flow.get("error") else "unavailable",
                              evidence=evidence, observed_at=clock.isoformat(),
                              morning_analysis=analysis[:12000] if isinstance(analysis, str) else "")
    seen = set(held)
    selected = {}
    for source, symbols, limit in (("morning_screening", morning, len(morning)), ("intraday_flow", market, _FLOW_LIMIT)):
        added = 0
        for symbol in symbols:
            if not isinstance(symbol, str) or not _STOCK_CODE.fullmatch(symbol) or symbol in seen:
                continue
            seen.add(symbol)
            selected[symbol] = source
            added += 1
            if added == limit:
                break
    if not selected:
        return review

    previous, session = prev_trading_day(clock.date()), clock.date()

    def get_completed_bars(symbols, limit: int, seconds: float) -> dict:
        batch = read("batch_get_bars", {"symbols": ",".join(symbols), "timeframe": "1d",
                                      "limit": limit, "summary_only": False}, seconds)
        if batch.get("timeframe") != "1d":
            return {}
        results = _payload(batch.get("results"))
        return {symbol: result for symbol in symbols
                if (result := _completed_daily_bars(_payload(results.get(symbol)), previous, session)) is not None}

    # Some providers include today's partial bar. Request room for it and use
    # only closes through the previous session. Retry only unresolved symbols.
    completed = get_completed_bars(selected, _HISTORY + 1, 23.0)
    if missing := [symbol for symbol in selected if symbol not in completed]:
        completed.update(get_completed_bars(missing, _HISTORY + 10, 12.0))
    quotes = read("sina_realtime_quote", {"symbols": ",".join(selected)}, 6.0)
    observed_at = now()
    review.observed_at = observed_at.isoformat()
    quote_by_symbol = {row["symbol"]: row for row in quotes.get("quotes") or []
                       if isinstance(row, dict) and isinstance(row.get("symbol"), str)}
    for symbol, source in selected.items():
        daily = completed.get(symbol)
        quote = quote_by_symbol.get(symbol, {})
        valid_quote = (
            not _payload(quotes.get("_meta")).get("is_sample")
            and observed_at.date() == clock.date()
            and _dated_quote(quote, observed_at)
        )
        gaps = [label for missing, label in ((daily is None, "上一交易日有效日线"),
                                               (not valid_quote, "当轮有效实时行情")) if missing]
        candidate = {"symbol": symbol, "source": source, "evidence_status": "unavailable" if gaps else "ready"}
        if source == "morning_screening" and symbol in ratings:
            candidate["l5_rating"] = ratings[symbol]
        if gaps:
            candidate["gaps"] = gaps
        if daily is not None:
            candidate["daily_bars"] = daily
        if valid_quote:
            candidate["live_quote"] = quote
        review.candidates[symbol] = candidate
    return review
