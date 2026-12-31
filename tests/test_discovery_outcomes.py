"""A retrospective price observation must never stand in for a forward research finding."""
from copy import deepcopy
from datetime import date
import json
import sys
from types import SimpleNamespace

import pytest

from test_discovery_inventory import feed
from test_discovery_settings import setup, worker
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.evaluation import discovery_native as native, discovery_method_audit as audit
from trade_compass_agent.evaluation import discovery_reactions as reactions, discovery_sampling as survey
from trade_compass_agent.llm.providers import ChatCompletion

DAYS = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09"]
KEY = DAYS[1]+"/response/"+DAYS[3]
A, B, C, D = [f"{i:06}.SZ" for i in range(4)]


def snapshots(root):
    history = {}
    inputs = []
    for i, day in enumerate(DAYS):
        frame = feed(12)(date.fromisoformat(day), date(2025, 9, 30))
        rows = frame["market"]
        for code, values in {A: [1, 90, 10, -10, 60], B: [1, 70, 3, 2, -60], C: [1, 3, -3, 1, 85],
                             D: [1, 0, 5, -5, -80]}.items():
            rows[code]["CHANGE_RATE"] = values[i]
        if i > 1:
            rows[A]["BOARD_NAME"] = "新行业"
        if i == 3:
            rows.pop(D)
        digest = native._hash(frame)
        (root / (day + ".json")).write_text(json.dumps(dict(data=frame, digest=digest)))
        inputs.append(digest)
        if not i:
            continue
        boards = sorted({row["BOARD_NAME"] for row in rows.values()})
        packet = dict(day=day, market=dict(before=DAYS[i-1], current_inventory=True, receipts=inputs[-2:]),
                      summaries=boards)
        data = native.snapshot(root, packet, dict(receipts=inputs[-2:]))
        actions = [dict(tool="record_review", status="staged", decision=dict(subject=B)),
                   dict(tool="research_data", key=C+"/quality", status="execution_failed", receipt=dict(subject=C)),
                   dict(tool="research_data", key=B+"/quality", status="observed", receipt=dict(subject=B))]
        report = dict(day=day, before=DAYS[i-1], inputs=inputs[-2:], current_inventory=True, boards=boards,
                      actions=actions, snapshot_hash=native._hash(data), failure=None, verification="not_reviewed")
        report["sample"] = survey.freeze(report, data, "fixed")
        history[day] = report
    return history


def of(root, history, key=KEY, today=DAYS[3]):
    from trade_compass_agent.evaluation.discovery_outcomes import Windows

    reader = Windows(root, {k: v for k, v in history.items() if k < today}, today, history[today]["inputs"])
    summary = reader.read(key)
    return reader, summary


def test_frozen_origin_and_design_weights_match_individual_research_outcomes(tmp_path, monkeypatch):
    history = snapshots(tmp_path)
    original = deepcopy(history)
    read = reactions._market
    fetched = []

    def record(root, day, inputs):
        fetched.append(day)
        return read(root, day, inputs)

    monkeypatch.setattr(reactions, "_market", record)
    reader, value = of(tmp_path, history)
    assert history == original and fetched == DAYS[1:4]
    assert value["status"] == "historical"
    summary = value["result"]
    assert summary["status"] == "partial" and summary["sessions"] == 2
    assert summary["universe"] == 12 and summary["observed"] == 11
    assert summary["unregistered"] == 11 and summary["observed_unregistered"] == 10
    assert "rows" not in summary and "winners" not in summary
    action = dict(tool="read_history", status=value["status"], key=KEY, digest=native._hash(value),
                  request_hash=native._hash(["read_history", {"key": KEY}, None]), response=reader.basis(KEY))
    result = audit.program_evidence(tmp_path, [action], DAYS[3], windows=reader)[KEY]["result"]
    assert reader.read(KEY) == value and fetched == DAYS[1:4]
    assert result == audit.program_evidence(tmp_path, [action], DAYS[3])[KEY]["result"]
    rows = result["rows"]
    assert rows[A]["subject_pct"] == -1 and rows[A]["board"] == "分组0"
    assert rows[A]["reference_pct"] == 4.545 and rows[A]["difference_pp"] == -5.545
    assert rows[A]["min_peers"] == 2 and rows[A]["original_peers"] == 3
    assert rows[D]["status"] == "unavailable" and "difference_pp" not in rows[D]
    assert rows[B]["registered"] and not rows[B]["sampled"] and "probability" not in rows[B]
    assert rows[C]["access"] == "execution_failed" and rows[C]["probability"] == 1
    draw = history[DAYS[1]]["sample"]
    assert sum(row["sampled"] for row in rows.values()) == draw["sampled"]
    sampled = [row for row in rows.values() if row["sampled"]]
    assert sum(1/row["probability"] for row in sampled) == pytest.approx(draw["population"])
    notes = [dict(subject=k, day=DAYS[1], due=["date"]) for k in rows]
    reactions.attach(tmp_path, history, notes, DAYS[3], history[DAYS[3]]["inputs"])
    for note in notes:
        expected = note["price_response"]
        assert all(rows[note["subject"]][field] == v for field, v in expected.items())
    # End date is the Agent's choice. An earlier end cannot use any later observations.
    fetched.clear()
    _, earlier = of(tmp_path, history, key=DAYS[1]+"/response/"+DAYS[2])
    assert earlier["result"]["sessions"] == 1 and earlier["result"]["observed"] == 12
    assert fetched == DAYS[1:3]


