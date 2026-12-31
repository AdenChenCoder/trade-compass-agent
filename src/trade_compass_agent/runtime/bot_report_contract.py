"""Evidence-bound reports: source values and arithmetic are owned by the runtime.

This module does not infer facts from prose. A report selects typed observations
and operations; the renderer supplies their identities, values, dates and units.
Free-form reasoning is reviewed separately and cannot rewrite observations.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import cached_property
from string import punctuation
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from trade_compass_agent.data.metadata import EvidenceStatus, evidence_status

MONEY_SCALES = {"元": 1, "万元": 10000, "亿元": 100000000}
_MARKDOWN_ESCAPES = str.maketrans({char: "\\" + char for char in punctuation})

SECTION_LABELS = {"overview": "概览", "market": "市场", "positions": "持仓",
                  "assessment": "研判", "plan": "条件计划", "execution": "执行记录",
                  "gaps": "待核实事项", "exposure": "组合暴露", "constraints": "约束条件",
                  "vetoes": "否决事项", "risk_actions": "风险应对"}
Section = Literal["overview", "market", "positions", "assessment", "plan", "execution", "gaps",
                  "exposure", "constraints", "vetoes", "risk_actions"]


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(min_length=1, max_length=80)
    section: Section


class Observation(Item):
    type: Literal["fact"]
    ref: str = Field(description="引用事实目录id或已绑定的事实/计算条目id，不得循环引用")


class HistoricalExcerpt(Item):
    type: Literal["historical_excerpt"]
    ref: str = Field(description="引用获批既有报告原文的事实目录 id")
    quote: str = Field(min_length=1, max_length=3000, description="逐字复制该报告的一段连续原文")

    def literal(self):
        """Keep exact source lines inert even if the original contains Markdown fences."""
        longest = max(map(len, re.findall(r"~+", self.quote)), default=0)
        fence = "~" * max(3, longest+1)
        ending = "" if self.quote.endswith("\n") else "\n"
        return f"{fence}\n{self.quote}{ending}{fence}"


class PdfExcerpt(Item):
    type: Literal["pdf_excerpt"]
    ref: str = Field(description="所引用的 PDF 原件页的目录 id")
    start_line: int = Field(ge=1, description="原文开始行号，包含本行")
    end_line: int = Field(ge=1, description="原文结束行号，包含本行")


class Calculation(Item):
    type: Literal["calculation"]
    operation: Literal["sum", "difference", "change_pct", "share_pct", "ratio_pct", "compare"]
    refs: list[str] = Field(min_length=2, max_length=30, description="引用事实目录id或已绑定的事实/计算条目id；不得循环引用")


class Condition(Item):
    type: Literal["condition"]
    ref: str = Field(description="事实目录id或已绑定的事实/计算条目id")
    comparison: Literal["lt", "le", "gt", "ge"]
    threshold: str = Field(min_length=1, max_length=40)
    unit: str
    action: Literal["review", "consider_buy", "consider_sell", "wait"]
    quantity: int | None = Field(default=None, gt=0)


class Inference(Item):
    type: Literal["inference"]
    text: str = Field(min_length=1, max_length=2500)
    refs: list[str] = Field(min_length=1, max_length=20, description="引用事实目录id或已绑定的事实/计算条目id")


class Gap(Item):
    type: Literal["gap"]
    text: str = Field(min_length=1, max_length=1000)


ReportItem = Annotated[Observation | HistoricalExcerpt | PdfExcerpt | Calculation | Condition | Inference | Gap,
                       Field(discriminator="type")]


class ReportDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1]
    items: list[ReportItem] = Field(max_length=120)


@dataclass(frozen=True)
class Finding:
    category: str
    code: str
    message: str
    item_id: str = ""
    sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class Fact:
    id: str
    receipt_id: str
    pointer: str
    subject: str
    account: str
    metric: str
    label: str
    value: str
    unit: str
    observed_at: str | None
    kind: str
    source: str
    entity: str = ""
    timeframe: str = ""
    scope: str = ""
    # A producer may permit decimal display of a computed result. Source
    # observations remain exact by default; the underlying value never changes.
    display_decimals: int | None = None

    def __post_init__(self):
        if self.display_decimals is not None and (
            type(self.display_decimals) is not int or not 1 <= self.display_decimals <= 8
            or self.kind != "percentage" or self.unit != "%"
        ):
            raise ValueError("显示精度仅适用于已声明的百分比计算结果")

    @property
    def historical_report_quote(self) -> bool:
        return self.kind == "quotation" and bool(json.loads(self.scope or "{}").get("bot_artifact_id"))

    @property
    def study_source(self) -> str:
        return json.loads(self.scope or "{}").get("study_source", "") if self.kind == "quotation" else ""

    @property
    def pdf_page(self) -> dict | None:
        return json.loads(self.scope or "{}").get("pdf_page") if self.kind == "quotation" else None

    @property
    def pdf_document_text(self) -> bool:
        return self.kind == "quotation" and bool(json.loads(self.scope or "{}").get("pdf_document_text"))

    @property
    def pdf_table_lines(self) -> list[int]:
        return json.loads(self.scope or "{}").get("pdf_table_lines", [])

    def matches_display_value(self, stated: Decimal) -> bool:
        if self.display_decimals is None:
            return False
        actual = _number(self.value)
        places = -stated.as_tuple().exponent
        # Do not turn nonzero results into zero or accept coarse integer claims.
        # Finer-than-source precision cannot round a different value into truth.
        if not stated or places < 1 or places >= -actual.as_tuple().exponent:
            return False
        try:
            return actual.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP) == stated
        except InvalidOperation:
            return False

    def display_value(self) -> str:
        if self.display_decimals is None:
            return self.value
        actual = _number(self.value)
        try:
            shown = actual.quantize(Decimal(1).scaleb(-self.display_decimals), rounding=ROUND_HALF_UP)
        except InvalidOperation:
            return self.value
        # Preserve small nonzero results rather than presenting them as zero.
        return self.value if actual and not shown else format(shown, "f")

    def _reference_parts(self) -> tuple[str, str, str]:
        owner = self.entity or self.subject or "source"
        if self.account:
            owner += f"({self.account})"
        return owner, self.metric, self.observed_at or self.timeframe or "undated"

    @property
    def identity_reference(self) -> str:
        """Runtime-owned identity, never parsed from the author's item name."""
        return "::".join(self._reference_parts())

    @property
    def reference(self) -> str:
        """The full legacy address also disambiguates source and scope."""
        return f"{self.identity_reference}::{self.id}"

    @property
    def compact_reference(self) -> str:
        owner, metric, stamp = self._reference_parts()
        try:
            stamp = date.fromisoformat(stamp).strftime("%Y%m%d")
        except ValueError:
            pass  # Timestamps and fiscal periods keep their original precision.
        return f"{owner}/{metric}@{stamp}"

    def normalize_quantity(self, value: Decimal, unit: str) -> Decimal | None:
        """Normalize an explicit quantity in this field's known dimension.

        A price field is already per instrument unit: a currency-only quote may
        inherit its known share/fund-unit basis. Amount fields cannot do this.
        Explicit conflicting bases and non-currency dimensions never coerce.
        """
        if self.kind == "parameter":
            # Named calculator settings (window=5) have an intrinsic dimension.
            # This never grants missing units to prices, returns or balances.
            if not unit or (self.unit == "个交易日" and unit in {"日", "交易日", "个交易日"}):
                return value
        if self.kind == "count" and not unit and self.unit in {"个", "根", "条", "次", "笔", "只", "家"}:
            # A registered cardinality is a scalar (bar_count=46). Its noun
            # labels what was counted; it is not a price/amount/share scale.
            # Unknown dimensions and malformed non-cardinal source values do
            # not gain this interpretation. Explicit units still compare below.
            try:
                actual = _number(self.value)
                if actual >= 0 and actual == actual.to_integral_value():
                    return value
            except ValueError:
                return None
        if unit == self.unit:
            return value
        money_scales = MONEY_SCALES
        currency, _, basis = self.unit.partition("/")
        stated_currency, _, stated_basis = unit.partition("/")
        if currency not in money_scales or stated_currency not in money_scales:
            return None
        if basis and not stated_basis and self.kind in {"price", "cost", "entry", "exit", "moving_average"}:
            stated_basis = basis
        if basis != stated_basis:
            return None
        return value * money_scales[stated_currency] / money_scales[currency]

    def display(self, *, account_label: str = "") -> str:
        stamp = self.observed_at or "时点未提供"
        details = json.loads(self.scope) if self.scope else {}
        account = " ".join(account_label.split()).translate(_MARKDOWN_ESCAPES) or self.account
        context = " · ".join(x for x in (self.subject, account) if x)
        source = {"builtin.scan_portfolio_exits": "模拟账户持仓", "sina_realtime_quote": "新浪行情",
                  "bot_read_portfolio_snapshot": "本机模拟账本"}.get(self.source, self.source)
        if source == "本机模拟账本" and (timestamp := observation_time(self.observed_at)) and len(timestamp) > 10:
            local = datetime.fromisoformat(timestamp).astimezone(ZoneInfo("Asia/Shanghai"))
            stamp = local.strftime("%Y-%m-%d %H:%M:%S（上海）")
        if published_at := details.get("published_at"):
            stamp = published_at
        if origin := details.get("cached_bar_source"):
            source = f"{origin} · 缓存"
        if self.source == "bot_inspect_pdf_source" and (cell := details.get("pdf_cell")):
            stamp = f"原件第 {cell['page']} 页"
            source = "已上传的 PDF"
        if self.metric.startswith("calendar_") and details.get("url"):
            source = f"[{source}]({details.pop('url')})"
        if details.get("price_type") == "regular_close" and self.source == "Tushare Pro":
            if self.observed_at and details.get("market_date") == self.observed_at:
                stamp = f"{details.pop('market_date')} 美东交易日"
            if details.get("url"):
                source = f"[{source} 日线]({details.pop('url')})"
        labels = {"timeframe": "周期", "adjustment": "复权口径", "classification": "分类来源",
                  "url": "来源地址", "market_date": "市场日期", "category": "资金类别",
                  "report_period": "报告期", "fiscal_period": "报告期"}
        notes = [f"{labels[k]}：{v}" for k, v in details.items() if k in labels and v != ""]
        if details.get("price_type") == "latest_quote":
            notes.append("最新报价快照")
        if details.get("adjusted") is not None:
            notes.append("复权数据" if details["adjusted"] else "未复权数据")
        basis = details.get("volume_basis")
        if isinstance(basis, dict):
            notes.append(f"窗口{basis.get('window_start', '?')}至{basis.get('window_end', '?')}，"
                         f"{basis.get('bar_count', '?')}根K线，"
                         + ("包含当期" if basis.get("includes_current_bar") is True else "当期是否计入未确认"))
        if details.get("pnl_basis", details.get("realized_pnl_basis")) == "fifo_after_entry_and_exit_fees":
            notes.append("FIFO净结算，已扣分摊买卖费用")
        scope = "；" + "；".join(notes) if notes else ""
        return f"{context + '：' if context else ''}{self.label} {self.display_value()}{self.unit}（{stamp}{scope}；{source}）"


