"""Dated, read-only facts for the scheduled weekly strategy report."""
from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from trade_compass_agent.portfolio.simulator import JsonPaperPortfolio
from trade_compass_agent.runtime.bot_report_contract import (
    Fact, Finding, Gap, Inference, Observation, ReportDocument, render_document,
)
from trade_compass_agent.runtime.weekly_exposure import exposure

LEDGER = "weekly_strategy_ledger"

COMPOSE_WEEKLY = (
    "只返回schema所示的JSON。review_refs从review_choices中选最相关的一至两项。"
    "每项已包含一条风险和一条下周复核动作；保留它们的ID即可。"
    "risks、adjustments、gaps只用于有额外资料支持的补充分析；没有依据时留空。"
    "补充研判引用supplement_refs，不复述已经列出的账本或持仓事实，不推断未经核实的市场现状。"
    "禁止提交实际或条件买卖。"
)


class WeeklyOpinion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1, max_length=320)
    refs: list[str] = Field(min_length=1, max_length=6)


class WeeklyLimit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1, max_length=320)
    refs: list[str] = Field(default_factory=list, max_length=6)


class WeeklyNarrative(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1]
    review_refs: list[str] = Field(default_factory=list, max_length=2)
    risks: list[WeeklyOpinion] = Field(default_factory=list, max_length=2)
    adjustments: list[WeeklyOpinion] = Field(default_factory=list, max_length=2)
    gaps: list[WeeklyLimit] = Field(default_factory=list, max_length=3)


def _before_cutoff(stamp, cutoff):
    if not stamp or cutoff is None:
        return False
    try:
        observed = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=cutoff.tzinfo)
    return observed < cutoff


@dataclass
class WeeklyReview:
    observations: list[Observation]
    choices: dict
    supplement_refs: frozenset[str]
    basis: dict

    @classmethod
    def from_receipt(cls, catalog, receipt, packet):
        base, options = observations(catalog, receipt["id"], packet)
        cutoff = datetime.fromisoformat(packet["cutoff"]) if packet.get("cutoff") else None
        supplement_refs = frozenset(
            catalog.model_references[fact.id] for fact in catalog.facts.values()
            if fact.receipt_id != receipt["id"] and _before_cutoff(fact.observed_at, cutoff)
        )
        return cls(base, options, supplement_refs, packet)

    def payload(self):
        schema = WeeklyNarrative.model_json_schema()
        schema["properties"]["review_refs"]["items"]["enum"] = list(self.choices)
        if self.choices:
            schema["properties"]["review_refs"]["minItems"] = 1
            schema["required"].append("review_refs")
        else:
            schema["properties"]["review_refs"].pop("items")
            schema["properties"]["review_refs"]["maxItems"] = 0
        if not self.supplement_refs:
            for name in ("risks", "adjustments", "gaps"):
                schema["properties"][name]["maxItems"] = 0
        return {
            "review_choices": [{"id": choice["key"], "risk": choice["risk"], "action": choice["action"]}
                               for choice in self.basis.get("review_choices", [])],
            "supplement_refs": sorted(self.supplement_refs),
            "schema": schema,
        }

    def document(self, proposal):
        items = list(self.observations)
        rejected = []
        for index, ref in enumerate(dict.fromkeys(proposal.review_refs)):
            if ref in self.choices:
                items.extend(self.choices[ref])
            else:
                rejected.append(Finding("analysis", "weekly_review_choice_rejected",
                                        "复核建议缺少本轮可核对的依据", f"weekly-choice-{index}"))
        for name, section, entries in (
            ("risk", "assessment", proposal.risks), ("adjustment", "risk_actions", proposal.adjustments),
            ("gap", "gaps", proposal.gaps),
        ):
            for index, entry in enumerate(entries):
                key = f"weekly-note-{name}-{index}"
                if not entry.refs or not set(entry.refs) <= self.supplement_refs:
                    rejected.append(Finding("analysis", "weekly_review_note_rejected",
                                            "补充研判没有本轮可核对的新增依据", key))
                    continue
                if name == "gap":
                    items.append(Gap(id=key, section=section, type="gap", text=entry.text))
                else:
                    items.append(Inference(id=key, section=section, type="inference", **entry.model_dump()))
        order = ("overview", "exposure", "assessment", "risk_actions", "gaps")
        items.sort(key=lambda item: order.index(item.section))
        return ReportDocument(schema_version=1, items=items), rejected

    def missing(self, published):
        if not self.basis["available"]:
            return [Finding("data", "weekly_trade_ledger_unavailable", self.basis["reason"])]
        findings = []
        if not any(all(item.id in published for item in pair) for pair in self.choices.values()):
            findings.append(Finding("report", "weekly_check_missing", "主要风险或下周复核建议尚未核对。"))
        scope = self.basis.get("exposure")
        if scope is not None and scope["state"] == "partial":
            labels = {"close": "不复权收盘价", "classification": "行业分类",
                      "fund": "基金持仓明细", "mixed_classification": "一致的行业分类口径"}
            for issue in scope["issues"]:
                holding = issue.get("holding")
                location = f"{holding}（{issue['account']}）" if holding else "组合"
                day = scope["valuation_day"]
                field = labels[issue["kind"]]
                findings.append(Finding("data", "weekly_exposure_unavailable",
                                        f"{location}未取得 {day} 可核对的{field}。"))
        return findings

    @staticmethod
    def render(document, rendered, findings):
        return render_document(document, rendered, findings, labels={
            "overview": "模拟账本", "exposure": "期末行业敞口", "assessment": "主要风险",
            "risk_actions": "下周策略调整", "gaps": "分析限制",
        })


