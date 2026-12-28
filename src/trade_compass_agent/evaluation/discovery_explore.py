"""Read-only, as-of research tools. One pre-registered comparison per turn."""
from __future__ import annotations

from datetime import date
import json
from statistics import median
from typing import Literal

from pydantic import Field, model_validator

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_allocation import Allocation
from trade_compass_agent.evaluation.discovery_shadow import _numeric
from trade_compass_agent.evaluation.discovery_valuation import _Data


class Study(_Data):
    subject: str = Field(min_length=1)
    question: str = Field(min_length=1, max_length=500)
    hypothesis: str = Field(min_length=1, max_length=500)
    alternative: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def distinct(self):
        if self.hypothesis == self.alternative:
            raise ValueError("missing competing explanation")
        return self


class ResearchPlan(Allocation):
    picks: list[Study] = Field(max_length=2)


class Comparison(_Data):
    operator: Literal["ge", "le"]
    threshold: float = Field(strict=True)


class Probe(Comparison):
    tool: Literal["quarter_margin", "peer_margin", "cash_quality", "peer_growth", "multiple_change"]
    purpose: str = Field(min_length=1, max_length=500)


class FutureCheck(Comparison):
    metric: Literal["margin_pct", "cash_per_share", "eps", "cash_to_eps"]


class Step(_Data):
    action: Literal["probe", "close", "refute", "next_report"]
    reason: str = Field(min_length=1)
    risk: str = Field(min_length=1)
    evidence: list[str] = Field(min_length=1)
    probe: Probe | None = None
    future: FutureCheck | None = None

    @model_validator(mode="after")
    def consistent(self):
        if (self.action == "probe") != bool(self.probe) or (self.action == "next_report") != bool(self.future):
            raise ValueError("inconsistent research action")
        return self


class Peer(_Data):
    subject: str
    board: str
    period: date
    available: date
    revenue: float | None
    profit: float | None
    growth: float | None


def collect_peers(code, now, reports, cutoff):
    board = now[code]["BOARD_NAME"]
    result = []
    for peer, row in sorted(reports.items()):
        if peer == code or peer not in now or now[peer]["BOARD_NAME"] != board:
            continue
        dates = [row.get(k) for k in ("EITIME", "UPDATE_DATE", "NOTICE_DATE")]
        if not all(dates):
            continue
        available = max(date.fromisoformat(d[:10]) for d in dates)
        period = date.fromisoformat(row["REPORTDATE"][:10])
        if period <= available <= cutoff:
            result.append(Peer(subject=peer, board=board, period=period, available=available,
                               revenue=row.get("TOTAL_OPERATE_INCOME"), profit=row.get("PARENT_NETPROFIT"),
                               growth=row.get("YSTZ")))
    return result


def _ratio(n, d):
    return n/d if _numeric(n) and _numeric(d) and d > 0 else None


def _margin(profit, sales):
    ratio = _ratio(profit, sales)
    return None if ratio is None else ratio*100


def _difference(current, old):
    return current-old if _numeric(current) and _numeric(old) else None


def _quarter(data, peers):
    f, h = data["actual"], data["previous"]
    sales = _difference(f.get("TOTAL_OPERATE_INCOME"), h.get("TOTAL_OPERATE_INCOME"))
    profit = _difference(f.get("PARENT_NETPROFIT"), h.get("PARENT_NETPROFIT"))
    current = _margin(profit, sales)
    previous = _margin(h.get("PARENT_NETPROFIT"), h.get("TOTAL_OPERATE_INCOME"))
    return _difference(current, previous), dict(quarter_revenue=sales, quarter_profit=profit,
                                                  quarter_margin_pct=current, prior_ytd_margin_pct=previous)


def _cash(data, peers):
    f, h = data["actual"], data["previous"]
    cash = _difference(f.get("MGJYXJJE"), h.get("MGJYXJJE"))
    eps = _difference(f.get("BASIC_EPS"), h.get("BASIC_EPS"))
    return _ratio(cash, eps), dict(delta_cash_per_share=cash, delta_eps=eps, caveat="累计每股差分，股本和舍入可能影响口径")


def _industry(data, peers, *, growth=False):
    f = data["actual"]
    own = f.get("YSTZ") if growth else _margin(f.get("PARENT_NETPROFIT"), f.get("TOTAL_OPERATE_INCOME"))
    values = {r["subject"]: r["growth"] if growth else _margin(r["profit"], r["revenue"]) for r in peers}
    values = {k: v for k, v in values.items() if _numeric(v)}
    center = median(values.values()) if len(values) >= 5 else None
    return _difference(own, center), dict(issuer_pct=own, median_pct=center, peers=len(values),
                                         sample_hash=_hash(values))


def _multiple(data, peers):
    _, before, current = data["quotes"]
    a, b = before["PE_TTM"], current["PE_TTM"]
    ratio = _ratio(b, a) if _numeric(b) and b > 0 else None
    return (None if ratio is None else 100*(ratio-1)), dict(base_pe=a, current_pe=b)