# These are producer field contracts, not phrases recognized in generated prose.
# Unknown fields remain in the raw receipt; they cannot be silently promoted to
# a numeric fact with a guessed unit or business meaning.
FIELDS = {
    "name": ("名称", "", "identity"), "symbol": ("代码", "", "identity"),
    "price": ("报价", "元/股", "price"), "last_price": ("持仓估值价", "元/股", "price"),
    "avg_cost": ("持仓成本价", "元/股", "cost"), "entry": ("买入成交价", "元/股", "entry"),
    "exit": ("卖出成交价", "元/股", "exit"), "open": ("开盘价", "元/股", "price"),
    "high": ("最高价", "元/股", "price"), "low": ("最低价", "元/股", "price"),
    "close": ("收盘价", "元/股", "price"), "prev_close": ("前收盘价", "元/股", "price"),
    "quantity": ("数量", "股", "quantity"), "volume": ("成交量", "", "volume"),
    "market_value": ("持仓市值", "元", "money"), "cost_basis": ("持仓成本", "元", "money"),
    "unrealized_pnl": ("浮动盈亏", "元", "money"), "realized_pnl": ("已实现净盈亏", "元", "settlement"),
    "pnl": ("结算净盈亏", "元", "settlement"), "fees": ("费用", "元", "money"),
    "available_cash": ("可用现金", "元", "cash"), "capital": ("账户额度", "元", "capital"),
    "total_account_capital": ("账户总额度", "元", "capital"),
    "account_capital": ("账户额度", "元", "capital"),
    "total_market_value": ("总持仓市值", "元", "money"),
    "total_available_cash": ("总可用现金", "元", "cash"),
    "total_trade_count": ("本地账本成交总数", "笔", "count"),
    "total_positions": ("持仓数", "只", "count"),
    "account_capital_pct": ("占账户额度比例", "%", "percentage"),
    "total_capital_pct": ("占全部账户额度比例", "%", "percentage"),
    "invested_mix_pct": ("占已投资市值比例", "%", "percentage"),
    "net_inflow_yi": ("净流入", "亿元", "flow"),
    "pnl_pct": ("持仓盈亏比例", "%", "percentage"), "change_pct": ("涨跌幅", "%", "percentage"),
    "turnover_pct": ("换手率", "%", "percentage"),
    "volume_ratio": ("量比", "倍", "ratio"), "current_rsi": ("RSI", "", "indicator"),
    "pe_ttm": ("市盈率TTM", "倍", "ratio"), "pb": ("市净率", "倍", "ratio"),
    "roe": ("净资产收益率", "%", "percentage"),
    "macd": ("MACD", "", "indicator"), "signal": ("信号线", "", "indicator"),
    "histogram": ("MACD柱", "", "indicator"),
    "upper": ("布林上轨", "元/股", "moving_average"),
    "middle": ("布林中轨", "元/股", "moving_average"),
    "lower": ("布林下轨", "元/股", "moving_average"),
    "current_volume": ("当期成交量", "", "volume"),
    "avg_volume": ("窗口平均成交量", "", "volume"),
    "count": ("返回数量", "条", "count"), "returned_count": ("返回明细数量", "条", "count"),
    "position_count": ("持仓数", "只", "count"),
    "title": ("来源标题", "", "quotation"), "content": ("来源原文", "", "quotation"),
    "snippet": ("来源摘要", "", "quotation"), "excerpt": ("来源原文", "", "quotation"),
    "text": ("来源原文", "", "quotation"),
}
EVIDENCE_TOOLS = frozenset({
    "analyze_portfolio", "bot_read_portfolio_snapshot", "get_bars", "batch_get_bars", "sina_realtime_quote",
    "premarket_us_index_closes",
    "get_market_pulse", "get_market_constraints", "get_fund_flow", "get_chip_distribution",
    "get_fundamentals", "batch_get_fundamentals", "compute_ma", "compute_macd", "compute_rsi",
    "compute_bollinger", "compute_volume_ratio", "fetch_url", "bot_inspect_pdf_source", "web_search", "search_market_flash",
    "search_stock_news", "batch_search_news", "search_announcements", "search_concept_boards", "get_events",
})
PORTFOLIO_OPERATIONS = {"builtin.check_positions", "builtin.refresh_market_prices", "builtin.scan_portfolio_exits"}
PORTFOLIO_SNAPSHOT_TOOLS = PORTFOLIO_OPERATIONS | {"analyze_portfolio", "bot_read_portfolio_snapshot"}
_NON_OBSERVATIONS = {"query", "arguments", "params", "prompt", "analysis", "summary",
                     "reasoning", "warnings", "error", "retry_hint", "hint", "note",
                     "interpretation", "task", "available", "_meta", "metadata"}


