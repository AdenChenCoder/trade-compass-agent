"""Pair net profit guidance with the issuer's own adjusted-profit range on the same date."""
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import Field, model_validator
import requests

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_quarter import receipt, subtract
from trade_compass_agent.evaluation.discovery_shadow import _numeric
from trade_compass_agent.evaluation.discovery_valuation import _Data
from trade_compass_agent.llm.providers import check_execution_active


class Recurring(_Data):
    subject: str
    period: date
    issued: date
    low: float | None = Field(default=None, strict=True)
    high: float | None = Field(default=None, strict=True)
    previous: float | None = Field(default=None, strict=True)
    gap: Literal["not_reported", "different_version", "incomplete_range", "unavailable", "execution_failed"] | None = None

    @model_validator(mode="after")
    def interval(self):
        if self.gap:
            if any(v is not None for v in (self.low, self.high, self.previous)):
                raise ValueError("unexpected adjusted value")
        elif self.low is None or self.high is None or self.low > self.high:
            raise ValueError("invalid adjusted range")
        return self


def digest(rows):
    return _hash({k: r.recurring.model_dump(mode="json") for k, r in rows.items() if r.recurring})


def _index(rows, earliest, day):
    index = defaultdict(dict)
    for r in rows:
        code = r["SECUCODE"]
        end, issued = (date.fromisoformat(r[k][:10]) for k in ("REPORT_DATE", "NOTICE_DATE"))
        versions = index[code, end]
        if (not code or r["PREDICT_FINANCE_CODE"] != "005" or not earliest <= issued < day
                or issued in versions):
            raise ValueError("unbound adjusted guidance")
        versions[issued] = r
    return index


def _pair(row, versions):
    if not versions:
        return dict(gap="not_reported")
    if max(versions) != row.issued:
        return dict(gap="different_version")
    r = versions[row.issued]
    lo, hi = r["PREDICT_AMT_LOWER"], r["PREDICT_AMT_UPPER"]
    if not _numeric(lo) or not _numeric(hi) or lo > hi:
        return dict(gap="incomplete_range")
    prior = r["PREYEAR_SAME_PERIOD"]
    return dict(low=lo, high=hi, previous=prior if _numeric(prior) else None)


