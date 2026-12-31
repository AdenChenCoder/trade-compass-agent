"""Owner-only, read-time comparisons. These inputs never enter a research turn."""
from pydantic import Field

from trade_compass_agent.bots.models import Contract
from trade_compass_agent.evaluation.discovery_activity import current


class Criteria(Contract):
    horizon_months: int | None = Field(None, gt=0, strict=True)
    max_scenario_loss_pct: float | None = Field(None, ge=0, le=100, strict=True, allow_inf_nan=False)
    min_median_amount_wan: float | None = Field(None, ge=0, strict=True, allow_inf_nan=False)


def fit(report, pair, quotes, cost_bps, criteria: Criteria, *, range_requested: bool):
    """Compare the same pair under explicit conditions. Gaps never vote for either security."""
    stress = pair["research_stress"]
    held = current(report, pair["benchmark"], quotes[0])
    peer = current(report, pair["candidate"], quotes[1])
    issues = []
    result = dict(held=held, peer=peer, issues=issues)
    if cost_bps is None:
        issues.append("unknown_cost")
    if criteria.horizon_months is None:
        issues.append("unknown_horizon")
    elif criteria.horizon_months != stress.get("horizon_months", 12):
        issues.append("different_horizon")
    if criteria.max_scenario_loss_pct is None:
        issues.append("unknown_limit")
    if criteria.min_median_amount_wan is None:
        issues.append("unknown_liquidity_limit")
    if pair["evidence_status"] != "observed" or pair["unavailable"]:
        issues.append("unavailable_evidence")
    if not pair.get("downside"):
        issues.append("missing_downside")
    if pair.get("relative_case") != "candidate":
        issues.append({"different": "different_driver", "benchmark": "benchmark_preferred",
                       "sensitive": "research_sensitive"}.get(pair.get("relative_case"), "no_case"))
    if held["status"] != "observed" or peer["status"] != "observed":
        issues.append("liquidity_unknown")
    elif criteria.min_median_amount_wan is not None:
        if min(held["median_amount_yuan"], peer["median_amount_yuan"])/10000 < criteria.min_median_amount_wan:
            issues.append("liquidity_limit")
    if stress["status"] == "conditional":
        if stress["decision"] != "review_peer":
            issues.append("scenario_held" if stress["decision"] == "held_in_scenarios" else "scenario_sensitive")
        if criteria.horizon_months == stress["horizon_months"]:
            a = 1 + stress["held_growth_pct"]/100
            b = (1 + stress["peer_growth_pct"]/100) * ((10000-cost_bps)/10000)
            result["held_loss_pct"] = 100 * max(0., 1 - a * min(r["held_multiple"] for r in stress["scenarios"]))
            loss = 100 * max(0., 1 - b * min(r["peer_multiple"] for r in stress["scenarios"]))
            result["candidate_loss_pct"] = loss
            if criteria.max_scenario_loss_pct is not None and loss > criteria.max_scenario_loss_pct + 1e-10:
                issues.append("loss_limit")
    elif stress["status"] not in issues:
        issues.append(stress["status"])
    if range_requested:
        if pair["sensitivity"]["status"] != "conditional":
            issues.append("range_unavailable")
        elif pair["sensitivity"]["scenario_edge"] != "peer":
            issues.append("range_sensitive")
    if not issues:
        result["status"] = "conditional_peer"
    elif {"loss_limit", "liquidity_limit", "different_driver"}.intersection(issues):
        result["status"] = "outside"
    elif "different_horizon" in issues:
        result["status"] = "incomparable"
    else:
        result["status"] = "incomplete"
    return result
