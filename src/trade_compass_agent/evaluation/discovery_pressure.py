"""What multiple preserves the quoted price, and when were the available estimates made?"""
from datetime import date
from decimal import Decimal

from trade_compass_agent.evaluation.discovery_shadow import _numeric


def _amount(value):
    if not _numeric(value):
        raise ValueError("non-finite pricing input")
    return Decimal(str(value))


def break_even(case):
    """Use the same denominator and precision as the dated profit sensitivity."""
    if not case or "gap" in case:
        return None
    if "trailing_yuan" in case:
        low = high = _amount(case["trailing_yuan"])
    else:
        carry = _amount(case["carry_yuan"])
        step = _amount(case.get("step_yuan", 0))
        low = carry + _amount(case["low"]) - step
        high = carry + _amount(case["high"]) + step
        if step < 0 or case["low"] > case["high"]:
            raise ValueError("invalid projection bounds")
    cap = _amount(case["market_cap_yuan"])
    if low <= 0 or cap <= 0:
        return None
    # At a given price, larger earnings require a smaller multiple.
    left, right = cap/high, cap/low
    changes = {}
    for name in ("prior_close", "prior_median", "selected"):
        if name not in case or name == "prior_median" and case["observations"] < 2:
            continue
        base = _amount(case[name]["pe"])
        if base <= 0:
            raise ValueError("invalid reference multiple")
        changes[name] = dict(pe=float(base), low_pct=float(100*(left/base-1)), high_pct=float(100*(right/base-1)))
    return dict(low_pe=float(left), high_pe=float(right), changes=changes)


def _timing(panel, first, visible, day):
    """One observation per institution per fiscal year. Dates do not prove information uptake."""
    rows = []
    for year, branch in ((day.year, panel.get("current", {})), (day.year+1, panel)):
        sample = branch.get("sample", [])
        conflicts = set(branch.get("conflicts", []))
        if not sample and not conflicts:
            continue
        if branch["fiscal_year"] != year:
            raise ValueError("mismatched forecast year")
        seen = set()
        counts = dict(earlier=0, overlap=0, later=0)
        for org, published, _, eps in sample:
            issued = date.fromisoformat(published)
            if org in seen or org in conflicts or issued.year != day.year or issued >= day or not _numeric(eps):
                raise ValueError("invalid institution observation")
            seen.add(org)
            counts["earlier" if issued < first else "later" if issued > visible else "overlap"] += 1
        rows.append(dict(year=year, **counts, conflicts=len(conflicts)))
    return rows


def checks(items, comparisons, day):
    """Build only from the currently visible or actually cited set, with no new requests."""
    from trade_compass_agent.evaluation.discovery_guidance import pending

    reports = items.get("financials", {})
    analysts = items.get("analyst_eps", {})
    result = []
    for source, event in (
        ("report", reports.get("rolling")),
        ("guidance", pending(reports, items.get("profit_guidance", {}), day)),
    ):
        if not event or event.get("gap"):
            continue
        first = date.fromisoformat(event.get("first_seen", event["issued"]))
        visible = date.fromisoformat(event.get("visible", event["issued"]))
        if not first <= visible < day:
            raise ValueError("inconsistent visibility dates")
        sample = _timing(analysts, first, visible, day)
        case = comparisons.get(source+"_sensitivity")
        extra = {}
        if source == "report" and (case or {}).get("gap") == "price_basis_changed" and "distribution_index" in items:
            from trade_compass_agent.evaluation.discovery_distribution import conditional
            if anchor := conditional(items, day):
                scenario, extra["cash_basis"] = anchor
                case = dict(**scenario, period=event["period"], through=str(day))
        critical = break_even(case)
        if critical and (case["period"] != event["period"] or case["through"] != str(day)):
            raise ValueError("mismatched pricing basis")
        if critical or sample:
            result.append(dict(source=source, period=event["period"], first=str(first), visible=str(visible),
                               partial=bool(event.get("partial")), break_even=critical, estimates=sample,
                               truncated=bool(analysts.get("partial")), **extra))
    return result


STUDY = """
pricing_tests 分开检验实绩与预告。break_even 是当时总市值除以相应滚动归母的临界市盈率，含预告取整误差。
changes 是临界倍数相对披露前收盘、此前中位或自选倍数的变化百分数。high_pct 对应较低盈利，负数表示
该基准可回落的幅度，正数表示须扩张。比较哪些基准会改变方向，判断盈利或估值变化能否持续。
estimates 按财年各机构最新可用报告列早于首次披露、同日或版本之间、晚于可见版本的家数。
日期不能证明报告已吸收新事实，truncated 表示报告样本截断，partial 表示预告窗口可能不完整。
这些比较不能代替增长假设、独立定价依据或收益预测。若引用，列全所用回执。
"""

CHOICE = """
已研究公司的 pricing_tests 只基于其引用。优先辨别新问题能否解决尚未排除的经营解释、
估值基准依赖或预期时点错位。不要因换一家公司能重复同一计算就追加，也不要用临界倍数排序。
取舍理由说明实际市场问题、反证及剩余价值，不复述执行日志或工具计数。
"""