def ledger(config, through_date):
    zone = ZoneInfo(config.scheduler.timezone)
    first = through_date - timedelta(days=6)
    end = datetime.combine(through_date + timedelta(days=1), time.min, tzinfo=zone)
    midnight = datetime.combine(first, time.min, tzinfo=zone)
    previous = midnight - timedelta(days=7)
    end = min(end, datetime.now(zone))
    if end <= midnight:
        return {"available": False, "reason": "本期账本尚未覆盖所请求的周度区间。"}
    try:
        portfolio = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl", costs=config.trading_costs)

        def local(stamp):
            return stamp.astimezone(zone) if stamp.tzinfo else stamp.replace(tzinfo=zone)

        # Retain earlier buys for FIFO matching. Exclude future rows on a
        # historical run before calculating either realized or open positions.
        trades = [replace(trade, timestamp=local(trade.timestamp)) for trade in portfolio.trades
                  if local(trade.timestamp) < end]
        holdings = defaultdict(int)
        for trade in sorted(trades, key=lambda trade: trade.timestamp):
            if trade.side not in {"buy", "sell"} or trade.quantity <= 0 or not math.isfinite(trade.price) or trade.price <= 0:
                raise ValueError("invalid ledger row")
            key = (trade.account, trade.symbol)
            holdings[key] += trade.quantity if trade.side == "buy" else -trade.quantity
            if holdings[key] < 0:
                raise ValueError("ledger sell has no matching recorded purchase")
        portfolio.trades = trades
        settled = portfolio.realized_trades()
        periods = [
            _period(trades, settled, previous, end - timedelta(days=7)),
            _period(trades, settled, midnight, end),
        ]
        positions = portfolio.positions()
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
        return {"available": False, "reason": "本地模拟成交账本暂时无法完整读取。", "cause": type(exc).__name__}
    scope = exposure(config, positions, end)
    return {
        "available": True,
        "timezone": zone.key,
        "cutoff": end.isoformat(),
        "periods": periods,
        "comparisons": {name: _trend(periods, key) for key, name in (
            ("win_rate_pct", "结算胜率"), ("payoff_ratio", "结算盈亏比"),
        )},
        "holding_count": len(positions),
        "sector_scope": "期末无持仓，持仓行业敞口为空" if not positions else None,
        "exposure": scope,
        "review_choices": _choices(periods[-1], scope),
    }


