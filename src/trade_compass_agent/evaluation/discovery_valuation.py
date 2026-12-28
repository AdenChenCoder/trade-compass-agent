"""Offline, anonymous valuation hypotheses with a separate Codex challenge."""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from trade_compass_agent.config import load_app_config
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_replay import ReplayCase, _SYSTEM
from trade_compass_agent.llm.providers import (
    ChatMessage, check_execution_active, create_chat_client, llm_request_deadline,
)

_ZONE = ZoneInfo("Asia/Shanghai")


class _Data(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)


class Quote(_Data):
    industry: str = Field(min_length=1)
    peer: str = Field(min_length=1)
    close: Decimal = Field(gt=0)
    pe: Decimal = Field(gt=0)
    ps: Decimal = Field(gt=0)
    history: dict[date, Decimal]


class ScopeCheck(_Data):
    window_start: date
    through: date
    unresolved_events: list[str]


class Filing(_Data):
    period: date
    revenue_yoy_pct: Decimal
    profit_yoy_pct: Decimal
    core_yoy_pct: Decimal
    ytd_core_yoy_pct: Decimal
    net_margin_pct: Decimal


class Assumption(_Data):
    sales_growth_pct: Decimal = Field(gt=-100)
    margin_pct: Decimal = Field(gt=0, le=100)
    multiple: Literal["low", "median", "high", "peer"]
    basis: str = Field(min_length=1)


class Thesis(_Data):
    subject: str = Field(min_length=1)
    driver: str = Field(min_length=1)
    stress: Assumption
    base: Assumption
    favorable: Assumption


class Proposal(_Data):
    reason: str = Field(min_length=1)
    thesis: Thesis | None


class Challenge(_Data):
    verdict: Literal["wait", "reject", "investigate"]
    weakest_assumption: str = Field(min_length=1)
    counterevidence: str = Field(min_length=1)
    pricing: str = Field(min_length=1)
    next_check: str = Field(min_length=1)
    evidence: list[str] = Field(min_length=2)


_PROPOSE = """自主选择一个盈利与价格可能存在分歧且可估值的对象，也可放弃。仅研究未来12个月。
TTM每股收入和归母净利率是价格倍数反推的近似值，假设股本不变。单季增速和利润率不等于全年。
分别提出压力、基准、有利情景。sales_growth_pct 为未来全年相对TTM收入增长百分数，margin_pct 为归母净利率百分数。
multiple 只能选 low/median/high（本股截面前正PE样本的10/50/90分位）或 peer（配对对象当期PE）。
每个 basis 说明三项假设与数据的联系及不确定性。不能直接认定历史或同业倍数合理。情景价格须严格递增。
只返回 {"reason":"与其他方向的取舍","thesis":{"subject":"代号","driver":"关键经营变量与传导路径",
"stress":{"sales_growth_pct":0,"margin_pct":1,"multiple":"low","basis":"依据"},"base":{同结构},"favorable":{同结构}}}。
示例数字仅示格式。不适用时 thesis 为 null。不要给目标价、概率或交易建议。"""

_CHALLENGE = """独立反驳上一步假设。thesis 是推断。facts 为两家公司截至当时的概览，新增 checks 是单季扣非和年初至今扣非同比。
对照归母和扣非、季度和累计、配对差异、估值锚可比性。计算表为条件价格回报，不含分红费用。
flat_pe_pct 为估值倍数不变，required_margin_pct 为选定倍数和收入下刚好支撑现价的归母净利率。
判断是否主要依赖估值抬升，指出未获证实的事实。禁止预测概率、交易建议、通知。
仅返回 {"verdict":"wait","weakest_assumption":"最弱假设","counterevidence":"针对性反证",
"pricing":"现价隐含要求及不重估对照","next_check":"可证伪的后续事实","evidence":["回执ID"]}。
引用双方各自的 quote_id 和 filing_id，共四个不同ID。证伪用 reject，待证用 wait，值得继续研究用 investigate。"""


def _number(value):
    return str(round(value, 6))


