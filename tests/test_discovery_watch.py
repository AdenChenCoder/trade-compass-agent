import json
from types import SimpleNamespace

import pytest

from trade_compass_agent.config import AppConfig, LLMConfig
from trade_compass_agent.evaluation.discovery_replay import ReplayCase, replay
from trade_compass_agent.evaluation.discovery_watch import advance
from trade_compass_agent.llm.providers import ChatCompletion


def timestamp(day):
    return f"2025-05-{day:02}T12:00:00+08:00"


def row(key, subject, kind="document", day=1, **kw):
    return dict(id=key, subject=subject, kind=kind, tool="sample", source="test",
                observed_at=timestamp(day), available_at=timestamp(day), payload={"value": key}) | kw


def scenario(subject, **changes):
    fields = dict(driver="test", horizon=timestamp(20), currency="CNY", spot=10, favorable=12,
                  stress=9, probability="0.5", basis="synthetic") | changes
    return row("v" + subject, subject, day=2, tool="valuation_scenario", payload=fields)


def case(day=1, *more):
    return ReplayCase(as_of=timestamp(day), receipts=[
        row("position", "A", "portfolio"), row("a", "A"), row("b", "B"), row("unread", "B"),
        row("m", "B", "market"), *more])


def seed():
    original = case()
    choice = dict(subject="A", reason="r", alternative="a", question="q", evidence=["position"], request=["a"])
    bodies = {r.id: r.model_dump(mode="json") for r in original.snapshot()}
    return replay(original) | dict(
        status="evaluated", model={"provider": "codex", "model": "mock"},
        screening={"selection": choice, "rationale": "r"}, reads=[bodies["a"]],
        follow_up={"question": "compare", "candidates": ["B"], "request": ["b"]},
        additional_reads=[bodies["b"]],
        comparison={"peers": [dict(subject="B", direction="aligned", mechanism="m", risk="r", evidence=["b"])],
                    "next_check": "price"})


def step(root, source, *answers, prior=None):
    def complete(messages, *, tools):
        assert tools == []
        packet = json.loads(messages[-1].content)
        packets.append(packet)
        answer = answers[len(packets) - 1]
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, ChatCompletion):
            return answer
        return ChatCompletion(content=json.dumps(answer), provider="codex", model="mock")

    packets = []
    config = AppConfig(llm=LLMConfig(provider="codex", model="mock"), data_dir=root / "data", memory_dir=root / "mem")
    results = advance(source, prior or seed(), root / "journal", config,
                      factory=lambda _: SimpleNamespace(complete=complete))
    assert len(packets) == len(answers)
    return results[0]


def answer(decision="wait", evidence=("a", "b")):
    return dict(decision=decision, explanation="why", counterevidence="risk", next_check="terms", evidence=evidence)


def test_restart_new_facts_bound_to_subject_and_price(tmp_path):
    prices = [scenario("A"), scenario("B", favorable=16, stress=8)]
    first = step(tmp_path, case(1, *prices), answer())
    assert first["packet"]["valuation"]["status"] == "unavailable"
    assert "unread" not in str(first) and "vB" not in str(first)
    assert step(tmp_path, case(2, row("q", "Z", day=2)))["status"] == "unchanged"
    second = step(tmp_path, case(2, *prices), answer(evidence=["vA", "vB"]))
    assert second["packet"]["prior"] == first["assessment"]
    assert second["packet"]["valuation"]["peer_minus_holding"] == {
        "favorable_pp": "40.0000", "stress_pp": "-10.0000", "weighted_pp": "15.0000"}
    new = [scenario("A"), scenario("B", favorable=16, stress=8, spot=15)]
    for r in new:
        r.update(id="new" + r["id"], supersedes=r["id"], observed_at=timestamp(3), available_at=timestamp(3))
    changed = case(3, *prices, *new)
    third = step(tmp_path, changed, answer("close", ["newvA", "newvB"]))
    assert third["packet"]["valuation"]["peer_minus_holding"]["weighted_pp"] == "-25.0000"
    assert step(tmp_path, changed)["last"] == "close"
    assert len(list((tmp_path / "journal").glob("*/*.json"))) == 3


@pytest.mark.parametrize("fields,status", [
    ({"currency": "USD"}, "incompatible"), ({"horizon": timestamp(12)}, "incompatible"),
    ({"driver": "other"}, "incompatible"), ({"probability": None}, "probability_gap"),
    ({"probability": 0.6}, "probability_gap"), ({"horizon": timestamp(2)}, "unavailable"),
])
def test_noncomparable_cannot_be_promoted(tmp_path, fields, status):
    source = case(2, scenario("A"), scenario("B", **fields))
    result = step(tmp_path, source, answer("review", ["vA", "vB"]))
    assert result["packet"]["valuation"]["status"] == status
    assert "weighted_pct" not in str(result["packet"]["valuation"])
    assert result["status"] == "unsupported" and "assessment" not in result


