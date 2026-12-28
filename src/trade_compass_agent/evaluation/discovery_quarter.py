"""Separate cumulative guidance from its last quarter, using only the dated public inputs."""
from datetime import date, timedelta
from decimal import Decimal
import json

from pydantic import Field

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_shadow import _numeric
from trade_compass_agent.evaluation.discovery_valuation import _Data


def preceding(end):
    """Q1 is already a single quarter. Never subtract the preceding financial year."""
    if end.month in (6, 9, 12):
        return date(end.year, end.month-2, 1) - timedelta(days=1)


def subtract(amount, prior):
    return float(Decimal(str(amount))-Decimal(str(prior)))


class Quarter(_Data):
    subject: str
    baseline: date
    announced: date
    visible: date
    reported_yuan: float = Field(strict=True)
    low_yuan: float = Field(strict=True)
    high_yuan: float = Field(strict=True)

    def matches(self, code, end, low, high):
        return (self.subject == code and self.baseline == preceding(end)
                and self.baseline <= self.announced <= self.visible
                and self.low_yuan == subtract(low, self.reported_yuan)
                and self.high_yuan == subtract(high, self.reported_yuan))


def derive(report, code, end, day, low, high):
    base = preceding(end)
    if not report or not base or report["REPORTDATE"][:10] != str(base):
        return
    if report["SECUCODE"] != code:
        raise ValueError("different quarterly issuer")
    amount = report.get("PARENT_NETPROFIT")
    dates = [report.get(f) for f in ("NOTICE_DATE", "UPDATE_DATE", "EITIME")]
    if not _numeric(amount) or not all(dates):
        return
    announced, updated, ingested = [date.fromisoformat(value[:10]) for value in dates]
    visible = max(announced, updated, ingested)
    if min(announced, updated, ingested) < base or visible >= day:
        return
    return Quarter(subject=code, baseline=base, announced=announced, visible=visible,
                   reported_yuan=amount, low_yuan=subtract(low, amount), high_yuan=subtract(high, amount))


def check_financials(row, reports, day):
    """A later query cannot silently replace a screen. Missing and disagreement differ."""
    q = row.quarter
    base = str(q.baseline)
    terms = [r for r in reports.get("rows", []) if r["REPORTDATE"][:10] == base]
    if len(terms) > 1:
        raise ValueError("duplicate quarterly baseline")
    if not terms:
        return None
    if derive(terms[0], row.subject, row.period, day, row.low, row.high) != q:
        return dict(gap="conflicting_quarter")
    rolling = reports.get("rolling", {})
    if rolling.get("period") != base or rolling.get("gap"):
        return None
    prior = str(q.baseline.replace(year=q.baseline.year-1))
    current = [t for t in rolling["components"] if t["period"] == base]
    earlier = [t for t in rolling["components"] if t["period"] == prior]
    if len(current) != 1 or len(earlier) != 1:
        raise ValueError("missing or ambiguous quarterly component")
    now, old = current[0], earlier[0]
    if (now["sign"] != 1 or old["sign"] != -1 or not _numeric(old["amount"])
            or not prior <= old["issued"] <= old["visible"] < str(day)):
        raise ValueError("invalid prior-period statement")
    if (now["amount"] != q.reported_yuan or now["issued"] != str(q.announced)
            or now["visible"] != str(q.visible)):
        return dict(gap="conflicting_quarter")
    if row.previous is None:
        return None
    previous = subtract(row.previous, old["amount"])
    return dict(baseline=prior, reported_yuan=old["amount"], visible=old["visible"],
                previous_yuan=previous, low_change_yuan=subtract(q.low_yuan, previous),
                high_change_yuan=subtract(q.high_yuan, previous))


def receipt(row, day, docs, evidence, tool):
    key = f"{day}/{row.subject}/online/{tool}"
    if not row.quarter or key not in evidence:
        return
    doc = docs[key]
    r = json.loads(doc["text"])
    if (doc["id"] != key or doc["available"] != str(day) or doc["subject"] != row.subject
            or r["as_of"] != str(day) or r["subject"] != row.subject or r["tool"] != tool
            or r["digest"] != _hash(r["result"])):
        raise ValueError("invalid quarterly receipt")
    if r["status"] == "observed":
        return r["result"]


def comparison(row, day, docs, evidence):
    data = receipt(row, day, docs, evidence, "financials")
    if data is not None:
        return check_financials(row, data, day)


def first_quarter(row):
    return bool(row) and row["period"].endswith("-03-31")


def bounds(row, *, include_first=False):
    if include_first and first_quarter(row):
        return [row["low"], row["high"]]
    value = (row or {}).get("quarter")
    return [value["low_yuan"], value["high_yuan"]] if value else [None, None]


def summary(items):
    rows = [r for r in items.values() if r.get("quarter")]
    return [len(rows), sum(r["low"] > 0 and bounds(r)[1] < 0 for r in rows),
            sum(r["high"] < 0 and bounds(r)[0] > 0 for r in rows)]


PROMPT = """
outlook.quarters 按行业给出[可拆分数,累计预告盈利但末季区间全亏的家数,累计预告亏损但末季区间全盈的家数]。
quarter_ranges 和公司待核预告的 quarter 是本年累计归母预告减去紧邻上一季末累计归母，列单季下限、上限，单位元。
只在报告期相邻且版本可见时计算。缺失不代表没有分歧。考虑季节性、非经常损益、预告取整和重述风险。
financials 可能补足上年同期。quarter_comparison 为同口径上年单季及本次隐含同比增量，需引用该回执；
基准冲突或缺资料时不能据此声称同比变化。单季推算不能替代已实现利润、扣非、持续增长或市场预期。
"""

CONTRAST = """
test 中 quarter_floor 和 quarter_ceiling 是上述单季归母区间的下限和上限（元），可检验正负。规模不同会影响绝对金额。
"""

DIRECT = """
outlook.first_quarters 为各行业可直接使用的一季度预告家数，单列在可拆分数之外。
一季度的 quarter_ranges、quarter_floor、quarter_ceiling 直接取当季归母预告上下限，无需减上一年度，也不另造基期。
"""
