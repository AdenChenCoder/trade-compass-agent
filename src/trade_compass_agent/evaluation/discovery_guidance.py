"""The next disclosed range can be tested against a frozen multiple before results arrive."""
from datetime import date, timedelta
from decimal import Decimal
import json
from statistics import median

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_baseline import _before, required_profit
from trade_compass_agent.evaluation.discovery_filed import report_title
from trade_compass_agent.evaluation.discovery_shadow import _numeric

INDEXES = {"prior_period_index": "上年同期", "prior_year_index": "上年全年"}


def issued_through(rows, data):
    """A later revision can hide an amount without making its original release a future event."""
    from trade_compass_agent.evaluation.discovery_value import period
    known = period(data)
    dates = [r["REPORTDATE"][:10] for r in rows]
    tracking = data.get("跟踪") or {}
    dates.extend(r["REPORTDATE"][:10] for r in tracking.get("rows", []))
    dates.extend(tracking.get("missing", []))
    return max([str(known), *dates] if known else dates)


def _next(end):
    if (end.month, end.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}:
        raise ValueError("invalid fiscal period")
    # First day of the quarter after the projected one, then step back one day.
    year_offset, month_offset = divmod(end.month+3, 12)
    return date(end.year+year_offset, month_offset+1, 1) - timedelta(days=1)


def window(end):
    return end + timedelta(days=1), date(end.year+1, 4, 30) if end.month == 12 else _next(end)


def pending(reports, guidance, day):
    if not reports.get("issued_through"):
        return
    previous = date.fromisoformat(reports["issued_through"])
    end = _next(previous)
    if end > day:
        return
    ranges = [v for v in guidance.get("ranges", []) if v[0] == str(end)]
    if not ranges:
        return
    _, issued, low, high = max(ranges, key=lambda v: v[1])
    incomplete = [d for p, d, _ in guidance["gaps"] if p == str(end)]
    if issued >= str(day) or sum(r[1] == issued for r in ranges) != 1 or any(d >= issued for d in incomplete):
        return dict(period=str(end), gap="ambiguous_later_guidance")
    if not _numeric(low) or not _numeric(high) or low > high:
        raise ValueError("invalid disclosed range")
    return dict(period=str(end), issued=issued, low=low, high=high, partial=guidance["partial"],
                first_seen=min([v[1] for v in ranges]+incomplete))


def _periods(end):
    if end.month != 12:
        yield "prior_year_index", date(end.year-1, 12, 31), 1
        yield "prior_period_index", end.replace(year=end.year-1), -1


def _financials(reports):
    return {r["REPORTDATE"][:10]: r["PARENT_NETPROFIT"] for r in reports["rows"]
            if _numeric(r.get("PARENT_NETPROFIT"))}


def options(state, topic, base):
    """Menu and execution use the same frozen question. No date can come from agent text."""
    pair = {}
    day, code = base.split("/")
    for tool in ("profit_guidance", "financials"):
        key = base + "/online/" + tool
        if key not in topic["documents"]:
            return {}
        doc = state["docs"][key]
        r = json.loads(doc["text"])
        if (doc["id"] != key or doc["subject"] != code or doc["available"] != day or r["tool"] != tool
                or r["subject"] != code or r["as_of"] != day or r["digest"] != _hash(r["result"])):
            raise ValueError("unbound prior filing request")
        if r["status"] != "observed":
            return {}
        pair[tool] = r["result"]
    reports = pair["financials"]
    case = pending(reports, pair["profit_guidance"], date.fromisoformat(day))
    if not case or "gap" in case:
        return {}
    available = _financials(reports)
    return {tool: str(d) for tool, d, _ in _periods(date.fromisoformat(case["period"])) if str(d) not in available}


def _original(items, tool, period):
    catalogue = items.get(tool)
    if not catalogue or catalogue.get("period") != str(period) or catalogue["partial"]:
        return
    title = report_title(period)
    matches = [(a, "".join(t.split()), seen[:10]) for a, t, seen in catalogue["articles"]
               if title in "".join(t.split())]
    if len(matches) != 1 or not matches[0][1].endswith(title):
        return
    article, _, seen = matches[0]
    pdf = items.get("pdf/"+article, {})
    cell = pdf.get("filed_profit")
    issued = catalogue["announced"][article]
    start, last = window(period)
    if (not cell or cell["period"] != str(period) or not _numeric(cell["amount_yuan"]) or pdf.get("limitations")
            or not (str(start) <= issued <= str(last)) or not (str(start) <= seen <= str(last))
            or not (pdf["page"] <= cell["page"] <= pdf["through"])):
        return
    return dict(**cell, article=article, issued=issued, sha256=pdf["sha256"])


def _comparative(items, case):
    """Bind the comparative to the same typed interval and announcement, not a similar title."""
    catalogue = items.get("report_index", {})
    dated = catalogue.get("guidance_dates", {})
    ids = [a for a, _, seen in catalogue.get("articles", [])
           if dated.get(a) == case["issued"] and seen[:10] <= case["issued"]]
    if len(ids) != 1:
        return
    pdf = items.get("pdf/"+ids[0], {})
    cell = pdf.get("guidance_comparison")
    if not cell or pdf.get("limitations") or not pdf["page"] <= cell["page"] <= pdf["through"]:
        return
    if cell["period"] != case["period"]:
        return
    if (cell["low"] != case["low"] or cell["high"] != case["high"] or not _numeric(cell["previous_yuan"])
            or not _numeric(cell["step_yuan"]) or cell["step_yuan"] <= 0):
        return dict(gap="conflicting_guidance_comparison")
    return dict(article=ids[0], sha256=pdf["sha256"], issued=case["issued"], amount_yuan=cell["previous_yuan"],
                **{k: cell[k] for k in ("page", "table", "row", "column", "step_yuan")})