def _period(trades, settled, start, stop):
    lots = [lot for lot in settled if start <= lot.closed_at < stop]
    net = [Decimal(str(lot.pnl)) for lot in lots]
    profits = [value for value in net if value > 0]
    # The portfolio's existing payoff convention includes flat settlements
    # in the non-winning sample. A zero denominator has no payoff ratio.
    non_wins = [value for value in net if value <= 0]
    profit, loss = sum(profits, Decimal(0)), -sum(non_wins, Decimal(0))
    win_rate = str(Decimal(len(profits)) * 100 / len(net)) if net else None
    payoff = str((profit / len(profits) / (loss / len(non_wins))).quantize(Decimal("0.0001"))) if profits and loss else None
    return {
        "from_date": start.date().isoformat(),
        "through_date": (stop - timedelta(microseconds=1)).date().isoformat(),
        "through_exclusive": stop.isoformat(),
        "trade_count": sum(start <= trade.timestamp < stop for trade in trades),
        "settlement_count": len(net),
        "fee_drag_count": sum(lot.pnl <= 0 and Decimal(str(lot.pnl)) + Decimal(str(lot.fees)) > 0 for lot in lots),
        "win_count": len(profits),
        "non_win_count": len(non_wins),
        "win_total_after_fees": str(profit),
        "non_win_total_after_fees": str(-loss),
        "win_rate_pct": win_rate,
        "payoff_ratio": payoff,
    }


def _trend(periods, key):
    before, after = (period[key] for period in periods)
    if before is None or after is None:
        return "至少一期指标不适用，两期不可比较"
    baseline, latest = Decimal(before), Decimal(after)
    if latest == baseline:
        return "本期与前期持平"
    return "本期较前期上升" if latest > baseline else "本期较前期下降"


def _choices(period, scope):
    if period["settlement_count"] == 0:
        options = [{
            "key": "settlement_sample", "basis": ["/periods/1/settlement_count", "/periods/1/trade_count"],
            "risk": "缺少已结算样本，按本周成交活跃度评价策略容易误判，持仓期间的结果也未由这些指标衡量。",
            "action": "下周复核入场、继续观察及放弃交易时的依据，建立可对应的策略样本，待实际结算后再比较绩效。",
        }]
    else:
        options = [{
            "key": "settlement_sample", "basis": ["/periods/1/settlement_count", "/periods/1/win_count",
                                                "/periods/1/non_win_count"],
            "risk": "结算胜率和盈亏比受本期结算样本构成影响，单周结算结果外推到别的市场阶段存在误判风险。",
            "action": "下周逐笔回看结算批次，按所用策略对照盈利、非盈利与交易费用，积累同口径样本后再判断是否调整筛选条件。",
        }]
    if period["fee_drag_count"] > 0:
        options.append({
            "key": "fee_drag", "basis": ["/periods/1/fee_drag_count"],
            "risk": "本期有扣费前盈利、扣费后未盈利的结算批次。这类交易的策略优势可能不足以覆盖执行成本。",
            "action": "下周从这些批次回查费用和成交条件，对照同类信号的净结果，再复核入选条件是否需要调整。",
        })
    if scope["state"] == "verified":
        largest = scope["sectors"][0]
        options.append({
            "key": "industry_exposure", "basis": ["/exposure/valuation_day", "/exposure/sectors/0"],
            "risk": f"{largest['industry']}是期末最大的行业敞口。该行业的同向波动可能同时影响相关持仓。",
            "action": f"下周先复核{largest['industry']}持仓是否依赖同一行业驱动，并在同一估值口径下比较敞口是否继续上升。",
        })
    return options