@pytest.mark.parametrize("change", [
    "gap", "swapped", "legacy", "tampered", "missing", "empty", "future", "same_day", "unknown", "other_scope",
    "no_sources", "failed", "live_web", "bad_order", "path",
])
def test_unavailable_never_reads_future_or_fills_a_gap_from_an_unbound_file(tmp_path, monkeypatch, change):
    history = snapshots(tmp_path)
    key = KEY
    first, middle = history[DAYS[1]], history[DAYS[2]]
    if change == "gap":
        history.pop(DAYS[2])
    elif change == "swapped":
        middle["inputs"][0] = "f"*64
    elif change == "legacy":
        del first["sample"]
    elif change == "tampered":
        first["sample"]["strata"][0]["codes"].clear()
    elif change == "missing":
        (tmp_path/(DAYS[2]+".json")).unlink()
    elif change == "empty":
        (tmp_path/(DAYS[2]+".json")).write_text("{}")
    elif change in ("other_scope", "failed", "no_sources", "live_web"):
        if change == "other_scope":
            middle["benchmark_scope"] = "previous"
        if change == "failed":
            middle["failure"] = "execution_failed"
        if change == "live_web":
            middle["live_web"] = True
        events = [dict(action="native_report", result=r) for r in history.values()]
        scope = native._history(dict(events=events), dict(day=DAYS[3], live_web=False,
                                                         sources_enabled=change != "no_sources"))
        history = {**scope, DAYS[3]: history[DAYS[3]]}
    elif change == "path":
        key = "../"+KEY
    else:
        key = {"future": DAYS[1]+"/response/"+DAYS[4], "same_day": DAYS[1]+"/response/"+DAYS[1],
                "unknown": "2025-12-01/response/"+DAYS[2], "bad_order": DAYS[2]+"/response/"+DAYS[1]}[change]
    calls = []
    original = reactions._market

    def guard(root, day, inputs):
        calls.append(day)
        return original(root, day, inputs)

    monkeypatch.setattr(reactions, "_market", guard)
    reader, value = of(tmp_path, history, key)
    assert value["status"] == "unavailable" and "rows" not in value
    assert reader.basis(key) is None and DAYS[4] not in calls
    if change in ("gap", "other_scope", "failed", "no_sources", "live_web"):
        assert DAYS[2] not in calls


@pytest.mark.parametrize("change", ["response", "digest", "day", "input", "action", "origin"])
def test_old_program_cannot_silently_use_later_or_corrupt_response(tmp_path, change):
    history = snapshots(tmp_path)
    reader, value = of(tmp_path, history)
    a = dict(tool="read_history", key=KEY, status="historical", response=deepcopy(reader.basis(KEY)),
             digest=native._hash(value), request_hash=native._hash(["read_history", {"key": KEY}, None]))
    day = DAYS[3]
    if change == "day":
        day = DAYS[2]
    elif change == "action":
        a["request_hash"] = "1"*64
    elif change == "digest":
        a["digest"] = "3"*64
    elif change == "input":
        (tmp_path/(DAYS[2]+".json")).write_text("{}")
    elif change == "origin":
        (tmp_path/(DAYS[0]+".json")).write_text("{}")
    elif change == "response":
        a["response"]["registered"] = []
    with pytest.raises(ValueError):
        audit.program_evidence(tmp_path, [a], day)


