"""A dated omission audit must be independent of later returns, current industries and the research agenda."""
from copy import deepcopy
from types import SimpleNamespace
import json
import sys

import pytest

from test_discovery_inventory import feed
from test_discovery_settings import (BotSupervisor, at, change, cycle, daily, mock_research, setup, worker)
from trade_compass_agent.evaluation import discovery_method_audit as audit, discovery_native as native
from trade_compass_agent.evaluation import discovery_sampling as survey


def rows(n):
    return {f"{i:06}.SZ": {"today": {"BOARD_NAME": "A" if i < 10 else "B"}} for i in range(n)}


def tool(i, status):
    code = f"{i:06}.SZ"
    return dict(tool="research_data", key=f"{code}/quality", status=status, receipt={"subject": code})


def test_sampling_uses_frozen_nonselected_groups_and_actual_direct_receipts():
    data = rows(26)
    actions = [tool(1, "observed"), tool(2, "historical"), tool(3, "unavailable"),
               tool(4, "execution_failed"), tool(4, "unavailable"), tool(1, "unavailable"),
               dict(tool="record_review", status="staged", decision=dict(subject="方向", members=["000005.SZ", "000006.SZ"])),
               dict(tool="record_comparison", status="staged",
                    comparison=dict(benchmark="000007.SZ", candidate="000008.SZ")),
               dict(tool="record_review", status="staged", decision=dict(subject="000009.SZ")),
               dict(tool="read_snapshot", status="observed", key="*")]
    sample = survey.draw(data, actions, "test-seed")
    assert sample == survey.draw(dict(reversed(list(data.items()))), actions[::-1], "test-seed")
    assert sample["population"] == 21 and sample["universe"] == 26 and sample["sampled"] == 9
    groups = {(row["board"], row["access"]): row for row in sample["strata"]}
    for i, access in enumerate(("no_request", "observed", "reused", "unavailable", "execution_failed")):
        subgroup = groups["A", access]
        assert subgroup["size"] == 1 and subgroup["codes"] == [f"{i:06}.SZ"]
    latter = groups["B", "no_request"]
    assert (latter["size"], len(latter["codes"])) == (16, 4)
    assert len(set(latter["codes"])) == 4
    assert all(data[c]["today"]["BOARD_NAME"] == "B" for c in latter["codes"])
    assert sample != survey.draw(data, actions, "a-different-seed")


def test_only_registration_counts_as_selection_and_all_selected_is_empty():
    staged = dict(tool="record_review", status="staged", decision=dict(subject="000000.SZ"))
    assert survey.draw(rows(1), [staged], "seed")["strata"] == []
    assert survey.draw(rows(1), [dict(staged, status="invalid")], "seed")["population"] == 1
    assert survey.draw(rows(0), [], "seed")["sampled"] == 0


def test_sampling_is_not_a_predefined_research_quota():
    group = survey.draw(rows(1010), [], "seed")["strata"][1]
    assert group["size"] == 1000 and len(group["codes"]) == 32