def sensitivity(items, day):
    """Derive only from receipts in this decision. No realized profit or expected return is imputed."""
    from trade_compass_agent.evaluation.discovery_expectations import response
    reports, path = items["financials"], items["price_path"]
    case = pending(reports, items["profit_guidance"], day)
    if not case or "gap" in case:
        return case
    available = _financials(reports)
    carry, missing, components = Decimal(0), [], []
    for tool, period, sign in _periods(date.fromisoformat(case["period"])):
        if str(period) in available:
            part = dict(period=str(period), amount_yuan=available[str(period)])
        else:
            part = _original(items, tool, period)
        if sign < 0 and (prior := _comparative(items, case)):
            if "gap" in prior:
                return dict(case, **prior)
            if part and abs(Decimal(str(part["amount_yuan"]))-Decimal(str(prior["amount_yuan"]))) >= Decimal(str(prior["step_yuan"])):
                return dict(case, gap="conflicting_guidance_comparison")
            if not part:
                part = dict(prior, period=str(period))
        if not part:
            missing.append(str(period))
            continue
        components.append(dict(sign=sign, **part))
        carry += sign*Decimal(str(part["amount_yuan"]))
    if missing:
        return dict(case, gap="missing_guidance_components", missing=missing)
    case.update(components=components, carry_yuan=float(carry),
                as_filed_assumption=any("article" in part for part in components))
    # One published increment covers rounding or truncation. It is not a confidence band.
    step = sum(part.get("step_yuan", 0) for part in components)
    if step:
        case["step_yuan"] = step
    if carry + Decimal(str(case["low"])) <= Decimal(str(step)):
        return dict(case, gap="nonpositive_trailing_range")
    if "pe_ttm" not in path:
        return dict(case, gap=path.get("multiple_gap", "missing_dated_multiples"))
    change = response(path["closes"], case["first_seen"], day)
    if "gap" in change:
        return dict(case, **change)
    history = _before(path, change["before"])
    if not history:
        return dict(case, gap="missing_positive_prior_multiple")
    d, price, _, shares = path["closes"][0]
    if d != str(day):
        raise ValueError("wrong valuation date")
    cap = Decimal(str(price))*Decimal(str(shares))
    first = required_profit(history[0][1], cap, carry, case)
    case.update(before=change["before"], change=change, through=d, market_cap_yuan=float(cap),
                prior_close=first, observations=len(history), first=history[-1][0])
    if len(history) > 1:
        middle = required_profit(median(v for _, v in history), cap, carry, case)
        case.update(prior_median=middle,
                    position_changes=first["required_vs_guidance"] != middle["required_vs_guidance"])
    return case


def windows(case, path):
    """All contiguous, comparable lookbacks. No preferred number of sessions."""
    if not case or "gap" in case or not path:
        return {}
    history = _before(path, case["before"])
    if len(history) != case["observations"] or history[-1][0] != case["first"]:
        raise ValueError("changed history")
    d, price, _, shares = path["closes"][0]
    cap = Decimal(str(price))*Decimal(str(shares))
    carry = sum((r["sign"]*Decimal(str(r["amount_yuan"])) for r in case["components"]), Decimal(0))
    if d != case["through"] or float(cap) != case["market_cap_yuan"] or float(carry) != case["carry_yuan"]:
        raise ValueError("unbound valuation horizon")
    choices = {}
    values = []
    for start, pe in history:
        values.append(pe)
        if 1 < len(values) < len(history):
            computed = required_profit(median(values), cap, carry, case)
            choices[len(values)] = dict(first=start, **computed)
    return choices


def alternatives(receipts, forecast):
    path = next((r["result"] for r in receipts.values() if r["tool"] == "price_path" and r["status"] == "observed"), None)
    return windows(forecast, path)


WINDOW_PROMPT = """
valuation_windows 各行依次为预告日前可比交易日数、起日、滚动市盈率中位数、所需累计归母元、门槛相对预告位置。
除前一日和完整期间外，若另有合适的比较期，可在最终判断附 valuation_window，例如 {"sessions":交易日数,"reason":"为什么该段可比"}。
交易日数须来自表中。不得为得到特定方向挑选天数。只在实际引用构成该反推的原始回执时填报。否则省略。
"""


PROMPT = """
guidance_sensitivity 仅模拟所见下一期预告。首份可见预告前倍数和此前中位倍数不变时，研究日市值各需多少累计归母。
below/inside/above 表示门槛在最新预告区间下方、区间内或上方。position_changes 表示对基准敏感。
rounding 表示上年同期数的披露精度可能改变比较结果。guidance_comparison 是当期原件列出的比较数，
step_yuan 是末位折合金额。partial 表示资料可能不全。预告不作实绩，须考虑快报、更正、盈利质量和估值变化，不由此推定低估。
missing 是缺失报告期，可按需取对应目录和原件。filed_profit 只作当时原披露口径不变的假设，可能有后续调整。
引用原件反推须同时列出对应目录、原文、financials、profit_guidance 与 price_path 的回执。
"""