def test_native_tool_rebuilds_an_interrupted_window_and_reproduces_its_program(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    args.native_research = True
    monkeypatch.setattr(worker.shadow, "capture", feed(24))
    key = f"{args.start}/response/{args.end}"
    answers = []

    def run(messages, *, execute_tool, max_calls, timeout, **kwargs):
        assert timeout is None and max_calls is None

        def use(name, **params):
            return json.loads(execute_tool(SimpleNamespace(name=name, arguments=json.dumps(params))))

        if args.as_of == args.end:
            assert "/response/" in messages[0].content
            if not answers:
                assert use("research_data", key=key)["status"] == "invalid_request"
                result = use("read_history", key=key)
                assert result["status"] == "historical" and result["result"]["observed"] == 24
                answers.append(result)
                raise RuntimeError("simulate interruption after reading reactions")
            assert use("read_history", key=key)["status"] == "duplicate"
            assert use("recall_action", index="0") == answers[0]
            if sys.platform == "darwin":
                program = f"r=evidence['{key}']['result']['rows'];print(len(r),sum(v['sampled'] for v in r.values()))"
                assert use("run_python", code=program)["output"] == "24 12\n"
            note = dict(action="alert", subject=A, source=key, finding="事后异动", method="比较相对反应",
                        invalidate="收入未改善", revisit="2026-02-01")
            assert use("record_review", note=json.dumps(note))["status"] == "invalid"
        use("read_snapshot", key=A)
        return ChatCompletion(provider="codex", model="test", content="只复查，不推断当时机会。")

    class Lane(worker.BotDiscovery):
        def __init__(self, *params):
            super().__init__(*params, factory=lambda _: SimpleNamespace(run_agent=run))

    monkeypatch.setattr(worker, "BotDiscovery", Lane)
    first = worker.run(svc, cfg, args)["native_reports"][0]
    args.as_of = args.end
    interrupted = worker.run(svc, cfg, args)
    assert interrupted["native_progress"]["interrupted"] and answers
    restarted = BotService(cfg.data_dir, cfg.memory_dir)
    assert worker.run(restarted, cfg, args) == interrupted
    args.resume_native = True
    final = worker.run(restarted, cfg, args)
    assert final["status"] == "stopped" and final["native_reports"][0] == first
    report = final["native_reports"][1]
    assert not report["failure"] and not report["decisions"] and report["consulted_days"] == [str(args.start)]
    assert report["actions"][0]["key"] == key and "rows" not in report["actions"][0]["response"]
    if sys.platform == "darwin":
        root = next(tmp_path.rglob(f"{args.start}.json")).parent
        _, evidence = audit.original_inputs(root, report, 1)
        assert len(evidence[key]["result"]["rows"]) == 24
        assert evidence[key]["result"]["rows"][B]["difference_pp"] == 0
        history = {report["day"]: report}
        ref = report["day"] + "/1"
        assert audit.audit(root, history, ref, "")["output"] == "24 12\n"
        # Break only the earlier sample baseline, leaving the program's own two closes intact.
        (root/f"{first['before']}.json").write_text("{}")
        assert audit.audit(root, history, ref, "") == dict(
            status="unavailable", gap="historical_inputs_unavailable_or_changed")


def test_all_measurable_quotes_missing_is_not_a_partly_successful_measurement(tmp_path):
    history = snapshots(tmp_path)
    middle = DAYS[2]
    path = tmp_path / (middle + ".json")
    frame = json.loads(path.read_text())["data"]
    for row in frame["market"].values():
        row["CHANGE_RATE"] = None
    digest = native._hash(frame)
    path.write_text(json.dumps(dict(data=frame, digest=digest)))
    history[middle]["inputs"][1] = history[DAYS[3]]["inputs"][0] = digest
    _, result = of(tmp_path, history)
    assert result["status"] == "historical"
    assert result["result"]["status"] == "unavailable"
    assert result["result"]["observed"] == result["result"]["observed_sampled"] == 0


def test_reaction_comparison_preserves_parent_cancellation(tmp_path):
    from trade_compass_agent.llm.providers import llm_request_deadline, LLMExecutionCancelled

    history = snapshots(tmp_path)
    with llm_request_deadline(None, is_cancelled=lambda: True), pytest.raises(LLMExecutionCancelled):
        of(tmp_path, history)


def test_intervening_report_without_primary_chain_is_not_a_valid_close(tmp_path):
    history = snapshots(tmp_path)
    history[DAYS[2]]["inputs"] = []
    _, result = of(tmp_path, history)
    assert result["status"] == "unavailable"