def _inputs(case):
    accepted = {("market", "quote"), ("document", "filing"), ("document", "scope_check")}
    rows = [r for r in case.snapshot() if (r.kind, r.tool) in accepted]
    index = {(r.subject, r.tool): r for r in rows}
    if len(index) != len(rows):
        raise ValueError("ambiguous active receipt")
    facts, checks, gaps = {}, {}, {}
    cutoff = case.as_of.astimezone(_ZONE).date()
    for subject in sorted({r.subject for r in rows}):
        q, f = index.get((subject, "quote")), index.get((subject, "filing"))
        if q is None or f is None:
            gaps[subject] = "missing_quote_or_filing"
            continue
        scope = index.get((subject, "scope_check"))
        if scope is None:
            gaps[subject] = "missing_scope_check"
            continue
        screen = ScopeCheck.model_validate(scope.payload)
        if screen.window_start > screen.through or screen.through >= scope.available_at.astimezone(_ZONE).date():
            raise ValueError("invalid scope window")
        if screen.through.toordinal() != cutoff.toordinal() - 1:
            gaps[subject] = "stale_scope_check"
            continue
        if screen.unresolved_events:
            gaps[subject] = "unresolved_capital_or_reporting_change"
            continue
        quote = Quote.model_validate(q.payload)
        filing = Filing.model_validate(f.payload)
        observed = q.observed_at.astimezone(_ZONE).date()
        if any(day >= observed or pe <= 0 for day, pe in quote.history.items()):
            raise ValueError("invalid historical multiple")
        if filing.period > f.observed_at.astimezone(_ZONE).date():
            raise ValueError("future filing period")
        if observed != cutoff or len(quote.history) < 20:
            gaps[subject] = "stale_quote_or_short_history"
            continue
        prices = sorted(quote.history.values())
        facts[subject] = {
            "quote_id": q.id, "filing_id": f.id, "observed_at": q.observed_at.isoformat(),
            "industry": quote.industry, "peer": quote.peer, "spot": str(quote.close),
            "pe": str(quote.pe), "ps": str(quote.ps),
            "sales_per_share": _number(quote.close / quote.ps),
            "ttm_margin_pct": _number(100 * quote.ps / quote.pe),
            "period": filing.period.isoformat(), "quarter_sales_yoy_pct": str(filing.revenue_yoy_pct),
            "quarter_profit_yoy_pct": str(filing.profit_yoy_pct),
            "quarter_margin_pct": str(filing.net_margin_pct),
            "history_count": len(prices), "history_start": min(quote.history).isoformat(),
            "history_end": max(quote.history).isoformat(),
            "anchors": {name: str(prices[(len(prices) * p - 1) // 100])
                        for name, p in (("low", 10), ("median", 50), ("high", 90))},
        }
        checks[subject] = {"quarter_core_yoy_pct": str(filing.core_yoy_pct),
                           "ytd_core_yoy_pct": str(filing.ytd_core_yoy_pct)}
    for key, row in facts.items():
        peer = facts.get(row["peer"])
        if (not peer or row["peer"] == key or peer["peer"] != key or peer["period"] != row["period"]
                or peer["observed_at"] != row["observed_at"]):
            gaps[key] = "unmatched_peer"
        else:
            row["anchors"]["peer"] = peer["pe"]
    return {k: v for k, v in facts.items() if k not in gaps}, checks, gaps


def calculate(row, thesis):
    """All price arithmetic is program-owned. Do not assign state probabilities."""
    spot, pe, ps = (Decimal(row[key]) for key in ("spot", "pe", "ps"))
    table = {}
    for name in ("stress", "base", "favorable"):
        model = getattr(thesis, name)
        multiple = Decimal(row["anchors"][model.multiple])
        sales = spot / ps * (1 + model.sales_growth_pct / 100)
        eps = sales * model.margin_pct / 100
        price = eps * multiple
        table[name] = {"multiple": str(multiple), "sales_per_share": _number(sales), "eps": _number(eps),
                       "price": _number(price), "return_pct": _number(100 * (price / spot - 1)),
                       "flat_pe_pct": _number(100 * (eps * pe / spot - 1)),
                       "required_margin_pct": _number(100 * spot / (sales * multiple))}
    if not Decimal(table["stress"]["price"]) < Decimal(table["base"]["price"]) < Decimal(table["favorable"]["price"]):
        raise ValueError("unordered scenarios")
    return table


def evaluate(case, config=None, *, factory=create_chat_client):
    facts, checks, gaps = _inputs(case)
    view = {"as_of": case.as_of.isoformat(), "facts": facts}
    scope_checks = [r.model_dump(mode="json") for r in case.snapshot()
                    if r.tool == "scope_check" and r.kind == "document"]
    result = {"view": view, "gaps": gaps, "scope_checks": scope_checks, "calls": [], "review_status": "not_reviewed",
              "snapshot_hash": _hash([r.model_dump(mode="json") for r in case.snapshot()])}
    if not facts or config is None:
        return dict(result, status="preview" if facts else "insufficient_data")
    if config.llm.provider != "codex" or not config.llm.model:
        raise ValueError("named Codex model required")

    def ask(prompt, packet, schema):
        check_execution_active()
        messages = [ChatMessage("system", _SYSTEM + "\n" + prompt),
                    ChatMessage("user", json.dumps(packet, ensure_ascii=False, sort_keys=True))]
        record = {"stage": stage, "input_hash": _hash([m.content for m in messages])}
        result["calls"].append(record)
        response = client.complete(messages, tools=[])
        check_execution_active()
        if response.provider != "codex" or response.model != config.llm.model:
            raise ValueError("wrong model")
        record.update(provider=response.provider, model=response.model, output=response.content)
        if not response.content or response.incomplete_reason or response.tool_calls:
            return None
        try:
            return schema.model_validate_json(response.content)
        except ValidationError:
            return None

    stage = "proposal"
    with TemporaryDirectory(prefix="valuation-") as tmp, llm_request_deadline(time.monotonic() + 180):
        try:
            check_execution_active()
            client = factory(replace(config, data_dir=Path(tmp) / "data", memory_dir=Path(tmp) / "memory"))
            proposal = ask(_PROPOSE, view, Proposal)
            if proposal is None:
                return dict(result, status="incomplete", stage=stage)
            result["proposal"] = proposal.model_dump(mode="json")
            thesis = proposal.thesis
            if thesis is None:
                return dict(result, status="abstained")
            key = thesis.subject
            if key not in facts:
                return dict(result, status="invalid_reference", stage=stage)
            try:
                result["table"] = calculate(facts[key], thesis)
            except ValueError:
                return dict(result, status="invalid_scenarios", stage=stage)
            pair = [key, facts[key]["peer"]]
            result["checks"] = {k: checks[k] for k in pair}
            stage = "challenge"
            packet = {"as_of": view["as_of"], "facts": {k: facts[k] for k in pair},
                      "thesis": result["proposal"]["thesis"], "table": result["table"], "checks": result["checks"]}
            challenge = ask(_CHALLENGE, packet, Challenge)
            if challenge is None:
                return dict(result, status="incomplete", stage=stage)
            expected = sorted(facts[k][field] for k in pair for field in ("quote_id", "filing_id"))
            if sorted(challenge.evidence) != expected:
                return dict(result, status="invalid_reference", stage=stage)
            return dict(result, status="evaluated", challenge=challenge.model_dump())
        except Exception as exc:
            return dict(result, status="execution_failed", stage=stage, cause=type(exc).__name__)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--run-models", action="store_true")
    args = parser.parse_args()
    if args.run_models and not args.output:
        parser.error("live evaluation requires a new output file")
    try:
        case = ReplayCase.model_validate_json(args.case.read_bytes())
        preview = evaluate(case)
        if not args.output:
            print(json.dumps(preview, ensure_ascii=False, indent=2))
            return
        with args.output.open("x", encoding="utf-8") as stream:
            result = evaluate(case, load_app_config()) if args.run_models else preview
            json.dump(result, stream, ensure_ascii=False, indent=2)
    except (OSError, ValueError) as exc:
        parser.error(f"invalid case, configuration or output ({type(exc).__name__})")
    print(result["status"])
    if result["status"] not in {"preview", "abstained", "evaluated", "insufficient_data"}:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
