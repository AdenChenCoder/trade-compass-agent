"""Read one day's public research decisions without treating a suggestion as work performed."""

from trade_compass_agent.evaluation.discovery_sectors import Question, verified


def _require(ok):
    if not ok:
        raise ValueError("inconsistent allocation")


def _text(value):
    _require(isinstance(value, str) and value.strip())
    return value


def _direction(s, opening, choices, studies, closed, history, comparison):
    key, answer = opening["topic"], opening["result"]
    screen = s["topics"][key]
    direction = screen["direction"]
    day = s["frontier"]["day"]
    board = _text(answer["selection"]["subject"])
    question, reason = _text(answer["selection"]["question"]), _text(answer["reason"])
    stats = s["scan"]["overview"][board]
    _require(board == direction["board"] and question == direction["question"] and reason == direction["reason"]
             and stats == direction["stats"] == screen["overview"][board])
    order = [item["subject"] for item in screen.get("peer_reviews", [])]
    picks = [c["selection"] for c in choices if c.get("selection")]
    selected = [v["subject"] for v in picks]
    remaining = screen["summaries"]
    _require(len(set(selected)) == len(selected) and selected[:len(order)] == order
             and len(order)+len(remaining) == stats[1] and not set(order).intersection(remaining))
    ids = []
    for code in order:
        item = studies[code]
        _require(item["board"] == board and item["selection"]["state"] == "verified"
                 and s["topics"]["new/"+code]["peer_parent"] == key)
        ids.append(item["id"])
    pending = alternative = None
    if len(picks) != len(order):
        _require(not closed and len(picks) == len(order)+1)
        code = selected[-1]
        topic = s["topics"]["new/"+code]
        _require(code in remaining and code not in studies and topic["peer_parent"] == key
                 and topic["direction"]["as_of"] == day and topic["direction"]["board"] == board)
        pending = dict(subject=code, question=_text(picks[-1]["question"]))
    if closed:
        _require(history["board"] == comparison["board"] == board and history["question"] == question
                 and comparison["order"] == order and comparison["skipped"] == sorted(remaining)
                 and comparison["reason"] == history["result"])
        if remaining:
            final = choices[-1]
            _require(not final.get("selection") and final["reason"] == history["result"])
            if final.get("preference") == "switch":
                outside = final["outside_board"]
                _require(outside != board and outside in screen["overview"])
                alternative = dict(board=outside, question=_text(final["alternative_question"]),
                                   test=_text(final["decision_test"]))
    return dict(board=board, question=question, reason=reason, candidates=stats[1], completed=closed,
                studies=ids, pending=pending, alternative=alternative)


def _read(s, items):
    book, index = s["frontier"], s["index"]
    day = book["day"]
    decisions, opened, members = [], [], {}
    for e in s["events"]:
        if e["index"] != index:
            continue
        action, key = e["action"], e["topic"]
        if action in {"direction", "value_review", "bulletin_review", "inspected", "market_exhausted"}:
            decisions.append(e)
        if action == "direction" and e["result"]["selection"]:
            _require(key not in members)
            opened.append(e)
            members[key] = []
        if action in {"screened", "empty_sample", "repeated_partition"} and key in members:
            members[key].append(e["result"])

    last = decisions[-1] if decisions else {}
    history = book["history"]
    if last.get("action") == "market_exhausted" and last["topic"] == "market":
        _require(book["stopped"] and not opened and not history and book["stop_reason"] == "no_eligible_sector")
        return dict(state="no_eligible", directions=[])
    scan = s["scan"]
    _require(scan["day"] == day and scan["market"]["receipts"] == s["receipts"])
    comparisons = [r for r in book["comparisons"] if r["after"] == day]
    _require(len(comparisons) == len(history) and len(opened)-len(history) in (0, 1))
    studies = {row["subject"]: row for row in items if row["day"] == day and row["selection"]}
    directions = []
    for n, event in enumerate(opened):
        closed = n < len(history)
        directions.append(_direction(s, event, members[event["topic"]], studies, closed,
                                     history[n] if closed else None, comparisons[n] if closed else None))
    _require(len({v["board"] for v in directions}) == len(directions)
             and sum(len(v["studies"]) for v in directions) == len(studies))
    if not book["stopped"]:
        checking = any(t.get("challenge_reason") and t["pending"] for t in s["topics"].values())
        return dict(state="checking" if checking else "open", directions=directions)
    _require(len(directions) == len(history))
    action = last["action"]
    if action == "market_exhausted":
        _require({r["board"] for r in directions} == scan["overview"].keys())
        return dict(state="exhausted", directions=directions)
    final = last["result"]
    if action == "direction":
        _require(not final["selection"])
    else:
        _require(action in {"value_review", "bulletin_review"} and final["decision"] == "stop"
                 and final["reason"] == book["stop_reason"])
    return dict(state="stopped", directions=directions, reason=_text(final["reason"]))


def _checks(s, directions, events):
    """Link only actual pre-selection screens to subsequent research. Never imply attribution."""
    _require(verified(s))
    checks = s["frontier"]["sector_checks"]
    overview = s["scan"]["overview"]
    unseen = set(overview)
    result = []
    for event in events:
        if event["action"] == "direction" and event["result"].get("selection"):
            unseen.remove(event["result"]["selection"]["subject"])
        if event["action"] != "sector_comparison":
            continue
        index = event["check"]
        if event["repeated"]:
            continue
        row = checks[index]
        question = Question.model_validate(event["result"]["compare"])
        _require(row["boards"].keys() == unseen)
        for b, record in row["boards"].items():
            n, matched, unknown, silent = record["counts"]
            codes, missing = set(record["codes"]), set(record["unknown"])
            _require(n == overview[b][1] and matched == len(codes) and unknown == len(missing)
                     and not codes & missing and matched+unknown <= n
                     and silent == len(codes - s["frontier"]["bulletins"].get(b, {}).keys()))
        opened = []
        for direction in directions:
            board = direction["board"]
            if board in unseen:
                n, matched, unknown, _ = row["boards"][board]["counts"]
                opened.append(dict(board=board, tested=n, matched=matched, unknown=unknown))
        result.append(dict(question=question.question, match=question.match, opened=opened, **event["counts"]))
    return result


def allocation(s, items):
    """A missing link should not hide a review that still has its own evidence."""
    if not s.get("gap_mode") or "comparisons" not in s.get("frontier", {}) or s["index"] < 0:
        return None
    try:
        view = _read(s, items)
        events = [e for e in s["events"] if e["index"] == s["index"]]
        if s["frontier"].get("sector_checks") or any(e["action"] == "sector_comparison" for e in events):
            try:
                view["checks"] = _checks(s, view["directions"], events)
            except (KeyError, TypeError, ValueError, AttributeError, IndexError):
                view["checks"] = None
        return view
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        return dict(state="unverified")
