"""Dated repricing sensitivity against reported trailing profit, never a price target."""
from datetime import date
from decimal import Decimal
import json
from statistics import median

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_shadow import _numeric
from trade_compass_agent.ops.trading_calendar import prev_trading_day

QUOTE_TOOLS = {"price_path", "valuation"}


def frozen_quotes(state, base):
    """Both views share a provider request. Reuse only the original bound response after restart."""
    window = state.get("quote_windows", {}).get(base)
    if window is None:
        return None
    tool = window["first"]
    key = f"{base}/online/{tool}"
    doc = state["docs"][key]
    receipt = json.loads(doc["text"])
    if (tool not in QUOTE_TOOLS or doc["id"] != key or base != f"{doc['available']}/{doc['subject']}"
            or doc["subject"] != receipt["subject"] or doc["available"] != receipt["as_of"]
            or receipt["tool"] != tool or receipt["digest"] != _hash(receipt["result"])
            or receipt["quote_basis"] != dict(first=tool, digest=_hash(window), reused=False)):
        raise ValueError("changed quotation window")
    return window


def rolling(rows, code, day):
    """Do not sum cumulative reports or substitute a different quarter when a component is missing."""
    available = {}
    seen = set()
    announced = []
    for r in rows:
        end = date.fromisoformat(r["REPORTDATE"][:10])
        if (r["SECUCODE"] != code or end > day or end in seen
                or (end.month, end.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}):
            raise ValueError("unbound rolling report")
        seen.add(end)
        if r.get("NOTICE_DATE") and end <= date.fromisoformat(r["NOTICE_DATE"][:10]) < day:
            announced.append(end)
        if not all(r.get(k) and end <= date.fromisoformat(r[k][:10]) < day
                   for k in ("NOTICE_DATE", "UPDATE_DATE", "EITIME")):
            continue
        available[end] = r
    if not available:
        return dict(gap="missing_visible_report")
    current = max(available)
    if current < max(announced):
        return dict(gap="latest_report_version_unavailable", period=str(max(announced)))
    required = [(current, 1)]
    if current.month != 12:
        required.extend([(date(current.year-1, 12, 31), 1), (current.replace(year=current.year-1), -1)])
    terms = []
    for end, sign in required:
        r = available.get(end)
        if not r or not _numeric(r.get("PARENT_NETPROFIT")):
            return dict(gap="missing_rolling_component", period=str(current), missing=str(end))
        terms.append(dict(period=str(end), sign=sign, amount=r["PARENT_NETPROFIT"], issued=r["NOTICE_DATE"][:10],
                          visible=max(r[k][:10] for k in ("NOTICE_DATE", "UPDATE_DATE", "EITIME"))))
    carry = sum((t["sign"] * Decimal(str(t["amount"])) for t in terms[1:]), Decimal(0))
    return dict(period=str(current), issued=terms[0]["issued"], visible=max(t["visible"] for t in terms),
                components=terms, carry_yuan=float(carry), trailing_yuan=float(carry+Decimal(str(terms[0]["amount"]))))


def add_multiples(result, rows, quote):
    """PE belongs to the very same provider row as the frozen close, not a second sample."""
    if not result.get("closes"):
        return
    if rows[0].get("PE_TTM") != quote.get("PE_TTM"):
        result["multiple_gap"] = "quote_version_mismatch"
        return
    records = {r["TRADE_DATE"][:10]: r.get("PE_TTM") for r in rows}
    values = [records[d] for d, *_ in result["closes"]]
    result["pe_ttm"] = [v if _numeric(v) else None for v in values]


def _before(path, before):
    rows = path["closes"]
    multiples = path["pe_ttm"]
    if len(rows) != len(multiples):
        raise ValueError("missing multiple dates")
    series = {d: (p, r, shares, pe) for (d, p, r, shares), pe in zip(rows, multiples, strict=True)}
    d = before
    if d not in series:
        return []
    selected = []
    while d in series:
        price, rate, shares, pe = series[d]
        if not _numeric(pe) or pe <= 0:
            break
        selected.append((d, pe))
        d = str(prev_trading_day(date.fromisoformat(d)))
        if d not in series or shares != series[d][2] or abs(100*(price/series[d][0]-1)-rate) > .02:
            break
    return selected


