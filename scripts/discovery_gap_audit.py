"""Offline 20-session coverage audit of a single frozen GapPlan decision.

Call audit only after locking every decision in a blind panel. No feeds or writes.
Returns are percentage changes, never silently imputed for missing observations.
"""
from collections import defaultdict
from copy import deepcopy
from datetime import date
from statistics import median
from types import SimpleNamespace

from trade_compass_agent.evaluation import discovery_frontier as frontier
from trade_compass_agent.evaluation import discovery_peers as learning
from trade_compass_agent.evaluation.discovery_gap import calibration
from trade_compass_agent.evaluation.discovery_shadow import _numeric


def audit(state, sessions, changes, eligible):
    book = state["frontier"]
    if (not state.get("gap_mode") or not book["stopped"] or state["index"] != 0
            or state.get("lease") or state.get("public_request")
            or any(t["pending"] for t in state["topics"].values())):
        raise ValueError("requires a completed first observation")
    if (len(sessions) != 21 or sorted(set(sessions)) != sessions or sessions[0] != book["day"]
            or set(changes) != set(sessions[1:])):
        raise ValueError("different observation window")
    boards = {code: board for board, members in book["groups"].items() for code in members}
    if len(boards) != sum(map(len, book["groups"].values())) or not set(eligible) <= boards.keys():
        raise ValueError("unbound universe")
    selected = {f["subject"]: f for f in book["forecasts"]}
    if (len(selected) != len(book["forecasts"]) or not selected.keys() <= set(eligible)
            or any(f["after"] != book["day"] or set(f["factors"]) != set(book["groups"][boards[code]])
                   or any(x != 1 for x in f["factors"].values()) or f["due"] != f["sessions"]
                   for code, f in selected.items())):
        raise ValueError("unbound prediction")
    visited = {x["board"] for x in book["history"]}
    path = dict.fromkeys(boards, 1.)
    copy = {"frontier": {"forecasts": deepcopy(book["forecasts"]), "signals": []}}
    if "comparisons" in book:
        comparisons = deepcopy(book["comparisons"])
        if [r["board"] for r in comparisons] != [r["board"] for r in book["history"]] or len(visited) != len(comparisons):
            raise ValueError("different industry history")
        for r in comparisons:
            members = set(book["groups"][r["board"]])
            order = [k for k in selected if k in members]
            if (r["order"] != order or sorted(members.intersection(eligible) - selected.keys()) != r["skipped"]
                    or r["after"] != sessions[0] or r["due"] != r["sessions"] or r["sessions"] != state["marginal"]
                    or r["factors"] != dict.fromkeys(members, 1.)
                    or r["state"] != ("gap" if len(members) < 6 else "pending") or "outcomes" in r):
                raise ValueError("unbound member comparison")
        copy["frontier"]["comparisons"] = comparisons
    for index, day in enumerate(sessions[1:], 1):
        daily = changes[day]
        if any(not _numeric(x) or x < -100 for x in daily.values()):
            raise ValueError("invalid change")
        for code in path.keys() - daily.keys():
            del path[code]
        for code in path:
            path[code] *= 1 + daily[code]/100
        frame = SimpleNamespace(positions=None, day=date.fromisoformat(day),
                                returns={k: (boards[k], daily[k]) for k in daily.keys() & boards.keys()})
        copy["index"] = index
        frontier.advance(copy, frame, None)
        if "comparisons" in book:
            learning.advance(copy["frontier"], frame.returns, index, day)
    counts = defaultdict(list)
    rows = {}
    for code, board in boards.items():
        if code in selected:
            group = "qualified" if selected[code]["qualified"] else "other_research"
        elif code not in eligible:
            group = "ineligible"
        else:
            group = "unselected_peer" if board in visited else "unvisited"
        peers = set(book["groups"][board]) - {code}
        valid = peers & path.keys()
        row = dict(group=group, board=board, peers=len(peers), observed=len(valid),
                   complete=code in path and valid == peers, absolute_pct=None, excess_pp=None)
        if code in path:
            row["absolute_pct"] = 100*(path[code]-1)
            if len(valid) >= 5:
                row["excess_pp"] = 100*(path[code]-median(path[k] for k in valid))
        rows[code] = row
        counts[group].append(row)
    extra = {}
    if "comparisons" in book:
        extra = dict(comparisons=copy["frontier"]["comparisons"], peer_feedback=learning.feedback(copy["frontier"]))
    return dict(**extra, records=rows, cohorts={k: dict(total=len(v), available=summary(v),
                complete=summary([r for r in v if r["complete"]])) for k, v in counts.items()},
                forecasts=copy["frontier"]["forecasts"], feedback=calibration(copy["frontier"]))


def summary(rows):
    known = [r for r in rows if r["excess_pp"] is not None]
    return dict(n=len(known), median_pp=median(r["excess_pp"] for r in known) if known else None,
                both_positive=sum(r["absolute_pct"] > 0 and r["excess_pp"] > 0 for r in known),
                above_ten=sum(r["absolute_pct"] > 0 and r["excess_pp"] > 10 for r in known))