def _number(value) -> Decimal:
    if isinstance(value, bool):
        raise ValueError("布尔值不是数值")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("数值格式无效") from exc
    if not result.is_finite():
        raise ValueError("数值不可用")
    return result


def _pointer(token) -> str:
    return str(token).replace("~", "~0").replace("/", "~1")


def observation_time(value, zone="Asia/Shanghai"):
    """Normalize observations, without promoting request times to observations."""
    if not isinstance(value, str):
        return None
    try:
        if len(value) == 10:
            return date.fromisoformat(value).isoformat()
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=ZoneInfo(zone))
        return stamp.astimezone(timezone.utc).isoformat()
    except (ValueError, KeyError):
        return None


@dataclass
class EvidenceCatalog:
    facts: dict[str, Fact] = field(default_factory=dict)
    receipts: list[dict] = field(default_factory=list)
    derived: dict[str, Fact] = field(default_factory=dict)
    reference_bindings: dict[str, str] = field(default_factory=dict)

    @cached_property
    def model_references(self) -> dict[str, str]:
        counts = Counter(fact.compact_reference for fact in self.facts.values())
        # A short identity is safe only when it selects exactly one owned fact.
        # Preserve source disambiguation rather than picking an arbitrary row.
        return {fact.id: fact.compact_reference if counts[fact.compact_reference] == 1 else fact.reference
                for fact in self.facts.values()}

    @cached_property
    def fact_references(self) -> dict[str, str]:
        # Source facts are populated before the catalog is exposed and remain
        # immutable during publication. Derived aliases have a separate owner.
        # A Bot source ID is an address for one read-back quotation.
        # Conflicting receipts require explicit disambiguation.
        note_refs: dict[str, list[str]] = {}
        for fact in self.facts.values():
            if fact.kind == "quotation" and fact.scope:
                source_id = json.loads(fact.scope).get("bot_source_id")
                if source_id and not fact.pdf_page:
                    note_refs.setdefault(source_id, []).append(fact.id)
        return {
            **{fact.reference: fact.id for fact in self.facts.values()},
            **{reference: canonical for canonical, reference in self.model_references.items()},
            **{source_id: matches[0] for source_id, matches in note_refs.items() if len(matches) == 1},
        }

    @classmethod
    def build(cls, tool_results, *, run_scope: str, study_sources: dict[str, str] | None = None):
        catalog = cls()
        tool_results = list(tool_results)
        from trade_compass_agent.runtime.bot_report_execution import execution_evidence
        executions = execution_evidence(tool_results)
        for index, (tool, raw) in enumerate(tool_results):
            try:
                data = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            digest = hashlib.sha256(raw.encode()).hexdigest()
            rid = hashlib.sha256(f"{run_scope}:{index}:{tool}:{digest}".encode()).hexdigest()[:24]
            catalog.receipts.append({"id": rid, "tool": tool, "sha256": digest, "result": raw})
            if tool in {"dispatch_specialists", "dispatch_subagents"}:
                from trade_compass_agent.runtime.specialists.multi_agent.evidence import nested_research_receipts
                from trade_compass_agent.runtime.tool_receipts import dispatched_receipts

                receipts = dispatched_receipts if tool == "dispatch_subagents" else nested_research_receipts
                nested = cls.build(receipts(data), run_scope=rid)
                catalog.facts.update(nested.facts)
                catalog.receipts.extend(nested.receipts)
            if tool == "task_run_ledger":
                catalog._ledger(data, rid)
            if tool == "workflow_research_output":
                from trade_compass_agent.runtime.workflows.observations import research_output_facts
                catalog.facts.update({fact.id: fact for fact in research_output_facts(data, rid)})
            if tool == "premarket_corporate_calendar":
                from trade_compass_agent.data.corporate_calendar import calendar_facts
                catalog.facts.update({fact.id: fact for fact in calendar_facts(data, rid)})
            if tool == "builtin.check_global_markets" and isinstance(data.get("data"), dict):
                snapshot = data["data"].get("us_index_snapshot")
                if isinstance(snapshot, dict):
                    catalog._visit(snapshot, {}, "/data/us_index_snapshot", rid, "sina_realtime_quote")
                closes = data["data"].get("us_index_closes")
                if isinstance(closes, dict):
                    from trade_compass_agent.data.premarket_indices import US_INDEX_CLOSE_TOOL

                    catalog._visit(closes, {}, "/data/us_index_closes", rid, US_INDEX_CLOSE_TOOL)
            if tool in {"user_statement", "bot_read_source"} and isinstance(data.get("content"), str):
                fid = hashlib.sha256((rid + "/content").encode()).hexdigest()[:24]
                is_source = tool == "bot_read_source" and data.get("authority") == "evidence"
                source_id = data.get("id") if tool == "bot_read_source" else None
                source_scope = {"bot_source_id": source_id} if (
                    isinstance(source_id, str) and len(source_id) == 32
                    and all(char in "0123456789abcdef" for char in source_id)
                ) else {}
                # Client-supplied collections and logical IDs cannot establish a handoff.
                if (source_scope and is_source and study_sources and source_id in study_sources
                        and data.get("logical_id") == study_sources[source_id]
                        and data.get("collection") == "discovery_reference" and data.get("media_type") == "text/plain"
                        and isinstance(data.get("name"), str)):
                    source_scope["study_source"] = " ".join(data["name"].split())
                if is_source and data.get("media_type") == "application/pdf":
                    source_scope["pdf_document_text"] = True
                    if isinstance(data.get("extraction"), dict):
                        catalog._pdf_pages(data["extraction"], rid, tool, source_id=source_id,
                                           name=data.get("name"), path="/extraction")
                catalog.facts[fid] = Fact(fid, rid, "/content", "来源资料" if is_source else "用户提供",
                    "", "content", "原文摘录" if is_source else "原始陈述", data["content"], "", None, "quotation",
                    "资料原文（未独立核实）" if is_source else "用户陈述（未独立核实）",
                    scope=json.dumps(source_scope) if source_scope else "")
            if (tool == "bot_read_artifact" and data.get("verified_artifact") is True and data.get("authority") == "evidence"
                    and isinstance(data.get("content"), str) and isinstance(data.get("id"), str)):
                fid = hashlib.sha256((rid + "/content").encode()).hexdigest()[:24]
                scope = json.dumps({"bot_artifact_id": data["id"], "publication_sha256": data.get("publication_sha256")})
                catalog.facts[fid] = Fact(fid, rid, "/content", "既有研究成果", "", "content", "报告原文",
                                          data["content"], "", None, "quotation", "既有已核验报告", scope=scope)
            if tool == "bot_run_experiment":
                from trade_compass_agent.bots.evidence import experiment_facts
                catalog.facts.update({fact.id: fact for fact in experiment_facts(data, rid)})
            if tool in {"bot_create_lab", "bot_trade_lab", "bot_read_lab"}:
                from trade_compass_agent.bots.evidence import lab_facts
                catalog.facts.update({fact.id: fact for fact in lab_facts(tool, data, rid)})
            if tool == "bot_read_work_events":
                from trade_compass_agent.bots.evidence import work_event_facts
                catalog.facts.update({fact.id: fact for fact in work_event_facts(data, rid)})
            if tool in {"bot_read_watchlists_and_catalysts", "bot_read_signal_evaluations"}:
                from trade_compass_agent.bots.evidence import scoped_signal_and_watchlist_facts
                catalog.facts.update({fact.id: fact for fact in scoped_signal_and_watchlist_facts(tool, data, rid)})
            if tool in {"place_paper_trade", "batch_paper_trades"}:
                for position, record in enumerate(executions.records):
                    if record.get("trade") and record["receipt_index"] == index:
                        catalog._visit({**record["trade"], **record.get("settlement", {})}, {}, f"/confirmed_trades/{position}", rid, tool)

            if tool in PORTFOLIO_OPERATIONS and isinstance(data.get("data"), dict):
                catalog._visit(data["data"], {}, "/data", rid, tool)
            if tool in EVIDENCE_TOOLS:
                catalog._visit(data, {}, "", rid, tool)
        unique = {}
        for fact in catalog.facts.values():
            identity = tuple(value for key, value in asdict(fact).items() if key not in {"id", "receipt_id", "pointer"})
            unique.setdefault(identity, fact)
        catalog.facts = {fact.id: fact for fact in unique.values()}
        return catalog

    def _ledger(self, data, rid):
        if data.get("available") is not True:
            return
        period = f"{data.get('from_date', '?')}至{data.get('through_date', '?')}"
        def add(pointer, value, label, unit="次", kind="count"):
            if kind == "count":
                try:
                    _number(value)
                except ValueError:
                    return
            fid = hashlib.sha256((rid + pointer).encode()).hexdigest()[:24]
            self.facts[fid] = Fact(fid, rid, pointer, period, "", pointer, label, str(value), unit,
                                  None, kind, "任务运行台账")
        add("/total_runs", data.get("total_runs"), "任务运行总数")
        states = {"completed": "已完成", "degraded": "部分完成", "failed": "失败", "skipped": "已跳过",
                  "running": "运行中", "queued": "等待中"}
        for status, count in data.get("status_counts", {}).items():
            if status in states:
                add(f"/status_counts/{status}", count, states[status])
        for trigger, count in data.get("by_trigger", {}).items():
            if isinstance(count, (int, float)):
                add(f"/by_trigger/{_pointer(trigger)}", count, f"触发方式{trigger}")
        for index, row in enumerate(data.get("recent_runs", [])):
            if isinstance(row, dict) and row.get("error"):
                add(f"/recent_runs/{index}/error", row["error"],
                    f"{row.get('job_id')}（{row.get('started_at')}）原始失败原因", "", "quotation")

    def _pdf_financials(self, packet, rid, tool):
        # Normalize only the reader's table cells, using its issuer, header, unit
        # and document-hash contract. The report model supplies none of these.
        from trade_compass_agent.runtime.pdf_metrics import financial_table_facts
        from trade_compass_agent.runtime.report_metrics import _period_label
        rows, _ = financial_table_facts(packet)
        tables = {(page["page"], table["index"]): f"/pdf_evidence/pages/{p}/tables/{t}"
                  for p, page in enumerate(packet.get("pages", []))
                  for t, table in enumerate(page.get("tables", []))}
        for index, row in enumerate(rows):
            if not row.get("symbol") or not row.get("period") or row["kind"] not in {"amount", "yoy", "share", "count"}:
                continue
            unit = {"amount": "元", "yoy": "%", "share": "%", "count": "家"}[row["kind"]]
            scope = {"fiscal_period": row["period"], "metric_kind": row["kind"], "url": row.get("source"),
                     "pdf_cell": {k: row[k] for k in ("page", "table", "row", "column", "bbox", "source_sha256",
                        "header_ref", "unit_ref", "identity_ref", "calculation", "operands", "operand_refs") if k in row}}
            if tool == "bot_inspect_pdf_source" and packet.get("source_id"):
                scope["bot_source_id"] = packet["source_id"]
            if row.get("share_basis"):
                scope["share_basis"] = row["share_basis"]
            pointer = tables[(row["page"], row["table"])] + f"/rows/{row['row'] - 1}/{row['column'] - 1}"
            fid = hashlib.sha256(f"{rid}:{pointer}:{index}".encode()).hexdigest()[:24]
            self.facts[fid] = Fact(fid, rid, pointer, row["symbol"], "", row["metric"],
                _period_label(row["period"]) + row["metric"] + ("同比" if row["kind"] == "yoy" else ""),
                str(_number(row["value"])), unit, None,
                {"amount": "money", "yoy": "percentage", "share": "percentage", "count": "count"}[row["kind"]],
                tool, row["symbol"], "", json.dumps(scope, ensure_ascii=False))

    def _pdf_pages(self, packet, rid, tool, *, source_id, name, path):
        from trade_compass_agent.runtime.pdf_evidence import table_text_lines

        digest = packet.get("sha256")
        if (packet.get("status") not in {"extracted", "partial"} or not isinstance(digest, str)
                or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest)
                or not isinstance(source_id, str) or len(source_id) != 32
                or any(char not in "0123456789abcdef" for char in source_id)):
            return
        subject = " ".join(name.splitlines()).strip() if isinstance(name, str) else ""
        for index, page in enumerate(packet.get("pages", [])):
            if not isinstance(page, dict):
                continue
            number, text = page.get("page"), page.get("text")
            if type(number) is not int or number < 1 or not isinstance(text, str) or not text.strip():
                continue
            pointer = f"{path}/pages/{index}/text"
            fid = hashlib.sha256((rid + pointer).encode()).hexdigest()[:24]
            scope = {"bot_source_id": source_id, "pdf_page": {"page": number, "source_sha256": digest},
                     "pdf_table_lines": sorted(table_text_lines(page))}
            self.facts[fid] = Fact(fid, rid, pointer, subject or "已上传的 PDF", "", "text",
                                   f"原件第 {number} 页", text, "", None, "quotation", tool,
                                   scope=json.dumps(scope, ensure_ascii=False))

    def _visit(self, value, inherited, path, rid, tool):
        if isinstance(value, list):
            for i, item in enumerate(value):
                self._visit(item, inherited, f"{path}/{i}", rid, tool)
            return
        if not isinstance(value, dict):
            return
        meta = value.get("_meta") if isinstance(value.get("_meta"), dict) else {}
        if evidence_status(value) is not EvidenceStatus.AVAILABLE:
            return
        scoped_portfolio = tool == "bot_read_portfolio_snapshot" and not path
        if scoped_portfolio:
            from trade_compass_agent.bots.evidence import portfolio_position_count

            if position_count := portfolio_position_count(value, rid):
                self.facts[position_count.id] = position_count
        if tool in {"fetch_url", "bot_inspect_pdf_source"} and not path and isinstance(value.get("pdf_evidence"), dict):
            packet = value["pdf_evidence"]
            self._pdf_financials(packet, rid, tool)
            if tool == "bot_inspect_pdf_source":
                self._pdf_pages(packet, rid, tool, source_id=packet.get("source_id"), name=packet.get("name"), path="/pdf_evidence")
        context = {**inherited}
        if tool in PORTFOLIO_SNAPSHOT_TOOLS and "/account_balances/" in path:
            context["account"] = value.get("id", context.get("account", ""))
        for key in ("symbol", "name", "account", "timeframe", "volume_unit", "price_unit", "url", "adjustment", "classification", "provider"):
            if isinstance(value.get(key), str):
                context[key] = value[key]
        if meta.get("volume_unit"):
            context["volume_unit"] = meta["volume_unit"]
        if meta.get("adjustment"):
            context["adjustment"] = meta["adjustment"]
        # The pulse timestamp describes generation, whereas index rows carry
        # their own observation date. A sector row must not inherit that date.
        time_fields = () if tool == "get_market_pulse" and not path else ("as_of", "closed_at", "timestamp", "date", "published_date")
        stamp = next((value[k] for k in time_fields
                      if isinstance(value.get(k), str)), None)
        stamp = stamp or meta.get("data_as_of") or meta.get("as_of")
        if stamp == value.get("date") and value.get("time") and "T" not in str(stamp):
            stamp = f"{stamp}T{value['time']}"
        # New daily receipts carry the market session date alongside the timestamp.
        # Older receipts keep their original addresses when rebuilt.
        trade_date = value.get("trade_date")
        if (tool == "get_bars" and path.startswith("/bars/") and context.get("timeframe") == "1d"
                and isinstance(trade_date, str) and len(trade_date) == 10 and observation_time(trade_date)):
            stamp = trade_date
        published_date = value.get("published_date")
        if (tool == "get_events" and path.startswith("/events/") and isinstance(published_date, str)
                and len(published_date) == 10 and observation_time(published_date)):
            stamp = published_date
        # Only the new news receipt fields carry the original source time.
        published_at = value.get("published_at")
        if tool in {"search_stock_news", "batch_search_news"} and observation_time(published_at):
            stamp = published_at
            context["published_at"] = published_at
            if isinstance(value.get("source"), str) and value["source"]:
                context["provider"] = value["source"]
        if stamp:
            context["observed_at"] = observation_time(stamp, value.get("timezone") or meta.get("timezone") or "Asia/Shanghai")
        # Retrieved_at is intentionally not an observation timestamp.
        for key, item in value.items():
            pointer = f"{path}/{_pointer(key)}"
            if key in _NON_OBSERVATIONS:
                continue
            if scoped_portfolio and key == "position_count":
                continue
            if tool == "bot_inspect_pdf_source" and not path and key == "pdf_evidence":
                continue
            # batch_get_bars serializes full bars with compact field names.
            # Keep the original cell pointer while exposing canonical metrics.
            metric = ({"O": "open", "H": "high", "L": "low", "C": "close", "V": "volume"}.get(key, key)
                      if tool == "batch_get_bars" and "/bars/" in path else key)
            descriptor = FIELDS.get(metric)
            if path.endswith("/ma") and key.startswith("MA") and key[2:].isdigit():
                descriptor = (key, "元/股", "moving_average")
            if descriptor and isinstance(item, (str, int, float)) and not isinstance(item, bool):
                label, unit, kind = descriptor
                if kind not in {"identity", "quotation"}:
                    try:
                        _number(item)
                    except ValueError:
                        continue
                if kind == "volume":
                    unit = {"shares": "股", "lots": "手"}.get(context.get("volume_unit"), "单位未提供")
                if kind in {"price", "moving_average"} and (context.get("price_unit") == "index_points" or path.startswith("/indices/")):
                    unit = "点"
                if kind in {"price", "cost", "entry", "exit"} and _number(item) <= 0:
                    continue
                if tool in {"place_paper_trade", "batch_paper_trades"}:
                    label = {"price": "成交价", "quantity": "成交数量"}.get(key, label)
                if tool in PORTFOLIO_SNAPSHOT_TOOLS:
                    if "/recent_trades/" in path:
                        label = {"price": "历史成交价", "quantity": "历史成交数量"}.get(key, label)
                    elif "/recent_closed_trades/" in path and key == "quantity":
                        label = "FIFO结算分配数量"
                    if kind == "settlement" and value.get("pnl_basis") != "fifo_after_entry_and_exit_fees":
                        continue
                    if metric == "account_capital_pct" and value.get("price_type") == "planning_reference":
                        label = "按收盘参考价估算的占账户额度比例"
                if key == "count":
                    if tool == "get_bars":
                        label = "取回K线数量"
                    elif tool == "get_market_pulse" and path == "/limit_up":
                        label = "涨停数量"
                if tool == "builtin.scan_portfolio_exits" and key == "position_count" and value.get("positions"):
                    label, unit = "按账户计的持仓记录", "条"
                if kind == "identity" and not str(item).strip():
                    continue
                if key in {"last_price", "market_value", "unrealized_pnl", "pnl_pct"} and value.get("price_is_fresh") is False:
                    continue
                fid = hashlib.sha256((rid + pointer).encode()).hexdigest()[:24]
                subject = " ".join(context.get(k, "") for k in ("symbol", "name")).strip()
                scope = {k: context[k] for k in ("timeframe", "adjustment", "classification", "url", "published_at")
                         if context.get(k)}
                if tool == "get_bars" and context.get("provider") == "cache" and path.startswith("/bars/"):
                    origin = value.get("source")
                    if isinstance(origin, str) and origin.strip().casefold() not in {"", "cache", "sample", "synthetic", "mock", "unknown"}:
                        scope["cached_bar_source"] = origin
                if tool == "get_fund_flow":
                    category = path.split("/")[1] if path else ""
                    if category in {"industry_flow", "concept_flow"}:
                        scope["category"] = {"industry_flow": "行业", "concept_flow": "概念"}[category]
                for k in ("adjusted", "high_low_basis", "volume_basis", "pnl_basis", "realized_pnl_basis", "price_type", "market_date", "trade_id", "entry_trade_id", "exit_trade_id"):
                    if k in value:
                        scope[k] = value[k]
                if key in {"high", "low"} and value.get("high_low_basis") == "recent_5_bars":
                    label = "最近五根K线" + label
                # Quotations retain their exact content and origin; they are not
                # parsed into numeric observations by the report composer.
                self.facts[fid] = Fact(fid, rid, pointer, subject, context.get("account", ""),
                    metric, label, str(item), unit, context.get("observed_at"), kind, context.get("provider") or tool,
                    context.get("symbol") or context.get("name", ""), context.get("timeframe", ""),
                    json.dumps(scope, ensure_ascii=False) if scope else "")
            if isinstance(item, (dict, list)):
                child_context = context
                if path == "/results" and tool in {"batch_get_bars", "batch_get_fundamentals", "batch_search_news"}:
                    child_context = {**context, "symbol": key}
                self._visit(item, child_context, pointer, rid, tool)

    def public_facts(self):
        # The field pointer/receipt hash remain in the owned artifact. Repeating
        # them (and the entity identity) in every model row can exceed the loaded
        # model's input budget even for one ordinary day's report.
        return [{key: value for key, value in asdict(fact).items()
                 if key not in {"receipt_id", "pointer", "entity", "timeframe"} and value not in ("", None)}
                for fact in self.facts.values()]

    def financial_calculations(self):
        """Supply a defined financial ratio before prose is written.

        These metric names are normalized producer fields, never words parsed
        from a draft. Require an unambiguous pair within one source/period;
        the selected report calculation still passes the ordinary validator.
        """
        groups = {}
        for fact in self.facts.values():
            if fact.kind != "money" or fact.metric not in {"经营现金流净额", "归母净利润"}:
                continue
            period = json.loads(fact.scope or "{}").get("fiscal_period")
            if not fact.entity or not period:
                continue
            key = (fact.receipt_id, fact.entity, fact.account, period)
            groups.setdefault(key, {}).setdefault(fact.metric, []).append(fact)
        calculations = []
        for (_, entity, account, period), metrics in groups.items():
            cash = metrics.get("经营现金流净额", [])
            profit = metrics.get("归母净利润", [])
            if len(cash) != 1 or len(profit) != 1:
                continue
            item = Calculation(id="financial-input", section="assessment", type="calculation",
                               operation="ratio_pct", refs=[cash[0].id, profit[0].id])
            try:
                _, trace = calculate(item, self)
            except (ValueError, InvalidOperation):
                continue
            calculations.append({"label": "经营现金流净额/归母净利润", "entity": entity,
                "account": account, "fiscal_period": period, **trace,
                "refs": [self.model_references[fact.id] for fact in (cash[0], profit[0])]})
        return calculations

    def model_table(self, *, entities: set[str] | None = None, candidates: dict[str, Fact] | None = None):
        columns = ["id", "subject", "account", "metric", "label", "value", "unit", "observed_at", "kind", "source", "scope"]
        entries = (tuple(candidates.items()) if candidates is not None else
                   (*((self.model_references[fact.id], fact) for fact in self.facts.values()), *self.derived.items()))
        if entities is not None:
            entries = tuple((key, fact) for key, fact in entries if not fact.entity or fact.entity in entities)
        if len(entries) <= 120:
            return {"fact_columns": columns, "facts": [[key if column == "id" else getattr(fact, column) for column in columns]
                    for key, fact in entries]}
        # Normalize repeated source/identity metadata without dropping any cells.
        # Every row retains its own metric, value, time and immutable reference.
        context_columns = [name for name in columns if name not in {"id", "value", "observed_at"}]
        columns = ["id", "value", "observed_at"]
        groups = {}
        for key, fact in entries:
            context = tuple(getattr(fact, name) for name in context_columns)
            group = groups.setdefault(context, {**dict(zip(context_columns, context)), "observations": []})
            group["observations"].append([key, fact.value, fact.observed_at])
        return {"fact_columns": columns, "facts": [], "fact_groups": list(groups.values())}

    def resolve(self, ref):
        if ref in self.fact_references:
            canonical = self.fact_references[ref]
            self.reference_bindings[ref] = canonical
            return self.facts[canonical]
        if ref not in self.facts and ref not in self.derived:
            raise ValueError("引用不属于本轮可核验资料")
        return self.facts.get(ref) or self.derived[ref]