def required_profit(multiple, capitalization, carry, guidance, *, reported=None):
    total = capitalization/Decimal(str(multiple))
    required = total - carry
    data = dict(pe=multiple, required_trailing_yuan=float(total), required_cumulative_yuan=float(required))
    if reported is not None:
        data["reported_minus_required_yuan"] = float(Decimal(str(reported))-required)
    if guidance:
        def position(value):
            if value < Decimal(str(guidance["low"])):
                return "below"
            return "above" if value > Decimal(str(guidance["high"])) else "inside"
        step = Decimal(str(guidance.get("step_yuan", 0)))
        lower, upper = position(required-step), position(required+step)
        data["required_vs_guidance"] = lower if lower == upper else "rounding"
    return data


def _case(multiple, capitalization, reports, guidance):
    carry = Decimal(str(reports["carry_yuan"]))
    return required_profit(multiple, capitalization, carry, guidance, reported=reports["components"][0]["amount"])


def sensitivity(reports, path, comparisons, day):
    """Freeze the anchor before the original report even if a revision came later."""
    from trade_compass_agent.evaluation.discovery_expectations import response

    if "gap" in reports:
        return dict(reports)
    if "pe_ttm" not in path:
        return dict(gap=path.get("multiple_gap", "missing_dated_multiples"))
    observed = response(path["closes"], reports["issued"], day)
    if "gap" in observed:
        return observed
    history = _before(path, observed["before"])
    if not history:
        return dict(gap="missing_positive_prior_multiple")
    _, close, _, shares = path["closes"][0]
    cap = Decimal(str(shares))*Decimal(str(close))
    prior = history[0][1]
    middle = median(pe for _, pe in history)
    matched = next((r for r in comparisons if r.get("period") == reports["period"] and "gap" not in r), None)
    if matched and (matched["actual"] != reports["components"][0]["amount"] or matched["issued"] != reports["issued"]):
        return dict(gap="conflicting_rolling_statement")
    pre = _case(prior, cap, reports, matched)
    historical = _case(middle, cap, reports, matched)
    current_pe = path["pe_ttm"][0]
    return dict(period=reports["period"], issued=reports["issued"], visible=reports["visible"],
                version_later=reports["visible"] > reports["issued"], before=observed["before"],
                through=str(day), market_cap_yuan=float(cap), trailing_yuan=reports["trailing_yuan"],
                reported_yuan=reports["components"][0]["amount"],
                implied_trailing_yuan=float(cap/Decimal(str(current_pe))) if current_pe and current_pe > 0 else None,
                guidance=matched["guidance"] if matched else None, change=observed,
                prior_close=pre, prior_median=historical, first=history[-1][0], observations=len(history),
                sign_changes=(pre["reported_minus_required_yuan"] > 0) != (historical["reported_minus_required_yuan"] > 0))


PROMPT = """
price_path 与 valuation 复用同一批行情。quote_basis.reused 表示从已保存的行情计算，不是独立来源。
financials.rolling 用同期累计归母加上年全年减上年同期，年报直接采用，金额元。price_path 与其合用可得
expectations.report_sensitivity。按披露前一日正滚动市盈率 prior_close 和此前连续可比中位 prior_median
假设在观察日保持不变，由当日总市值反推 required_trailing_yuan 与本报告期累计归母 required_cumulative_yuan。
reported_minus_required_yuan 为实际累计归母减所需，required_vs_guidance 仅说明所需与此前预告的位置。
sign_changes 表示两种假设对能否超过门槛给出不同答案。version_later 表示存在较后可见版本。
这些均非一致预期或上涨空间。要考虑提前披露、倍数回落原因和持续性。implied_trailing_yuan 来自报价，
与报表推算的 trailing_yuan 若不符须核对口径。只有一个基准观测时无法独立核验倍数敏感性。
"""