def test_review_needs_both_current_legs_and_positive_difference(tmp_path):
    source = case(2, scenario("A"), scenario("B", favorable=15))
    assert step(tmp_path / "x", source, answer("review", ["vA", "b"]))["status"] == "unsupported"
    assert step(tmp_path / "y", source, answer("review", ["vA", "vB"]))["status"] == "review"
    equal = case(2, scenario("A"), scenario("B"))
    assert step(tmp_path / "z", equal, answer("review", ["vA", "vB"]))["status"] == "unsupported"


def test_expiry_without_receipt_change_and_reselection(tmp_path):
    prices = [scenario("A"), scenario("B")]
    step(tmp_path, case(2, *prices), answer(evidence=["vA", "vB"]))
    expired = step(tmp_path, case(20, *prices), answer())
    assert expired["packet"]["valuation"]["gaps"][0]["reason"] == "expired"
    changed = row("new", "A", "portfolio", day=21, supersedes="position")
    assert step(tmp_path, case(21, *prices, changed))["status"] == "reselect"


@pytest.mark.parametrize("response,status", [
    ({}, "incomplete"), (RuntimeError("secret"), "execution_failed"),
    (ChatCompletion(content="{}", provider="other"), "execution_failed"),
    (answer(evidence=["a", "unread"]), "unsupported"), (answer(evidence=["a", "position"]), "unsupported"),
])
def test_failed_attempt_does_not_repeat(tmp_path, response, status):
    result = step(tmp_path, case(), response)
    assert result["status"] == status and "secret" not in str(result)
    assert step(tmp_path, case())["last"] == status


def test_pending_is_not_replayed(tmp_path):
    with pytest.raises(KeyboardInterrupt):
        step(tmp_path, case(), KeyboardInterrupt())
    assert step(tmp_path, case())["last"] == "pending"


def test_history_and_seed_mismatch(tmp_path):
    step(tmp_path, case(2, row("extra", "A", day=2)), answer())
    with pytest.raises(ValueError, match="prior evidence"):
        step(tmp_path, case(3))
    with pytest.raises(ValueError, match="backwards"):
        step(tmp_path, case())
    bad = seed()
    bad["reads"][0]["payload"] = {"forged": True}
    with pytest.raises(ValueError, match="lineage"):
        step(tmp_path, case(), prior=bad)


def test_budget_and_preview(tmp_path):
    assert advance(case(), seed(), tmp_path / "journal")[0]["status"] == "preview"
    assert not (tmp_path / "journal").exists()
    for day in range(1, 5):
        source = case(day, *(row(str(d), "A", day=d) for d in range(2, day + 1)))
        if day <= 3:
            assert step(tmp_path, source, answer())["status"] == "wait"
        else:
            assert step(tmp_path, source)["status"] == "budget_exhausted"


def test_twenty_cutoffs_keep_sibling_questions_independent(tmp_path):
    history = [row("mC", "C", "market"), row("c", "C")]
    original = case(1, *history)
    prior = seed()
    prior.update({k: replay(original)[k] for k in ("view", "snapshot_hash")})
    prior["follow_up"]["candidates"].append("C")
    prior["follow_up"]["request"].append("c")
    prior["additional_reads"].append(next(r.model_dump(mode="json") for r in original.receipts if r.id == "c"))
    prior["comparison"]["peers"].append(
        dict(subject="C", direction="aligned", mechanism="m", risk="r", evidence=["c"]))
    calls = []

    def complete(messages, *, tools):
        packet = json.loads(messages[-1].content)
        peer = packet["subjects"][1]
        calls.append((packet["as_of"], peer))
        response = answer("close" if peer == "B" else "wait", ["a", peer.lower()])
        return ChatCompletion(content=json.dumps(response), provider="codex", model="mock")

    config = AppConfig(llm=LLMConfig(provider="codex", model="mock"),
                       data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    for day in range(1, 21):
        if day in (2, 8, 17):
            history.append(row(f"news-{day}", {2: "B", 8: "Z", 17: "C"}[day], day=day))
        results = advance(case(day, *history), prior, tmp_path / "journal", config,
                          factory=lambda _: SimpleNamespace(complete=complete))
        if day > 1:
            assert results[0]["last"] == "close"
            assert results[1]["status"] == ("wait" if day == 17 else "unchanged")
    assert calls == [(timestamp(1), "B"), (timestamp(1), "C"), (timestamp(17), "C")]


def test_unmatched_date_and_ambiguous_assumptions(tmp_path):
    earlier = scenario("A")
    earlier["observed_at"] = timestamp(1)
    d = advance(case(2, earlier, scenario("B")), seed(), tmp_path)
    assert d[0]["packet"]["valuation"]["status"] == "incompatible"
    d = advance(case(2, scenario("A"), scenario("B"), scenario("B") | {"id": "conflict"}), seed(), tmp_path)
    assert d[0]["packet"]["valuation"]["gaps"] == [{"subject": "B", "reason": "ambiguous"}]


@pytest.mark.parametrize("values", [{"spot": 0}, {"probability": 1.1}, {"stress": 15}])
def test_bad_scenario_stops_before_reservation(tmp_path, values):
    with pytest.raises(ValueError):
        step(tmp_path, case(2, scenario("A", **values), scenario("B")))
    assert not (tmp_path / "journal").exists()
