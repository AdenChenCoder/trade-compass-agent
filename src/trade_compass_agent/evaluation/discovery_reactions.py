"""Recompute public price reactions only through the current close. No trading P&L."""
from datetime import date
import json
from math import isfinite
from statistics import median

from trade_compass_agent.evaluation.discovery_shadow import _hash, _numeric
from trade_compass_agent.llm.providers import check_execution_active
from trade_compass_agent.ops.trading_calendar import next_trading_day


def _peers(subject, opening):
    board = opening.get(subject, {}).get("BOARD_NAME")
    return {k for k, row in opening.items() if board and k != subject and row.get("BOARD_NAME") == board}


def _gap(market, subject, benchmark=None):
    for code in (subject, benchmark):
        if code and (gap := market.get(code, {}).get("price_gap")):
            return gap
    return None


def _step(day, market, subject, peers):
    def change(code):
        row = market.get(code, {})
        n = row.get("CHANGE_RATE")
        if (not row.get("price_gap") and str(row.get("TRADE_DATE"))[:10] == day and row.get("SECUCODE", code) == code
                and _numeric(n) and n >= -100):
            return n

    actual = change(subject)
    values = [v for k in peers if (v := change(k)) is not None]
    if actual is None or not values:
        return None
    reference = median(values)
    return dict(day=day, change=actual, peers=len(values), median=reference, excess_points=actual-reference)


def reactions(subject, current, later):
    """Offline experiment series. For active research use only the bound receipts below."""
    if _gap(current["market"], subject):
        return []
    peers = _peers(subject, current["market"])
    day = date.fromisoformat(current["day"])
    output = []
    for frame in later:
        day = next_trading_day(day)
        if frame["day"] != str(day) or not (step := _step(str(day), frame["market"], subject, peers)):
            break
        output.append(step)
    return output


def _market(root, day, inputs):
    """A frame in the directory is not authority to use that frame."""
    check_execution_active()
    try:
        if not isinstance(inputs, list) or len(inputs) != 2:
            return None
        frame = json.loads((root / f"{date.fromisoformat(day)}.json").read_text(encoding="utf8"))
        data = frame["data"]
        if (data["day"] != day or _hash(data) != inputs[1] or not isinstance(data["market"], dict)
                or frame.get("digest") != inputs[1]):
            return None
        return {code: row for code, row in data["market"].items() if isinstance(row, dict)
                and row.get("SECUCODE") == code and str(row.get("TRADE_DATE"))[:10] == day}
    except (KeyError, ValueError, TypeError, OSError, OverflowError):
        return None


def attach(root, history, due, day, inputs):
    """Group by origin and comparator, streaming each eligible close at most once."""
    groups = {}
    for n in due:
        if n["due"] and n["day"] in history and n["day"] < day:
            queries = groups.setdefault(n["day"], {})
            if n.get("members"):
                # A self-chosen sample has no implicit portfolio weights or index return.
                n["member_reactions"] = {}
                for code in n["members"]:
                    queries.setdefault((code, None), []).append((n["member_reactions"], code))
            else:
                queries.setdefault((n["subject"], n.get("benchmark")), []).append((n, "price_response"))
    _resolve(root, history, groups, day, inputs)


def panel(root, history, start, through, subjects):
    """Same public benchmark as a due judgment, without creating judgments for the other companies."""
    rows = {}
    groups = {start: {(code, None): [(rows, code)] for code in subjects}}
    _resolve(root, history, groups, through, history[through]["inputs"])
    return rows


def _resolve(root, history, groups, day, inputs):
    if not groups:
        return
    pending = []
    start = min(groups)
    for current in [*sorted(d for d in history if start <= d < day), day]:
        if not pending and current not in groups:
            continue
        market = _market(root, current, inputs if current == day else history[current].get("inputs"))
        remaining = []
        for row in pending:
            # Partial intervals cannot be silently shortened, spliced or bridged after a gap.
            if current != str(next_trading_day(row["last"])) or not market:
                row["summary"].update(status="unavailable", reason="missing_session")
                continue
            if gap := _gap(market, row["subject"], row["summary"]["benchmark"]):
                row["summary"].update(status="unavailable", reason=gap)
                continue
            step = _step(current, market, row["subject"], row["peers"])
            if not step:
                row["summary"].update(status="unavailable", reason="missing_quote")
                continue
            row["factor"] *= 1 + step["change"] / 100
            row["reference"] *= 1 + step["median"] / 100
            row["minimum"] = min(row["minimum"], step["peers"])
            row["sessions"] += 1
            row["last"] = date.fromisoformat(current)
            if current != day:
                remaining.append(row)
                continue
            value = 100 * (row["factor"] - 1)
            reference = 100 * (row["reference"] - 1)
            excess = value - reference
            if not all(isfinite(v) for v in (value, reference, excess)):
                row["summary"].update(status="unavailable", reason="missing_quote")
                continue
            row["summary"].update(status="observed", sessions=row["sessions"], subject_pct=round(value, 6),
                                  reference_pct=round(reference, 6), difference_pp=round(excess, 6),
                                  min_peers=row["minimum"], original_peers=len(row["peers"]))
        pending = remaining
        # Index original membership once even for a whole-market comparison.
        by_board = {}
        if current in groups and market:
            for subject, row in market.items():
                board = row.get("BOARD_NAME")
                if isinstance(board, str) and board:
                    by_board.setdefault(board, set()).add(subject)
        for (code, benchmark), notes in groups.get(current, {}).items():
            summary = dict(start=current, through=day, benchmark=benchmark)
            for target, field in notes:
                target[field] = summary
            if not market or code not in market or (benchmark and (benchmark not in market or code == benchmark)):
                summary.update(status="unavailable", reason="missing_origin")
                continue
            if gap := _gap(market, code, benchmark):
                summary.update(status="unavailable", reason=gap)
                continue
            board = market[code].get("BOARD_NAME")
            group = by_board.get(board) if isinstance(board, str) else None
            peers = {benchmark} if benchmark else (group or set()) - {code}
            pending.append(dict(summary=summary, subject=code, peers=peers, minimum=len(peers),
                                factor=1., reference=1., sessions=0, last=date.fromisoformat(current)))