def _price_change_time(fact: Fact) -> str | None:
    stamp = fact.observed_at
    if (stamp and len(stamp) > 10 and fact.timeframe == "1d"
            and fact.metric in {"open", "high", "low", "close", "prev_close"}):
        # Compare legacy daily timestamps and new trade dates on the same calendar.
        local = datetime.fromisoformat(stamp)
        if local.tzinfo is not None:
            local = local.astimezone(ZoneInfo("Asia/Shanghai"))
        return local.date().isoformat()
    return stamp


def calculate(item: Calculation, catalog: EvidenceCatalog) -> tuple[str, dict]:
    facts = [catalog.resolve(ref) for ref in item.refs]
    if len({fact.id for fact in facts}) != len(item.refs):
        raise ValueError("计算重复引用了同一数据")
    if len({f.unit for f in facts}) != 1 or any(f.unit == "单位未提供" for f in facts):
        raise ValueError("计算单位不一致或未知")
    if any(f.kind in {"identity", "quotation"} for f in facts):
        raise ValueError("计算引用必须为数值")
    refs = list(item.refs)
    price_times = []
    if item.operation == "change_pct" and len(facts) == 2:
        price_times = [_price_change_time(fact) for fact in facts]
        if all(price_times):
            if price_times[0] > price_times[1]:
                facts.reverse()
                refs.reverse()
                price_times.reverse()
        elif facts[0].kind == "exit" and facts[1].kind == "entry" and facts[0].receipt_id == facts[1].receipt_id:
            facts.reverse()
            refs.reverse()
    values = [_number(f.value) for f in facts]
    if item.operation != "sum" and len(values) != 2:
        raise ValueError("该计算需要两个操作数")
    if item.operation in {"difference", "change_pct", "compare"}:
        if not (facts[0].entity or facts[0].account) or len({(f.entity, f.account, f.timeframe, f.scope) for f in facts}) != 1:
            raise ValueError("不能混用不同标的或账户的数值")
        price_kinds = {"price", "cost", "entry", "exit", "moving_average"}
        if len({f.metric for f in facts}) != 1 and not all(f.kind in price_kinds for f in facts):
            raise ValueError("不能混用不同含义的指标")
    if item.operation in {"compare", "difference", "share_pct"}:
        if len({f.observed_at for f in facts}) != 1 or (not facts[0].observed_at and len({f.receipt_id for f in facts}) != 1):
            raise ValueError("无法确认比较数值属于同一观察时点")
    if item.operation == "sum":
        if len({(f.metric, f.observed_at, f.scope) for f in facts}) != 1 or not all(f.entity or f.account for f in facts):
            raise ValueError("合计需要同一指标和观察时点")
        if not facts[0].observed_at and len({f.receipt_id for f in facts}) != 1:
            raise ValueError("跨来源合计缺少共同观察时点")
        if len({(f.entity, f.account) for f in facts}) != len(facts):
            raise ValueError("合计重复包含同一标的或账户")
        result, label, unit = sum(values), "合计", facts[0].unit
    elif item.operation == "difference":
        result, label, unit = values[1] - values[0], "后项减前项", facts[0].unit
    elif item.operation == "ratio_pct":
        scopes = [json.loads(f.scope or "{}") for f in facts]
        periods = [scope.get("fiscal_period") for scope in scopes]
        if (not facts[0].entity or facts[0].entity != facts[1].entity
                or facts[0].account != facts[1].account
                or not periods[0] or periods[0] != periods[1]
                or any(f.kind != "money" for f in facts)):
            raise ValueError("财务比率需要同一主体、期间和单位的金额操作数")
        if values[1] <= 0:
            raise ValueError("财务比率需要明确的正数分母")
        result, label, unit = values[0] / values[1] * 100, "前项与后项之比", "%"
    elif item.operation in {"change_pct", "share_pct"}:
        denominator = values[0] if item.operation == "change_pct" else values[1]
        if denominator <= 0:
            raise ValueError("比例计算需要明确的正数分母")
        if item.operation == "share_pct":
            same_account = (facts[0].account and facts[0].account == facts[1].account
                            and facts[0].metric == "market_value" and facts[1].metric in {"capital", "account_capital"})
            whole_portfolio = (facts[0].metric == "total_market_value" and facts[1].metric == "total_account_capital"
                               and facts[0].receipt_id == facts[1].receipt_id)
            if not (same_account or whole_portfolio) or facts[0].observed_at != facts[1].observed_at:
                raise ValueError("占比计算需要同一账户和观察时点")
            result, label = values[0] / denominator * 100, "前项占后项比例"
        else:
            # A price change is not a fee-inclusive settlement return.
            if not all(f.kind in {"price", "cost", "entry", "exit"} for f in facts):
                raise ValueError("价格变动比例必须引用同一标的价格，不能替代净结算收益")
            if not (facts[0].kind == "entry" and facts[1].kind == "exit" and facts[0].receipt_id == facts[1].receipt_id):
                if not all(price_times) or price_times[0] >= price_times[1]:
                    raise ValueError("价格变动需要明确且先后有序的观察日期")
            result, label = (values[1] - values[0]) / denominator * 100, "价格变动比例（不含费用）"
        unit = "%"
    else:
        sign = "<" if values[0] < values[1] else ">" if values[0] > values[1] else "="
        return f"{facts[0].display()} {sign} {facts[1].display()}", {"result": sign, "refs": item.refs}
    rendered = format(result.quantize(Decimal("0.01")), "f")
    operands = "；".join(f.display() for f in facts)
    return f"{label}：{rendered}{unit}。依据：{operands}", {
        "operation": item.operation, "refs": refs, "result": str(result), "unit": unit}


