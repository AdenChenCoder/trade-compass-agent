"""No future, unscoped or nonconsecutive price observations may enter a judgment's review."""
from copy import deepcopy
import json

import pytest

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation import discovery_reactions as response


def write(root, day, rows):
    frame = dict(day=day, market={k: dict(TRADE_DATE=day, CHANGE_RATE=v, SECUCODE=k,
                                          BOARD_NAME="upstream" if k == "b" else "other")
                                  for k, v in rows.items()})
    digest = _hash(frame)
    (root / f"{day}.json").write_text(json.dumps(dict(data=frame, digest=digest)))
    return dict(day=day, inputs=["prior", digest])


def day_set(root):
    day1, day2, day3, future = "2026-01-09", "2026-01-12", "2026-01-13", "2026-01-14"
    snapshots = {day1: write(root, day1, {"a": 100, "b": 42, "c": 8, "d": 3}),
                 day2: write(root, day2, {"a": 10, "b": 5, "c": 3, "d": -3, "new": 98}),
                 day3: write(root, day3, {"a": -10, "b": 5, "c": 2, "new": 99}),
                 future: write(root, future, {"a": 100, "b": -40, "c": -90})}
    return day1, day2, day3, future, snapshots


def test_one_pass_preserves_independent_references_and_excludes_newcomers(tmp_path, monkeypatch):
    a, b, c, future, history = day_set(tmp_path)
    tracking = [dict(subject="a", day=a, due=["announcement"]), dict(subject="a", day=a, due=["date"], benchmark="b"),
                dict(subject="a", day=b, due=["unresolved"]), dict(subject="b", day=b, due=[])]
    before = deepcopy(history)
    original, reads = response._market, []

    def observe(root, day, inputs):
        reads.append(day)
        return original(root, day, inputs)
    monkeypatch.setattr(response, "_market", observe)
    response.attach(tmp_path, history, tracking, c, history[c]["inputs"])
    assert reads == [a, b, c] and future not in reads and history == before
    row, pair, recent, later = tracking
    assert row["price_response"] == dict(start=a, through=c, status="observed", sessions=2,
                                         subject_pct=-1., reference_pct=2., difference_pp=-3., benchmark=None,
                                         original_peers=2, min_peers=1)
    assert pair["price_response"] == dict(start=a, through=c, status="observed", sessions=2,
                                          subject_pct=-1., reference_pct=10.25, difference_pp=-11.25,
                                          benchmark="b", original_peers=1, min_peers=1)
    assert recent["price_response"]["sessions"] == 1 and not later.get("price_response")


@pytest.mark.parametrize("fault", ["swapped", "unauthorized", "deleted", "changed", "missing", "historic", "boolean",
                                   "wrong_id", "missing_reference", "missing_anchor", "digest"])
def test_gap_does_not_become_a_shorter_window_or_a_different_reference(tmp_path, fault):
    a, b, c, future, history = day_set(tmp_path)
    tracking = [dict(subject="a", day=a, benchmark="b", due=["date"])]
    path = tmp_path / f"{b}.json"
    if fault == "unauthorized":
        history.pop(b)
    elif fault == "swapped":
        history[b] = history[future]
    elif fault == "deleted":
        path.unlink()
    elif fault == "missing_anchor":
        (tmp_path / f"{a}.json").unlink()
    else:
        frame = json.loads(path.read_text())
        rows = frame["data"]["market"]
        if fault == "changed":
            rows["a"]["CHANGE_RATE"] += 1
        elif fault == "digest":
            frame["digest"] = "stale"
        elif fault == "missing":
            del rows["a"]
        elif fault == "missing_reference":
            del rows["b"]
        elif fault == "historic":
            rows["b"]["TRADE_DATE"] = a
        elif fault == "boolean":
            rows["b"]["CHANGE_RATE"] = True
        elif fault == "wrong_id":
            rows["b"]["SECUCODE"] = "d"
        if fault not in {"changed", "digest"}:
            history[b]["inputs"][1] = frame["digest"] = _hash(frame["data"])
        path.write_text(json.dumps(frame))
    response.attach(tmp_path, history, tracking, c, history[c]["inputs"])
    r = tracking[0]["price_response"]
    assert r["status"] == "unavailable" and "subject_pct" not in r
    assert r["start"] == a and r["through"] == c and r["benchmark"] == "b"


@pytest.mark.parametrize('when', ['origin', 'between', 'end'])
@pytest.mark.parametrize('gap', ['suspended', 'unconfirmed'])
def test_no_carried_close_in_subject_benchmark_or_industry(tmp_path, when, gap):
    a, b, c, _, history = day_set(tmp_path)
    day = {'origin': a, 'between': b, 'end': c}[when]
    path = tmp_path / (day + '.json')
    data = json.loads(path.read_text())["data"]
    data["market"]["a"].update(CHANGE_RATE=0, price_gap=gap)
    history[day]["inputs"][1] = _hash(data)
    path.write_text(json.dumps(dict(data=data, digest=_hash(data))))
    subject = dict(subject='a', day=a, due=['date'])
    pair = dict(subject='c', day=a, due=['date'], benchmark='a')
    industry = dict(subject='c', day=a, due=['date'])
    response.attach(tmp_path, history, [subject, pair, industry], c, history[c]["inputs"])
    for note in (subject, pair):
        assert note["price_response"]["status"] == "unavailable"
        assert note["price_response"]["reason"] == gap
    expected = industry["price_response"]
    if when == 'end':
        assert expected["reason"] == "missing_quote"
    elif when == 'between':
        assert expected["min_peers"] == 1 and expected["reference_pct"] == -12.7
    # The offline metric uses the same daily peer mask.
    frames = [json.loads((tmp_path / (d + '.json')).read_text())["data"] for d in [a, b, c]]
    assert len(response.reactions('a', frames[0], frames[1:])) < 2