def observations(catalog, receipt_id, packet):
    if packet.get("available") is not True:
        return [], {}
    rows = []

    def add(field, pointer, label, value, unit, kind, stamp, *, section="overview",
            subject="本地模拟账户", source="主模拟账本", target=None, scope=""):
        fact_id = hashlib.sha256((receipt_id + pointer).encode()).hexdigest()[:24]
        fact = Fact(fact_id, receipt_id, pointer, subject, "", field, label, str(value), unit,
                    stamp, kind, source, subject, "7d", scope,
                    display_decimals=2 if kind == "percentage" else None)
        catalog.facts[fact.id] = fact
        destination = rows if target is None else target
        destination.append(Observation(id=f"weekly-{fact_id}", type="fact", section=section, ref=fact.id))

    for index, period in enumerate(packet["periods"]):
        base = f"/periods/{index}"
        day = period["through_date"]
        date_range = f"{period['from_date']} 至 {day}"
        prefix = "本期" if index == 1 else "前期"
        trades, settled = period["trade_count"], period["settlement_count"]
        add("weekly_trade_count", base + "/trade_count", f"{prefix}实际成交（{date_range}）", trades, "笔", "count", day)
        add("weekly_settlement_count", base + "/settlement_count", f"{prefix}FIFO 结算（{date_range}）", settled, "批", "count", day)
        if not settled:
            add("weekly_metric_availability", base + "/settlement_count#non_applicable",
                f"{prefix}绩效口径（{date_range}）", "无结算样本，胜率和盈亏比不适用", "", "quotation", day)
            continue
        add("weekly_win_rate", base + "/win_rate_pct", f"{prefix}结算胜率（{date_range}）",
            period["win_rate_pct"], "%", "percentage", day)
        if period["payoff_ratio"] is not None:
            add("weekly_payoff_ratio", base + "/payoff_ratio", f"{prefix}结算盈亏比（{date_range}）",
                period["payoff_ratio"], "倍", "ratio", day)
        else:
            add("weekly_payoff_availability", base + "/non_win_total_after_fees#non_applicable",
                f"{prefix}盈亏比口径（{date_range}）", "缺少可计算的盈利或亏损样本，盈亏比不适用", "", "quotation", day)
    for name, comparison in packet["comparisons"].items():
        metric = "weekly_win_rate_trend" if name == "结算胜率" else "weekly_payoff_trend"
        add(metric, "/comparisons/" + name, name + "两期对照", comparison, "", "quotation",
            packet["periods"][-1]["through_date"])
    add("weekly_holdings", "/holding_count", "截至账本核对时点的持仓条目",
        packet["holding_count"], "项", "count", packet["cutoff"])
    if packet["sector_scope"]:
        add("weekly_sector_scope", "/sector_scope", "期末行业暴露",
            packet["sector_scope"], "", "quotation", packet["cutoff"], section="exposure")
    scope = packet.get("exposure") or {}
    for index, group in enumerate(scope.get("sectors", [])):
        base = f"/exposure/sectors/{index}"
        if group["share_pct"] is not None:
            label, field, unit, kind = "占期末持仓总市值", "share_pct", "%", "percentage"
        else:
            label, field, unit, kind = "已核对的持仓市值", "value", "元", "money"
        add("weekly_sector_" + field, base + "/" + field, label, group[field], unit, kind,
            scope["valuation_day"], section="exposure", subject=group["industry"],
            source=f"BaoStock 不复权收盘价 · {group['scheme']}")
    options = {}
    for index, choice in enumerate(packet.get("review_choices", [])):
        key = choice["key"]
        options[key] = []
        source = "期末持仓与行业敞口" if key == "industry_exposure" else "本期模拟账本"
        for field, section, title in (("risk", "assessment", "风险"), ("action", "risk_actions", "复核建议")):
            add(f"weekly_{key}_{field}", f"/review_choices/{index}/{field}", title,
                choice[field], "", "quotation", packet["cutoff"], section=section, source=source,
                target=options[key], scope=json.dumps({"basis_pointers": choice["basis"]}))
    return rows, options
