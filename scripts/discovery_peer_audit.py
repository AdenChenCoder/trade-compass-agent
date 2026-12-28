"""Offline sensitivity audit for an already scoped comparison, never a notification rule."""
from collections import Counter
from datetime import date

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_quarter import preceding, subtract
from trade_compass_agent.evaluation.discovery_shadow import _numeric


def _visible(row, code, end, day):
    try:
        announced, updated, ingested = (
            date.fromisoformat(row[k][:10]) for k in ("NOTICE_DATE", "UPDATE_DATE", "EITIME"))
        return (row["SECUCODE"] == code and date.fromisoformat(row["REPORTDATE"][:10]) == end
                and end <= announced <= day and end <= updated <= day and end <= ingested < day)
    except (KeyError, TypeError, ValueError):
        return False


def audit(context, snapshot, receipts):
    """Return aggregate counts only. Calendar-year reports, no imputation or forecasts."""
    day = date.fromisoformat(context["day"])
    end = date.fromisoformat(snapshot["period"])
    if snapshot["day"] != context["day"] or (end.month, end.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}:
        raise ValueError("misaligned observation")
    ends = (end, end.replace(year=end.year-1))
    periods = set(ends) | {preceding(e) for e in ends if preceding(e)}
    tables = {}
    for period in periods:
        receipt = receipts[period]
        if _hash(receipt["data"]) != receipt["digest"]:
            raise ValueError("changed panel")
        tables[period] = receipt["data"]

    def inspect(code):
        rows = {p: t.get(code, {}) for p, t in tables.items()}
        if not all(_visible(r, code, p, day) for p, r in rows.items()):
            return "missing_or_late"
        current = rows[end]
        base = snapshot["finance"].get(code, {})
        if not {"YSTZ", "SJLTZ"} <= base.keys() or any(current.get(k) != v for k, v in base.items()):
            return "changed_snapshot"
        if not all(_numeric(current.get(k)) for k in ("YSTZ", "SJLTZ", "MGJYXJJE")) or not all(
                _numeric(r.get("PARENT_NETPROFIT")) for r in rows.values()):
            return "missing_metric"

        def profit(p):
            prior = rows[preceding(p)]["PARENT_NETPROFIT"] if preceding(p) else 0
            return subtract(rows[p]["PARENT_NETPROFIT"], prior)

        latest, prior = map(profit, ends)
        if prior <= 0:
            return "nonpositive_base"
        return current["YSTZ"], current["SJLTZ"], latest / prior, current["MGJYXJJE"]

    counts = Counter()
    for held, position in context["positions"].items():
        anchor = inspect(held)
        for code, hurdle in position["hurdles"].items():
            counts["peers"] += 1
            multiples = [hurdle.get(side, {}).get("pe") for side in ("held", "peer")]
            if hurdle.get("gap") or not all(_numeric(x) and x > 0 for x in multiples):
                counts["pricing_gap"] += 1
                continue
            if hurdle["peer"]["pe"] >= hurdle["held"]["pe"]:
                counts["not_cheaper"] += 1
                continue
            peer = inspect(code)
            if isinstance(anchor, str):
                counts["held_" + anchor] += 1
            elif isinstance(peer, str):
                counts["peer_" + peer] += 1
            elif peer[0] <= anchor[0] or peer[1] <= anchor[1]:
                counts["growth_not_both_higher"] += 1
            elif peer[2] <= max(1, anchor[2]):
                counts["quarter_not_stronger"] += 1
            elif peer[3] <= 0:
                counts["nonpositive_ytd_cash"] += 1
            else:
                counts["needs_driver_review"] += 1
    return dict(counts)
