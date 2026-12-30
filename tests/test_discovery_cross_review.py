"""Offline comparison must not import private context or duplicate peer votes."""
import importlib.util
from pathlib import Path

import pytest

from trade_compass_agent.llm.providers import ChatMessage

spec = importlib.util.spec_from_file_location(
    "cross_review", Path(__file__).parents[1] / "scripts" / "discovery_cross_review.py")
cross = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cross)


def report(**overrides):
    note = dict(day="2026-01-06", subject="000001.SZ", hypothesis="现金流改善",
                finding="仅见单季变化", invalidate="回款恶化", action="watch", source=None)
    return dict(dict(day=note["day"], inputs=["one", "two"], live_web=False, failure=None,
                     prior_day=None, benchmarks=[], benchmark_scope=None, comparisons=[],
                     public_symbols=[], report="private", actions=["private"], decisions=[note]), **overrides)


@pytest.mark.parametrize("change", [
    dict(inputs=["two", "one"]), dict(day="2026-01-07"), dict(live_web=True),
    dict(failure="no_evidence"), dict(prior_day="2026-01-05"), dict(benchmark_scope="private"),
    dict(benchmarks=["x"]), dict(public_symbols=["x"]), dict(comparisons=["x"]),
])
def test_isolate_cross_review(change):
    with pytest.raises(ValueError):
        cross.handoff([report(), report(**change)], "2026-01-06", ["one", "two"])


def test_peer_hypotheses_preserve_conflict_without_votes():
    first, second, third = report(), report(), report()
    second["decisions"][0]["action"] = "alert"
    third["decisions"][0]["finding"] = "应收增加"
    def project(*rows):
        return cross.handoff(rows, first["day"], first["inputs"])
    assert project(first, second, third) == project(third, first)
    assert len(project(first, third)) == 2
    assert all(set(row) == {"subject", "hypothesis", "finding", "invalidate", "source"}
               for row in project(first, third))
    assert project(report(decisions=[])) == []
    third["decisions"][0]["parent"] = "2026-01-05"
    with pytest.raises(ValueError):
        project(first, third)


def test_real_tool_configuration_passes_through_unmodified():
    class ClientDouble:
        def run_agent(self, messages, **kwargs):
            return messages, kwargs
    original = ChatMessage(role="user", content="观察日")
    agent = cross.EvaluationClient(ClientDouble(), cross.EXPLORE)
    options = dict(tools=[], execute_tool=object(), max_calls=None, timeout=None)
    messages, received = agent.run_agent([original], **options)
    assert received == options
    assert original.content == "观察日"
    assert messages[0].content == original.content + "\n" + cross.EXPLORE


def score_module():
    score_spec = importlib.util.spec_from_file_location(
        "cross_score", Path(__file__).parents[1] / "scripts" / "discovery_cross_score.py")
    score = importlib.util.module_from_spec(score_spec)
    score_spec.loader.exec_module(score)
    return score


def test_reaction_requires_next_session_and_excludes_subject_and_new_listings():
    score = score_module()
    current = dict(day="2026-01-05", market={k: dict(BOARD_NAME="行业") for k in "abc"})
    def frame(day):
        return dict(day=day, market={k: dict(TRADE_DATE=day, CHANGE_RATE=v)
                                     for k, v in zip("abcd", [2, 0, -2, 100])})
    day = frame("2026-01-06")
    rows = score.reactions("a", current, [day, frame("2026-01-08")])
    assert rows == [dict(day=day["day"], change=2, peers=2, median=-1, excess_points=3)]
    day["market"]["a"]["TRADE_DATE"] = current["day"]
    assert not score.reactions("a", current, [day])


def test_cost_keeps_unknowns_and_does_not_mix_jobs(tmp_path):
    import sqlite3
    score = score_module()
    with sqlite3.connect(tmp_path / "llm_usage.db") as db:
        db.execute("""CREATE TABLE llm_usage_calls(run_id,provider,model,status,prompt_tokens,
                    completion_tokens,cached_tokens,total_tokens,duration_ms,billed_currency,billed_amount)""")
        db.executemany("INSERT INTO llm_usage_calls VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
            ("a", "codex", "m", "completed", 7, 3, 5, 10, 50, "", None),
            ("b", "codex", "m", "completed", 5, 7, 2, 12, 30, "USD", 0.5),
        ])
    cost = score.usage(tmp_path, "a", "m")
    assert "amount" not in cost and cost["total_tokens"] == 10 and cost["cached_tokens"] == 5
    assert score.usage(tmp_path, "b", "m")["amount"] == 0.5
    with pytest.raises(ValueError):
        score.usage(tmp_path, "missing", "m")