def validate_document(document: ReportDocument, catalog: EvidenceCatalog):
    findings, rendered, traces = [], {}, {}
    catalog.derived.clear()
    ids = [item.id for item in document.items]
    source_ids = set(catalog.facts) | set(catalog.fact_references)
    # A source-owned identity may declare that same observation in a report.
    # It cannot redirect the source, or name a calculation/opinion instead.
    source_observations = {item.id for item in document.items if isinstance(item, Observation)
        and item.id in source_ids and item.ref in source_ids
        and catalog.fact_references.get(item.id, item.id) == catalog.fact_references.get(item.ref, item.ref)}
    if len(ids) != len(set(ids)) or (set(ids) & source_ids) - source_observations:
        return [Finding("report", "duplicate_item", "报告条目重复，未完成核验")], {}, {}
    bound_items = (Observation, HistoricalExcerpt, PdfExcerpt, Calculation)
    pending = {item.id: item for item in document.items if isinstance(item, bound_items)}
    # Resolve a dependency graph, not document order. Only successful arithmetic
    # becomes derived evidence; cycles and failed parents never get a value.
    while pending:
        ready = [item for item in pending.values()
                 if item.id in source_observations
                 or all(ref not in pending for ref in (item.refs if isinstance(item, Calculation) else [item.ref]))]
        if not ready:
            findings.extend(Finding("report", "invalid_evidence", "计算存在循环引用", key) for key in pending)
            break
        for item in ready:
            pending.pop(item.id)
            try:
                if isinstance(item, Observation):
                    fact = catalog.resolve(item.ref)
                    if fact.pdf_page or fact.pdf_document_text:
                        raise ValueError("PDF 原文用于核对依据。财务数据须引用对应单元格，原文摘录须指定页内行号")
                    if item.id not in source_ids:
                        catalog.derived[item.id] = fact
                    if name := fact.study_source:
                        rendered[item.id] = f"复核材料 · {name.translate(_MARKDOWN_ESCAPES)}（未经独立核实）"
                    else:
                        rendered[item.id] = fact.display()
                    continue
                if isinstance(item, HistoricalExcerpt):
                    fact = catalog.resolve(item.ref)
                    if (not (fact.historical_report_quote or fact.study_source) or not item.quote.strip()
                            or item.quote not in fact.value or item.ref in catalog.derived):
                        raise ValueError("摘录须逐字对应获批旧报告中的连续原文")
                    catalog.derived[item.id] = replace(fact, value=item.quote)
                    quote = (item.literal() if fact.study_source else
                             "\n".join(f"> {line}" for line in item.quote.splitlines()))
                    title = (f"复核材料摘录 · {fact.study_source.translate(_MARKDOWN_ESCAPES)}（未经独立核实）"
                             if fact.study_source else "旧报告原文摘录")
                    rendered[item.id] = f"{title}\n\n{quote}"
                    continue
                if isinstance(item, PdfExcerpt):
                    fact = catalog.resolve(item.ref)
                    if not (page := fact.pdf_page) or item.ref in catalog.derived:
                        raise ValueError("摘录必须引用本轮已读取的 PDF 原件页")
                    lines = fact.value.splitlines()
                    if not item.start_line <= item.end_line <= len(lines):
                        raise ValueError("摘录行号超出该页原文范围")
                    if any(item.start_line <= line <= item.end_line for line in fact.pdf_table_lines):
                        raise ValueError("表格数据须引用所需单元格。原文摘录请选择表格之外的行")
                    selected = lines[item.start_line - 1:item.end_line]
                    if not any(line.strip() for line in selected):
                        raise ValueError("选中的摘录没有可读内容")
                    catalog.derived[item.id] = replace(fact, value="\n".join(selected))
                    quote = "\n".join(f"> {line}" for line in selected)
                    rendered[item.id] = f"{fact.subject} · 原件第 {page['page']} 页\n\n{quote}"
                    continue
                rendered[item.id], trace = calculate(item, catalog)
                traces[item.id] = trace
                if trace.get("unit") is not None:
                    operands = [catalog.resolve(ref) for ref in trace["refs"]]
                    first = operands[0]
                    scope = {k: v for k, v in json.loads(first.scope or "{}").items()
                             if k not in {"pdf_cell", "metric_kind"}}
                    scope.update(calculation=item.id, operand_refs=trace["refs"])
                    same_owner = len({(f.entity, f.account) for f in operands}) == 1
                    subject = first.subject if same_owner else "、".join(dict.fromkeys(f.subject or f.account for f in operands)) + "合计"
                    observed_at = max(f.observed_at for f in operands) if item.operation == "change_pct" and all(f.observed_at for f in operands) else first.observed_at
                    catalog.derived[item.id] = Fact(item.id, first.receipt_id, "", subject, first.account if same_owner else "",
                        item.operation, "计算结果", trace["result"], trace["unit"], observed_at,
                        "ratio" if trace["unit"] == "%" else first.kind, "程序计算", first.entity if same_owner else "",
                        first.timeframe, json.dumps(scope, ensure_ascii=False))
            except (ValueError, InvalidOperation) as exc:
                findings.append(Finding("report", "invalid_evidence", str(exc), item.id))
    for item in document.items:
        try:
            if isinstance(item, bound_items):
                continue
            elif isinstance(item, Condition):
                fact = catalog.resolve(item.ref)
                threshold = fact.normalize_quantity(_number(item.threshold), item.unit)
                workflow_review = fact.kind == "workflow_count" and item.action in {"review", "wait"}
                if threshold is None or (not workflow_review and fact.kind not in {"price", "moving_average", "indicator", "ratio"}):
                    raise ValueError("计划阈值与参考指标的单位或类型不一致")
                op = {"lt": "低于", "le": "不高于", "gt": "高于", "ge": "不低于"}[item.comparison]
                action = {"review": "重新评估", "consider_buy": "评估买入", "consider_sell": "评估卖出", "wait": "继续观察"}[item.action]
                if item.quantity is not None:
                    if item.action not in {"consider_buy", "consider_sell"}:
                        raise ValueError("非买卖计划不能指定数量")
                    action += f"{item.quantity}股"
                rendered[item.id] = (f"条件计划：若{fact.subject}的{fact.label}{op}{threshold}{fact.unit}，{action}。"
                                     f"该条件不是已发生事实或已执行指令。参考：{fact.display()}")
            elif isinstance(item, Inference):
                for ref in item.refs:
                    catalog.resolve(ref)
            else:
                findings.append(Finding("data", "declared_gap", item.text, item.id))
                rendered[item.id] = "待核实：" + item.text
        except (ValueError, InvalidOperation) as exc:
            findings.append(Finding("report", "invalid_evidence", str(exc), item.id))
    return findings, rendered, traces