TOOLS = {
    "quarter_margin": ("单季归母净利率减前期累计净利率，百分点", _quarter),
    "cash_quality": ("本期与前期的累计经营现金每股差额除以累计EPS差额，倍，分母须正", _cash),
    "peer_margin": ("累计归母净利率减已披露同行中位，百分点", _industry),
    "peer_growth": ("累计营收同比增速减已披露同行中位，百分点", lambda d, p: _industry(d, p, growth=True)),
    "multiple_change": ("含披露区间自身PE_TTM变化率，百分数，含盈利分母变化", _multiple),
}


def compare(value, op, threshold):
    if value is None:
        return "unavailable"
    return "met" if (value >= threshold if op == "ge" else value <= threshold) else "contradicted"


def future_result(test, report):
    metric = test["check"]
    eps, cash = float(report.eps), float(report.operating_cash_per_share)
    value = {"margin_pct": _margin(float(report.parent_profit), float(report.revenue)),
             "cash_per_share": cash, "eps": eps, "cash_to_eps": _ratio(cash, eps)}[metric]
    return value, compare(value, test["operator"], test["threshold"])


def packet(topic, remaining):
    investigation = topic["investigation"]
    history = investigation["history"]
    used = {entry["probe"]["tool"] for entry in history if "probe" in entry}
    left = max(0, min(remaining, 3-len(history)))
    return dict(hypothesis=investigation["hypothesis"], alternative=investigation["alternative"],
                history=history, remaining=left,
                tools={k: v[0] for k, v in TOOLS.items() if k not in used and left})


def apply_step(topic, lease, answer, source):
    """Validate ownership and charge a continuation only after a funded, unique request."""
    if not isinstance(answer, Step):
        return "invalid_step"
    investigation = topic["investigation"]
    history = investigation["history"]
    allowed = {source["id"], *(r["id"] for r in history)}
    latest = history[-1]["id"] if history else source["id"]
    if not set(answer.evidence) <= allowed or latest not in answer.evidence:
        return "invalid_reference"
    if answer.action == "refute" and not any(
            r["outcome"] == "contradicted" and r["id"] in answer.evidence for r in history):
        return "unsupported_refutation"
    if answer.probe:
        request = answer.probe
        if request.tool not in lease["research_tools"]:
            return "unfunded_or_duplicate_tool"
        data = json.loads(source["text"])
        try:
            value, detail = TOOLS[request.tool][1](data, investigation["peers"])
            outcome = compare(value, request.operator, request.threshold)
        except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
            value, detail, outcome = None, dict(error=type(exc).__name__), "execution_failed"
        history.append(dict(id=source["id"]+"/"+request.tool, probe=request.model_dump(),
                            value=value, detail=detail, outcome=outcome, reason=answer.reason,
                            risk=answer.risk, source_hash=_hash(source)))
    return None


ALLOCATE = """
从 summaries 中自主选零到 slots 个不同对象，按优先顺序分配有限的深研机会。
提出能被数据推翻的具体经营或定价假设和不同的竞争解释。小样本反馈不代表规律。
若有 feedback 必须说明是否采纳并引用至少一个键，无则空列表。不要交易或通知。
只返回 {"reason":"取舍依据","picks":[{"subject":"候选键","question":"问题","hypothesis":"主假设",
"alternative":"不同的竞争解释"}],"feedback_ids":[]}。"""

RESEARCH = """
根据 investigation 中的原始假设及竞争解释自主决定下一步。仅使用观察摘要和 history 实际返回的数据。
每次 probe 都要先写下主假设应满足的数值条件 ge(>=) 或 le(<=)，给出阈值依据及为何值得花一次额外调用。
从 tools 键中选一项，不得重复。remaining 为可追加调用上限，不必用完。工具缺失或失败不能当反证。
已有充分判断、信息价值低或无法验证时 close；明确引用 contradicted 回执才可 refute，说明否定范围。
若后续定期报告值得等待则 next_report，指定下一期累计指标的必要条件，metric 可选 margin_pct
(归母净利率百分数)、cash_per_share(经营现金元/股)、eps(元/股)、cash_to_eps(倍，正EPS)。
对照竞争解释，避免用行情证明经营判断。只引用 latest 和 history 的完整 id，必须包含最后一条 history 的 id，
无 history 则必须包含 latest。禁止交易和通知。只返回
{"action":"probe或close或refute或next_report","reason":"当前判断及依据","risk":"反证或缺口",
"evidence":["ID"],"probe":{"tool":"工具键","purpose":"检验目的及门槛依据","operator":"ge","threshold":0},
"future":{"metric":"指标键","operator":"ge","threshold":0}}。仅 probe 时填写 probe，其余为 null；
仅 next_report 时填写 future，其余为 null。"""
