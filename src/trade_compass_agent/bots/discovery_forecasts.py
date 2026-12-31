"""Local exit-multiple scenarios from immutable, same-day analyst sample receipts."""
from datetime import date
from math import isclose
import re
from statistics import median

from trade_compass_agent.evaluation.discovery_followup import decision_receipt
from trade_compass_agent.evaluation.discovery_marginal import estimate_start
from trade_compass_agent.evaluation.discovery_shadow import _numeric


def _sample(report, code, quote):
    day = report["day"]
    key = code + "/analyst_eps"
    attempts = [a for a in report["actions"] if a["tool"] == "research_data" and a.get("key") == key]
    if not attempts:
        return dict(status="not_requested")
    matches = [a for a in attempts if a["status"] == "observed"]
    if not matches:
        return dict(status="execution_failed" if attempts[-1]["status"] == "execution_failed" else "unavailable")
    unverified = dict(status="unverified")
    receipt = decision_receipt(dict(subject=code, source=key), day, matches)
    if len(matches) != 1 or not receipt:
        return unverified
    price = quote.get("CLOSE_PRICE")
    if (quote.get("price_gap") or quote.get("SECUCODE") != code or str(quote.get("TRADE_DATE"))[:10] != day
            or not _numeric(price) or price <= 0):
        return dict(status="unavailable_quote")
    result = receipt["result"]
    sample = result.get("sample")
    if sample == [] and result.get("next_year_gap") == "no_next_year_eps":
        return dict(status="unavailable")
    as_of = date.fromisoformat(day)
    if (type(result.get("fiscal_year")) is not int or result["fiscal_year"] != as_of.year+1
            or not isinstance(sample, list) or not sample or type(result.get("partial")) is not bool
            or type(result.get("institutions")) is not int or result["institutions"] != len(sample)):
        return unverified
    first = estimate_start(as_of)
    orgs, reports, rows = set(), set(), []
    for item in sample:
        if not isinstance(item, list) or len(item) != 4:
            return unverified
        org, published, ref, eps = item
        if (not isinstance(org, str) or not re.fullmatch("[0-9]+", org) or org in orgs
                or not isinstance(ref, str) or not re.fullmatch("AP[0-9]+", ref) or ref in reports
                or not _numeric(eps)):
            return unverified
        try:
            issued = date.fromisoformat(published)
        except (TypeError, ValueError):
            return unverified
        if not first <= issued < as_of or str(issued) != published:
            return unverified
        orgs.add(org)
        reports.add(ref)
        rows.append(dict(org=org, published=published, id=ref, eps=eps))
    values = [r["eps"] for r in rows]
    mid = median(values)
    if not _numeric(mid) or any(not _numeric(result.get(k)) or result[k] != value
                                for k, value in (("low", min(values)), ("median_eps", mid), ("high", max(values)))):
        return unverified
    multiple = result.get("price_to_median_eps")
    if mid > 0 and (not _numeric(multiple) or not isclose(multiple, price/mid, rel_tol=1e-12)):
        return unverified
    return dict(status="observed", close=price, partial=result["partial"], sample=rows)


def fiscal_parity(report, pair, quotes, cost_bps):
    """Compare EPS levels for one fiscal year, without inferring rolling EPS growth."""
    held, peer = (_sample(report, code, row) for code, row in zip(pair, quotes, strict=True))
    if held["status"] == peer["status"] == "not_requested":
        return None
    if any(s["status"] != "observed" for s in (held, peer)):
        return dict(status="incomplete", held=held["status"], peer=peer["status"])
    if {r["id"] for r in held["sample"]}.intersection(r["id"] for r in peer["sample"]):
        return dict(status="unverified")
    overlap = {r["org"] for r in held["sample"]}.intersection(r["org"] for r in peer["sample"])
    retained = 1 if cost_bps is None else (10000-cost_bps)/10000

    def scenario(orgs=None):
        a, b = (median(row["eps"] for row in side["sample"] if orgs is None or row["org"] in orgs)
                for side in (held, peer))
        if not _numeric(a) or not _numeric(b):
            return dict(status="unavailable")
        if min(a, b) <= 0:
            return dict(status="nonpositive", held_eps=a, peer_eps=b)
        # Equal final capital: held EPS / held price == retained * (peer EPS / peer price) * PE ratio.
        ratio = (peer["close"] / held["close"]) * (a / b) / retained
        if not _numeric(ratio) or ratio <= 0:
            return dict(status="unavailable")
        return dict(status="conditional", held_eps=a, peer_eps=b, required_exit_pe_ratio=ratio)

    return dict(status="observed", fiscal_year=date.fromisoformat(report["day"]).year+1,
                held=held, peer=peer, cost_bps=cost_bps, separate=scenario(),
                overlap=len(overlap), common=scenario(overlap) if overlap else None)
