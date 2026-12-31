"""Deterministic cross-sectional comparisons and conditional reverse PE checks."""
from __future__ import annotations

from bisect import bisect_left, bisect_right

from trade_compass_agent.evaluation.discovery_shadow import _numeric


def earnings_hurdles(pe, peer_pe):
    """12-month EPS growth required at a given exit multiple, excluding dividends."""
    if not all(_numeric(x) and x > 0 for x in (pe, peer_pe)):
        raise ValueError("positive finite PE required")
    return {
        label: dict(exit_pe=multiple, flat_pct=100*(pe/multiple-1),
                    plus_ten_pct=100*(1.1*pe/multiple-1))
        for label, multiple in (("unchanged", pe), ("compression", pe*.8), ("peer", peer_pe))
    }


def _percentiles(values):
    ordered = sorted(values.values())
    # Mid-distribution ranks give tied values identical weights, even in a singleton pool.
    return {k: (bisect_left(ordered, v)+bisect_right(ordered, v))/(2*len(ordered))
            for k, v in values.items()}


def rank_pool(facts, previous, actual):
    """Rank only eligible subjects. Keep each ablation and the full pool for audit."""
    signals = {}
    for code, row in facts.items():
        if row["reason"] != "eligible":
            continue
        old, f = previous[code], actual[code]
        signals[code] = dict(
            acceleration=min(f["YSTZ"]-old["YSTZ"], f["SJLTZ"]-old["SJLTZ"]),
            cash=min(1., f["MGJYXJJE"]/f["BASIC_EPS"]),
            discount=1-row["pe"]/row["peer_pe"], response=row["post_excess_pp"])
    if not signals:
        return {"signals": {}, "scores": {}, "orders": {}}
    ranks = {key: _percentiles({code: x[key] for code, x in signals.items()})
             for key in next(iter(signals.values()))}
    scores = {code: sum(v[code] for v in ranks.values())/len(ranks) for code in signals}
    orders = {name: sorted(signals, key=lambda code: (
        facts[code]["anchor"] != "above_range", -metric[code], code))
        for name, metric in {**ranks, "balanced": scores}.items()}
    return dict(signals=signals, scores=scores, orders=orders)