def test_prior_unselected_issuers_are_available_to_agent_programs_and_reaudit(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    daily.configure(svc, cfg, args.bot_id, change())
    key = f"{args.start}/sample"
    seen = []

    def act(execute):
        def ask(name, **params):
            return json.loads(execute(SimpleNamespace(name=name, arguments=json.dumps(params))))
        if seen:
            menu = ask("list_workspace", day="*")["samples"]
            assert menu == {key: dict(universe=24, population=24, sampled=12, access={"no_request": 24})}
            assert ask("list_workspace", day=str(args.start))["samples"] == menu
            assert "samples" not in ask("list_workspace", day=str(args.end))
            assert ask("read_history", key=f"{args.end}/sample")["status"] == "unavailable"
            if sys.platform == "darwin":
                assert ask("run_python", code=program)["output"].strip() == "none"
            result = ask("read_history", key=key)
            assert result["status"] == "historical"
            assert result["result"]["population"] == 24 and result["result"]["sampled"] == 12
            assert ask("research_data", key=key)["status"] == "invalid_request"
            if sys.platform == "darwin":
                assert ask("run_python", code=program)["output"].strip() == "24 12 10 20"
        seen.append(True)

    program = f"""h=evidence.get('{key}')
if h:
    v=h['result']
    print(len(v['market']),v['sampled'],v['market']['000000.SZ']['today']['CLOSE_PRICE'],data['000000.SZ']['today']['CLOSE_PRICE'])
else:
    print('none')"""

    def changed(day, period, **kw):
        frame = feed(24)(day, period, **kw)
        if day == args.end:
            frame["market"]["000000.SZ"].update(CLOSE_PRICE=20, BOARD_NAME="另一行业")
        return frame

    calls = mock_research(monkeypatch, act)
    monkeypatch.setattr(worker.shadow, "capture", changed)
    for day in [args.start, args.end, args.end]:
        at(monkeypatch, day)
        sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            cycle(sup)
        finally:
            sup.stop()
    assert len(seen) == 2
    assert key not in calls[0][0].content and key in calls[1][0].content
    first, second = worker.history(svc, args.bot_id)["native_reports"]
    assert not first["failure"] and not second["failure"]
    assert first["sample"]["sampled"] == 12 and second["sample"]["sampled"] == 13
    root = next(tmp_path.rglob(f"{args.start}.json")).parent
    assert native._previous({first["day"]: first}, key, root)["status"] == "historical"
    legacy = dict(first)
    legacy.pop("sample")
    assert native._previous({first["day"]: legacy}, key, root)["status"] == "unavailable"
    altered = deepcopy(first)
    altered["sample"]["strata"][0]["codes"].pop()
    assert native._previous({first["day"]: altered}, key, root)["status"] == "unavailable"
    if sys.platform == "darwin":
        index = len(second["actions"]) - 1
        _, evidence = audit.original_inputs(root, second, index)
        assert evidence[key]["status"] == "historical"
        changed = deepcopy(second)
        next(a for a in changed["actions"] if a.get("sample"))["sample"]["population"] = 9999
        with pytest.raises(ValueError):
            audit.original_inputs(root, changed, index)
    path = root / f"{first['before']}.json"
    path.write_text("{}")
    assert native._previous({first["day"]: first}, key, root)["status"] == "unavailable"
    if sys.platform == "darwin":
        with pytest.raises((KeyError, ValueError)):
            audit.original_inputs(root, second, index)


def test_reopening_an_interrupted_sample_keeps_the_exact_draw_and_permissions(tmp_path, monkeypatch):
    from trade_compass_agent.bots.store import BotService
    from trade_compass_agent.llm.providers import ChatCompletion
    svc, cfg, args = setup(tmp_path)
    args.native_research = True
    monkeypatch.setattr(worker.shadow, "capture", feed(24))
    prior = []
    key = f"{args.start}/sample"

    def run(messages, *, execute_tool, **kwargs):
        def use(name, **params):
            return json.loads(execute_tool(SimpleNamespace(name=name, arguments=json.dumps(params))))
        if args.as_of == args.end:
            result = use("read_history", key=key)
            if not prior:
                assert result["status"] == "historical"
                prior.append(result["result"])
                raise RuntimeError("simulated interruption after reading the sample")
            assert result["status"] == "duplicate"
            assert use("recall_action", index="0")["result"] == prior[0]
            if sys.platform == "darwin":
                code = f"print(len(evidence['{key}']['result']['market']))"
                assert use("run_python", code=code)["output"].strip() == "24"
        use("read_snapshot", key="000002.SZ")
        return ChatCompletion(provider="codex", model="test", content="仅复核此前资料。")

    class Lane(worker.BotDiscovery):
        def __init__(self, *a):
            super().__init__(*a, factory=lambda _: SimpleNamespace(run_agent=run))

    monkeypatch.setattr(worker, "BotDiscovery", Lane)
    first = worker.run(svc, cfg, args)["native_reports"][0]
    args.as_of = args.end
    interrupted = worker.run(svc, cfg, args)
    assert interrupted["native_progress"]["interrupted"] and prior == [first["sample"]]
    restart = BotService(cfg.data_dir, cfg.memory_dir)
    assert worker.run(restart, cfg, args) == interrupted
    args.resume_native = True
    done = worker.run(restart, cfg, args)
    assert done["status"] == "stopped" and len(done["native_reports"]) == 2
    assert done["native_reports"][0] == first
    assert done["native_reports"][1]["actions"][0]["sample"] == prior[0]
    state = dict(events=[dict(action="native_report", result=dict(first, benchmark_scope="old-grant"))])
    history = native._history(state, dict(day=str(args.end), benchmark_scope="changed", sources_enabled=True))
    assert native._previous(history, key, tmp_path)["status"] == "unavailable"


@pytest.mark.parametrize("reverse", [True, False])
def test_history_and_omission_sample_agree_on_failed_access(reverse):
    data = rows(5)
    actions = [tool(i, "execution_failed") for i in (0, 1, 2, 4)]
    actions.extend([tool(0, "unavailable"), tool(1, "observed"), tool(2, "historical"), tool(3, "unavailable")])
    if reverse:
        actions.reverse()
    by_board, by_day = native.source_activity({"day": {"actions": actions}}, data)
    _, cohort = survey.cohorts(data, actions)
    assert list(cohort[key] for key in sorted(cohort)) == [
        "execution_failed", "observed", "reused", "unavailable", "execution_failed"]
    assert cohort == by_day["day"]
    assert by_board["A"] == dict(observed=1, reused=1, unavailable=1, execution_failed=2, subjects=2)