def attach(rows, day, sources):
    """An optional source failure cannot invalidate the primary, independently frozen panel."""
    from trade_compass_agent.evaluation.discovery_expectations import GUIDANCE
    from trade_compass_agent.evaluation.discovery_survey import Unavailable, _rows

    if rows:
        first = min(r.issued for r in rows.values())
        start = min(r.period for r in rows.values())
        try:
            raw = _rows(GUIDANCE,
                        "SECUCODE,REPORT_DATE,NOTICE_DATE,PREDICT_FINANCE_CODE,"
                        "PREDICT_AMT_LOWER,PREDICT_AMT_UPPER,PREYEAR_SAME_PERIOD",
                        f"""(REPORT_DATE>='{start}')(REPORT_DATE<='{day}')(PREDICT_FINANCE_CODE="005")"""
                        f"(NOTICE_DATE>='{first}')(NOTICE_DATE<'{day}')",
                        "SECURITY_CODE,REPORT_DATE,NOTICE_DATE", ("SECUCODE", "REPORT_DATE", "NOTICE_DATE"))
            index = _index(raw, first, day)
            if any(not start <= p <= day for _, p in index):
                raise ValueError("invalid adjusted period")
            values = {k: _pair(r, index.get((k, r.period))) for k, r in rows.items()}
            sources["recurring_source"] = _hash(raw)
        except (requests.RequestException, TimeoutError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
            check_execution_active()
            gap = "unavailable" if isinstance(exc, Unavailable) else "execution_failed"
            values = dict.fromkeys(rows, dict(gap=gap))
        for k, row in rows.items():
            row.recurring = Recurring(subject=k, period=row.period, issued=row.issued, **values[k])
    sources["recurring"] = digest(rows)


def change(low, high, previous):
    if previous is None:
        return "unknown"
    return "up" if low > previous else "down" if high < previous else "mixed"


def direction(row):
    adj = row.get("recurring") or {}
    if not adj or adj.get("gap"):
        return None
    headline = change(row["low"], row["high"], row.get("previous"))
    adjusted = change(adj["low"], adj["high"], adj.get("previous"))
    if "unknown" in (headline, adjusted):
        return "unknown"
    if "mixed" in (headline, adjusted):
        return "mixed"
    return f"{headline}_{adjusted}"


def summary(rows):
    signals = [direction(r) for r in rows.values()]
    return [sum(s is not None for s in signals),
            *(signals.count(k) for k in ("up_up", "up_down", "down_up", "down_down"))]


def metrics(row):
    adj = (row or {}).get("recurring") or {}
    if not adj.get("previous"):
        return [None, None]
    prior = Decimal(str(adj["previous"]))
    return [round(float((Decimal(str(adj[k]))-prior)*100/abs(prior)), 2) for k in ("low", "high")]


def check_quality(row, result, day):
    """Never infer a single quarter by subtracting an unrelated cumulative period."""
    q, guidance = row.quarter, row.recurring
    if not q or not guidance or guidance.gap or not result.get("rows"):
        return
    baseline = str(q.baseline)
    prior = str(q.baseline.replace(year=q.baseline.year-1))
    versions = {}
    for item in result["rows"]:
        period = item["REPORT_DATE"][:10]
        if (item["SECUCODE"] != row.subject or period in versions
                or not all(period <= item[key][:10] < str(day) for key in ("NOTICE_DATE", "UPDATE_DATE"))):
            raise ValueError("invalid adjusted statement")
        versions[period] = item
    if not {baseline, prior} <= versions.keys():
        return
    now, old = versions[baseline], versions[prior]
    if (now.get("PARENTNETPROFIT") is None or not _numeric(now.get("KCFJCXSYJLR"))
            or not _numeric(old.get("KCFJCXSYJLR"))):
        return
    if (now["PARENTNETPROFIT"] != q.reported_yuan or now["NOTICE_DATE"][:10] != str(q.announced)
            or now["UPDATE_DATE"][:10] > str(q.visible)):
        return dict(gap="conflicting_quarter")
    current, earlier = now["KCFJCXSYJLR"], old["KCFJCXSYJLR"]
    a, b = subtract(guidance.low, current), subtract(guidance.high, current)
    data = dict(baseline=baseline, reported_yuan=current, low_yuan=a, high_yuan=b)
    if guidance.previous is not None:
        previous = subtract(guidance.previous, earlier)
        data.update(prior=prior, prior_reported_yuan=earlier, previous_yuan=previous,
                    low_change_yuan=subtract(a, previous), high_change_yuan=subtract(b, previous))
    return data


def comparison(row, day, docs, evidence):
    if row.recurring and not row.recurring.gap:
        data = receipt(row, day, docs, evidence, "quality_yoy")
        if data is not None:
            return check_quality(row, data, day)


PROMPT = """
recurring 是与归母预告同公司、同报告期、同公告日的累计扣非归母预告，金额元。供应方缺入库时点，原件优先。
outlook.recurring 按行业列[配对数,两者都改善,归母改善扣非回落,归母回落扣非改善,两者都回落]。改善须区间下限高于上年，
回落须上限低于上年。缺口和跨越上年数的区间不能当作持平。recurring_ranges 列[扣非下限变化%,上限变化%,缺口]。
对比主营和一次性变化等不同解释。可按需查 quality_yoy，recurring_quarter 仅为扣非预告扣除相邻累计财务的推算，采用时引用该回执。
不要把扣非等同现金流、可持续性或市场预期。不得替代归母口径反推市盈率。历史 recurring_change 依次按归母和扣非记录当时的方向。
"""

CONTRAST = """
test 还可用 recurring_floor_change、recurring_ceiling_change，分母为上年同期扣非绝对值，零基数或缺资料为空。
"""
