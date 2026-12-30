from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from trade_compass_agent.config import AppConfig, LLMConfig
from trade_compass_agent.evaluation.discovery_replay import ReplayCase, main, replay
from trade_compass_agent.llm.providers import ChatCompletion, llm_request_deadline

T = "2025-04-09T15:00:00+08:00"
EARLY = "2025-04-08T12:00:00+08:00"
LATE = "2025-04-09T18:00:00+08:00"


def receipt(key, kind="document", when=EARLY, subject="group", **overrides):
    return dict(id=key, tool="packet", source="fixture", observed_at=EARLY, available_at=when,
                subject=subject, kind=kind, payload={"metric": key + "-value"}) | overrides


def case():
    return ReplayCase(as_of=T, receipts=[
        receipt("screen", "market"),
        receipt("old"),
        receipt("new", when=LATE, supersedes="old"),
        receipt("other", subject="peer"),
        receipt("account", "portfolio", when=LATE),
    ])


def decision(**changes):
    return {"rationale": "compare two explanations", "selection": dict(
        subject="group", reason="changed", alternative="sampling", question="broad?",
        evidence=["screen"], request=["old"]) | changes}


def finding(**changes):
    return dict(conclusion="not enough", counterevidence="one contributor",
                next_check="next observation", evidence=["old"], disposition="wait") | changes


def run(tmp_path, source, *answers, explore=False):
    packets = []
    roots = []

    def complete(messages, *, tools):
        assert tools == []
        packets.append(json.loads(messages[-1].content))
        answer = answers[len(packets) - 1]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, ChatCompletion):
            return answer
        return ChatCompletion(content=json.dumps(answer), provider="codex", model="mock")

    def factory(config):
        assert config.data_dir != tmp_path / "data"
        assert config.memory_dir != tmp_path / "memory"
        roots.append(config.data_dir.parent)
        return SimpleNamespace(complete=complete)

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory",
                       llm=LLMConfig(provider="codex", model="mock"))
    result = replay(source, config, client_factory=factory, explore=explore)
    assert not any(root.exists() for root in roots)
    return result, packets


def test_disclosure_and_correction_are_point_in_time():
    source = case()
    early = replay(source)
    assert early["calls"] == [] and early["status"] == "preview"
    assert "account" not in str(early) and "new" not in str(early)
    truncated = ReplayCase(as_of=T, receipts=[r for r in reversed(source.receipts) if r.available_at <= source.as_of])
    assert replay(truncated) == early
    late = replay(ReplayCase(as_of=LATE, receipts=source.receipts))
    assert [r["id"] for r in late["view"]["documents"]] == ["new", "other"]
    assert [r["id"] for r in late["view"]["overview"]] == ["account", "screen"]
    assert replay(source) == early


@pytest.mark.parametrize("change", [
    {"id": "old"}, {"observed_at": LATE}, {"supersedes": "missing"},
    {"supersedes": "old", "subject": "wrong"}, {"available_at": "2025-04-09T14:00:00"},
    {"supersedes": "old", "available_at": LATE},
])
def test_reject_ambiguous_history(change):
    with pytest.raises(ValueError):
        ReplayCase(as_of=T, receipts=[*case().receipts, receipt("additional") | change])


def test_nested_dates_and_after_hours_are_checked_before_model(tmp_path):
    source = case()
    source.receipts[1].payload["facts"] = [{"published_at": LATE}]
    with pytest.raises(ValueError, match="future"):
        run(tmp_path, source)
    assert replay(ReplayCase(as_of=T, receipts=[receipt("late", when=LATE)]))["status"] == "no_overview"


def test_request_reads_only_selected_material_and_keeps_prior_run(tmp_path):
    first, packets = run(tmp_path, case(), decision(), finding())
    assert first["status"] == "evaluated" and first["review_status"] == "not_reviewed"
    assert "old-value" not in str(packets[0])
    assert "old-value" in str(packets[1])
    assert "other-value" not in str(packets) and "new-value" not in str(packets)
    assert first["reads"] == packets[1]["documents"]
    later = ReplayCase(as_of=LATE, receipts=case().receipts)
    second, _ = run(tmp_path, later, decision(request=["new"]), finding(evidence=["new"]))
    assert second["status"] == "evaluated"
    assert first["snapshot_hash"] != second["snapshot_hash"]
    assert first["reads"][0]["id"] == "old"