def render_document(document, rendered, findings, *, labels=SECTION_LABELS):
    lines, current = [], None
    by_item = {finding.item_id: finding for finding in findings if finding.item_id}
    for item in document.items:
        if item.section != current:
            current = item.section
            lines.append(f"\n## {labels[current]}\n")
        if item.id in rendered:
            lines.append(rendered[item.id] + "\n")
        elif item.id in by_item:
            lines.append("暂未形成可核实结论：" + by_item[item.id].message + "\n")
    return "\n".join(lines).strip()


def verification_result(findings, *, report="complete", execution="completed", data="available", rejected_items=(),
                        review_status="completed"):
    rows = [asdict(f) if isinstance(f, Finding) else f for f in findings]
    rows = [{**row, "sources": list(row.get("sources", []))} for row in rows]
    complete = not rows and report == "complete" and execution == "completed" and data == "available"
    result = {"schema_version": 1, "report": report, "execution": execution, "data": data,
              "status": ("not_reviewed" if review_status == "not_requested" else "complete") if complete else "incomplete",
              "review_status": review_status, "findings": rows}
    if rejected_items:
        rejected = [asdict(item) if isinstance(item, Finding) else item for item in rejected_items]
        result["rejected_items"] = [{**row, "sources": list(row.get("sources", []))} for row in rejected]
    return result


