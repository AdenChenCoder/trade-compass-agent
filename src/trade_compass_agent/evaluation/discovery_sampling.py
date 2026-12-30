"""Freeze a probability sample of issuers without a registered decision, before later outcomes."""
from collections import defaultdict
from datetime import date
from math import isqrt

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation import discovery_followup, discovery_native_comparison
from trade_compass_agent.evaluation.discovery_workspace import source_outcomes


def cohorts(data, actions):
    """Separate a recorded decision from direct access, including attempts that failed."""
    # Include successful registrations even if the owner intervened before settlement.
    registered = {code for note in discovery_followup.decisions(actions)
                  for code in discovery_followup.subjects(note)}
    for pair in discovery_native_comparison.comparisons(actions):
        registered.update((pair["benchmark"], pair["candidate"]))
    return registered.intersection(data), source_outcomes(actions, data)


def draw(data, actions, seed):
    """Stratified sampling without replacement. No sample size limits a research turn."""
    registered, access = cohorts(data, actions)
    groups = defaultdict(list)
    for code, row in data.items():
        if code not in registered:
            groups[row["today"]["BOARD_NAME"], access.get(code, "no_request")].append(code)
    strata = []
    for (board, status), codes in sorted(groups.items()):
        # The fixed, independent seed makes membership invariant to row ordering and replay.
        size = len(codes)
        codes.sort(key=lambda c: (_hash([seed, c]), c))
        strata.append(dict(board=board, access=status, size=size, codes=codes[:1 + isqrt(size - 1)]))
    return dict(universe=len(data), population=sum(g["size"] for g in strata),
                sampled=sum(len(g["codes"]) for g in strata), strata=strata)


def freeze(report, data, seed):
    origin = {k: report[k] for k in ("day", "before", "inputs", "snapshot_hash", "boards", "current_inventory")}
    return dict(version=1, seed=seed, **origin, **draw(data, report["actions"], seed))


def directory(history):
    """Describe draws in the authorized workspace. The source and membership are checked on read."""
    summaries = {}
    for day, report in history.items():
        sample = report.get("sample")
        if not sample or sample.get("version") != 1 or sample.get("day") != day:
            continue
        counts = defaultdict(int)
        for group in sample["strata"]:
            counts[group["access"]] += group["size"]
        summaries[day + "/sample"] = dict(universe=sample["universe"], population=sample["population"],
                                          sampled=sample["sampled"], access=dict(counts))
    return summaries


def _verified_market(root, report, *, metadata=None):
    from trade_compass_agent.evaluation.discovery_method_audit import original_market

    data = original_market(root, report, metadata=metadata)
    sample = report["sample"]
    if sample != freeze(report, data, sample["seed"]):
        raise ValueError("different selection")
    return data


def read(root, report):
    """Only the original public universe can validate a saved draw. Never retrofit a legacy day."""
    sample = report.get("sample")
    if not sample:
        return dict(status="unavailable")
    try:
        _verified_market(root, report)
    except (KeyError, ValueError, TypeError, OSError, AttributeError):
        return dict(status="unavailable", gap="historical_inputs_unavailable_or_changed")
    return dict(status="historical", result=sample)


def updates(root, previous, current, data):
    """Counts for the original draw, never inferred misses, new research actions or returns."""
    from trade_compass_agent.ops.trading_calendar import next_trading_day

    try:
        start = previous["day"]
        if (current["before"] != start or current["notice_window"]["start"] != start
                or current["day"] != str(next_trading_day(date.fromisoformat(start)))
                or current["inputs"][0] != previous["inputs"][1]):
            return dict(status="unavailable", gap="discontinuous_observations")
        origin = {}
        before = _verified_market(root, previous, metadata=origin)
        if not all(r.get("notice_window") and r.get("statement_sources") for r in (origin, current)):
            return dict(status="unavailable", gap="different_source_coverage")
    except (KeyError, ValueError, TypeError, OSError, AttributeError, IndexError):
        return dict(status="unavailable", gap="historical_inputs_unavailable_or_changed")

    sample = previous["sample"]
    scope = {"from": start, "as_of": current["day"]}
    if not sample["sampled"]:
        return dict(status="empty", **scope)
    # A restored source can reveal old accounts. Compare only periods observed
    # by both queries, even when the most recent common period has changed.
    gaps = set()
    ends = current["statement_sources"].keys() & origin["statement_sources"].keys()
    if origin["statement_sources"].keys() != current["statement_sources"].keys():
        gaps.add("different_periods")
    for frame in (origin, current):
        if frame["notice_window"].get("missing_time"):
            gaps.add("missing_notice_time")
        for end, source in frame["statement_sources"].items():
            if source["status"] == "execution_failed":
                gaps.add("statement_query_failed")
                ends.discard(end)
            if source.get("missing_time"):
                gaps.add("missing_statement_time")
    groups = {}
    for group in sample["strata"]:
        counts = groups.setdefault(group["access"], dict(sampled=0, matched=0, notices=0, financials=0))
        counts["sampled"] += len(group["codes"])
        for code in group["codes"]:
            if code not in data:
                continue
            counts["matched"] += 1
            old = before[code]
            known = {row[0] for row in old["notices"]}
            row = data[code]
            comparable = {k: v for k, v in row["statements"].items() if k in ends}
            delta = discovery_followup.issuer_changes(old, dict(row, statements=comparable), start, known)
            for kind in ("notices", "financials"):
                counts[kind] += int(kind in delta)

    matched = sum(g["matched"] for g in groups.values())
    if not matched:
        return dict(status="unavailable", gap="no_current_issuers", **scope)
    if matched < sample["sampled"]:
        gaps.add("missing_issuers")
    if not ends:
        for counts in groups.values():
            counts["financials"] = None
    return dict(status="partial" if gaps else "observed", **scope, access=groups, gaps=sorted(gaps))