@pytest.mark.parametrize("answers,expected", [
    ([{"selection": None, "rationale": "nothing changed"}], "no_topic"),
    ([decision(request=[])], "no_evidence_requested"),
    ([decision(request=["old", "old"])], "invalid_reference"),
    ([decision(subject="unknown")], "invalid_reference"),
    ([decision(request=["new"])], "invalid_reference"),
    ([decision(evidence=["other"])], "invalid_reference"),
    ([decision(), finding(evidence=["other"])], "invalid_reference"),
    ([decision(), finding(evidence=["screen"])], "invalid_reference"),
    ([decision(), ChatCompletion(content="{}", incomplete_reason="length")], "incomplete"),
    ([decision(), {"disposition": "wait"}], "incomplete"),
    ([decision(), RuntimeError("private detail")], "execution_failed"),
])
def test_non_success_is_not_a_finding(tmp_path, answers, expected):
    result, packets = run(tmp_path, case(), *answers)
    assert result["status"] == expected
    assert len(packets) == len(answers)
    assert "finding" not in result and "private detail" not in str(result)
    if len(answers) == 2:
        assert result["reads"][0]["id"] == "old"


def test_parent_deadline_prevents_execution(tmp_path):
    with llm_request_deadline(0.01):
        result, packets = run(tmp_path, case())
    assert not packets and result["status"] == "execution_failed"


def test_module_preview_never_overwrites_results(monkeypatch, tmp_path):
    source, output = tmp_path / "case.json", tmp_path / "output.json"
    source.write_text(case().model_dump_json())
    monkeypatch.setattr(sys, "argv", ["replay", str(source), "--output", str(output)])
    main()
    assert json.loads(output.read_text()) == replay(case())
    with pytest.raises(FileExistsError):
        main()
    assert json.loads(output.read_text()) == replay(case())


def test_portfolio_can_compare_peer_without_future_or_replaced_evidence(tmp_path):
    source = case()
    later = ReplayCase(as_of=LATE, receipts=source.receipts)
    answers = (decision(evidence=["account"], request=["other", "new"]),
               finding(evidence=["new", "account", "other"], disposition="review"))
    result, packets = run(tmp_path, later, *answers)
    assert result["status"] == "evaluated" and result["review_status"] == "not_reviewed"
    assert [r["id"] for r in result["reads"]] == ["other", "new"]
    assert "old-value" not in str(packets)
    assert "other-value" not in str(packets[0]) and "other-value" in str(packets[1])
    before, _ = run(tmp_path, source, *answers)
    assert before["status"] == "invalid_reference" and not before["reads"]
    truncated = ReplayCase(as_of=T, receipts=[r for r in reversed(source.receipts) if r.available_at <= source.as_of])
    assert run(tmp_path, source, decision(), finding()) == run(tmp_path, truncated, decision(), finding())


def test_invalid_payload_does_not_reserve_output(monkeypatch, tmp_path):
    source, output = tmp_path / "case.json", tmp_path / "output.json"
    invalid = case()
    invalid.receipts[0].payload["timestamp"] = LATE
    source.write_text(invalid.model_dump_json())
    monkeypatch.setattr(sys, "argv", ["replay", str(source), "--output", str(output), "--run-models"])
    with pytest.raises(SystemExit, match="2"):
        main()
    assert not output.exists()


def test_one_owned_continuation_keeps_private_context_out_of_results(tmp_path):
    from trade_compass_agent.llm.providers import _review_continuation
    from trade_compass_agent.runtime.exceptions import LLMIncompleteResponseError

    states = []
    selected = json.dumps(decision())

    def complete(messages, *, tools):
        state = _review_continuation.get()
        states.append(state)
        if len(states) == 1:
            state.owner_id = id(client)
            state.remaining_limit = 1024
            state.private_reasoning = "private-marker"
            state.partial_final = selected[:10]
            raise LLMIncompleteResponseError("cut")
        if len(states) == 2:
            assert state.finalizing and state is states[0]
            return ChatCompletion(content=selected[10:])
        return ChatCompletion(content=json.dumps(finding()))

    client = SimpleNamespace(complete=complete)
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    result = replay(case(), config, client_factory=lambda _: client)
    assert result["status"] == "evaluated" and len(states) == 3
    assert result["calls"][0]["continuation"] == {"reserved_tokens": 1024}
    assert "private-marker" not in str(result)
    assert not states[0].private_reasoning and not states[0].partial_final
    assert _review_continuation.get() is None