def incomplete(result):
    return bool(result) and result.get("status") not in {"complete", "not_reviewed"}


def combine_verifications(steps):
    """Aggregate typed outcomes without interpreting exception message text."""
    findings, children, rejected_items = [], {}, []
    report, execution, data = "complete", "completed", "available"
    review_status = "completed"
    for step, output in steps.items():
        payload = output.get("data") if isinstance(output.get("data"), dict) else output
        verified = payload.get("verification") or output.get("verification")
        if not isinstance(verified, dict) or not verified:
            if output.get("error") or payload.get("error"):
                verified = verification_result([Finding("execution", "step_failed", str(output.get("error") or payload["error"]))], execution="failed")
            elif output.get("degraded") or payload.get("degraded"):
                verified = verification_result([Finding("workflow", "step_incomplete", "该步骤未完整完成")], report="partial")
            else:
                continue
        children[step] = verified
        if verified.get("review_status") == "not_requested" or verified.get("status") == "not_reviewed":
            review_status = "not_requested"
        findings.extend({**row, "step_id": step} for row in verified.get("findings", []))
        rejected_items.extend({**row, "step_id": step} for row in verified.get("rejected_items", []))
        if verified.get("report") != "complete":
            report = "partial"
        if verified.get("execution") != "completed":
            execution = "incomplete"
        if verified.get("data") != "available":
            data = "insufficient"
    if not children:
        return {}
    return {**verification_result(findings, report=report, execution=execution, data=data,
                                  review_status=review_status,
                                  rejected_items=rejected_items), "steps": children}