def test_empty_completion_without_owned_continuation_is_incomplete(tmp_path):
    from trade_compass_agent.runtime.exceptions import LLMIncompleteResponseError

    result, packets = run(tmp_path, case(), LLMIncompleteResponseError("empty"))
    assert result["status"] == "incomplete" and len(packets) == 1


def holding_case():
    return ReplayCase(as_of=T, receipts=[
        *case().receipts, receipt("position", "portfolio"), receipt("peer-info", "market", subject="peer"),
        receipt("inverse", "market", subject="buyer"), receipt("terms", subject="buyer"),
        receipt("later", subject="peer", when=LATE),
    ])


def branch(**overrides):
    question = dict(question="What if input costs fall?", candidates=["peer"], request=["other"])
    return finding(evidence=["position", "old"], follow_up=question | overrides, rationale="compare exposures")


def exposure(**overrides):
    return dict(subject="peer", direction="aligned", mechanism="lower cost", risk="hedged",
                evidence=["other"]) | overrides


def compare(*peers):
    return dict(peers=list(peers), next_check="contract expiry")


def test_explore_keeps_separate_questions_and_subject_evidence(tmp_path):
    result, packets = run(tmp_path, holding_case(), decision(),
                          branch(candidates=["buyer", "peer"], request=["terms", "other"]),
                          compare(exposure(), exposure(subject="buyer", evidence=["terms"], direction="opposed")),
                          explore=True)
    assert result["status"] == "evaluated" and result["review_status"] == "not_reviewed"
    assert result["finding"]["evidence"] == ["position", "old"]
    assert result["comparison"]["peers"][1]["direction"] == "opposed"
    assert [r["id"] for r in result["additional_reads"]] == ["terms", "other"]
    assert "other-value" not in str(packets[:2]) and "other-value" in str(packets[2])
    assert "later-value" not in str(packets) and "new-value" not in str(packets)
    assert "unread" not in packets[2] and "conclusion" not in packets[2]


@pytest.mark.parametrize("question", [
    branch(request=["old"]), branch(request=["later"]), branch(request=["terms"]),
    branch(candidates=["group"]), branch(candidates=["peer", "peer"]), branch(candidates=["ghost"]),
])
def test_bad_follow_up_never_reads_extra_body(tmp_path, question):
    result, packets = run(tmp_path, holding_case(), decision(), question, explore=True)
    assert len(packets) == 2 and result["status"] == "invalid_reference"
    assert result["finding"] and "additional_reads" not in result


@pytest.mark.parametrize("answer,status", [
    (compare(exposure(evidence=["old"])), "invalid_reference"),
    (compare(exposure(evidence=["peer-info"])), "invalid_reference"),
    (compare(exposure(evidence=["later"])), "invalid_reference"),
    (compare(exposure(), exposure()), "invalid_reference"),
    (compare(exposure(subject="buyer")), "invalid_reference"),
    (compare(exposure(direction="uncertain", evidence=["peer-info"])), "evaluated"),
    (RuntimeError("hidden"), "execution_failed"),
    (ChatCompletion(content="{}", provider="other", model="mock"), "execution_failed"),
    ({}, "incomplete"),
])
def test_missing_comparison_does_not_erase_holding(tmp_path, answer, status):
    result, packets = run(tmp_path, holding_case(), decision(), branch(request=[]), answer, explore=True)
    assert result["status"] == status and len(packets) == 3
    assert result["finding"]["disposition"] == "wait" and result["additional_reads"] == []
    assert ("comparison" in result) == (status == "evaluated")


def test_optional_question_and_reuse(tmp_path):
    result, packets = run(tmp_path, holding_case(), decision(), branch() | {"follow_up": None}, explore=True)
    assert result["status"] == "evaluated" and len(packets) == 2
    result, packets = run(tmp_path, holding_case(), decision(request=["other", "old"]),
                          branch(request=[]), compare(exposure()), explore=True)
    assert result["status"] == "evaluated" and not result["additional_reads"]
    assert packets[1]["documents"] == packets[2]["documents"]
    result, packets = run(tmp_path, case(), decision(), finding(), explore=True)
    assert result["status"] == "evaluated" and len(packets) == 2


def test_explore_rejects_other_provider_before_client_creation(tmp_path):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory",
                       llm=LLMConfig(provider="lmstudio"))
    with pytest.raises(ValueError, match="Codex"):
        replay(holding_case(), config, explore=True, client_factory=lambda _: pytest.fail("provider called"))
