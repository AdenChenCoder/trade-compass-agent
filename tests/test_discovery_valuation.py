import json
import sys
from types import SimpleNamespace

import pytest

from trade_compass_agent.config import AppConfig, LLMConfig
from trade_compass_agent.evaluation.discovery_replay import ReplayCase
from trade_compass_agent.evaluation.discovery_valuation import evaluate, main
from trade_compass_agent.llm.providers import ChatCompletion, llm_request_deadline

NOW = "2025-04-30T15:00:00+08:00"
LATER = "2025-04-30T19:00:00+08:00"


def case():
    rows = []
    for key, peer in [("A", "B"), ("B", "A")]:
        common = dict(subject=key, observed_at=NOW, available_at=NOW, source="sample")
        rows.append(dict(common, kind="market", id="q" + key, tool="quote",
                         payload=dict(industry="test", peer=peer, close=10, pe=10 if key == "A" else 15,
                                      ps=1, history={f"2025-04-{i:02}": i for i in range(1, 21)})))
        rows.append(dict(common, kind="document", id="f" + key, tool="filing",
                         payload=dict(period="2025-03-31", revenue_yoy_pct=5, profit_yoy_pct=6,
                                      core_yoy_pct=-37, ytd_core_yoy_pct=-37, net_margin_pct=9)))
        rows.append(dict(common, kind="document", id="s" + key, tool="scope_check",
                         payload=dict(window_start="2025-04-01", through="2025-04-29", unresolved_events=[])))
    return ReplayCase(as_of=NOW, receipts=rows)


def proposal():
    def leg(anchor, growth, margin):
        return dict(multiple=anchor, sales_growth_pct=growth, margin_pct=margin, basis="hypothesis")
    return dict(reason="divergence", thesis=dict(subject="A", driver="test", stress=leg("low", -10, 8),
                base=leg("peer", 10, 10), favorable=leg("high", 20, 12)))


def critique():
    return dict(verdict="wait", weakest_assumption="growth", counterevidence="lower core earnings",
                pricing="depends on multiple", next_check="next filing", evidence=["qA", "fB", "fA", "qB"])


def run(tmp_path, source, *answers):
    packets = []

    def complete(messages, *, tools):
        assert not tools
        packets.append(json.loads(messages[-1].content))
        item = answers[len(packets) - 1]
        if isinstance(item, Exception):
            raise item
        if isinstance(item, ChatCompletion):
            return item
        return ChatCompletion(content=json.dumps(item), provider="codex", model="test")

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory",
                       llm=LLMConfig(provider="codex", model="test"))
    result = evaluate(source, config, factory=lambda _: SimpleNamespace(complete=complete))
    assert len(packets) == len(answers)
    return result, packets


def test_realized_multiple_is_separate_from_earnings_and_challenge(tmp_path):
    result, packets = run(tmp_path, case(), proposal(), critique())
    assert result["status"] == "evaluated" and result["review_status"] == "not_reviewed"
    assert "-37" not in str(packets[0]) and packets[1]["checks"]["B"]["quarter_core_yoy_pct"] == "-37"
    assert packets[0]["facts"]["A"]["anchors"] == {"low": "2", "median": "10", "high": "18", "peer": "15"}
    assert result["table"]["base"] == dict(multiple="15", sales_per_share="11.000000", eps="1.100000",
                                            price="16.500000", return_pct="65.000000",
                                            flat_pe_pct="10.000000", required_margin_pct="6.060606")
    assert result["table"] == packets[1]["table"]


def test_late_correction_cannot_leak_and_is_revealed_only_in_challenge(tmp_path):
    source = case()
    old = source.receipts[1]
    source.receipts.append(old.model_copy(update={"id": "revision", "supersedes": old.id,
                                                  "available_at": source.as_of.replace(hour=19),
                                                  "payload": old.payload | {"core_yoy_pct": 111}}))
    source.receipts.reverse()
    assert run(tmp_path, source, proposal(), critique()) == run(tmp_path, case(), proposal(), critique())
    late = ReplayCase(as_of=LATER, receipts=source.receipts)
    result, packets = run(tmp_path, late, proposal(), critique())
    assert result["status"] == "invalid_reference"
    assert "111" not in str(packets[0]) and packets[1]["checks"]["A"]["quarter_core_yoy_pct"] == "111"


@pytest.mark.parametrize("change", [{"peer": "A"}, {"peer": "C"}, {"history": {}}])
def test_unmatched_or_short_history_skips_model(tmp_path, change):
    source = case()
    source.receipts[0].payload.update(change)
    result, _ = run(tmp_path, source)
    assert result["status"] == "insufficient_data" and set(result["gaps"]) == {"A", "B"}


@pytest.mark.parametrize("target,change", [(0, {"history": {"2025-04-30": 2}}),
                                           (1, {"period": "2025-05-01"}), (0, {"ps": 0}), (0, {"pe": -1})])
def test_invalid_observation_fails_closed(target, change):
    source = case()
    source.receipts[target].payload.update(change)
    with pytest.raises(ValueError):
        evaluate(source)


def test_bad_proposals_abstention_and_interruptions(tmp_path):
    reversed_case = proposal()
    reversed_case["thesis"]["stress"]["margin_pct"] = 100
    assert run(tmp_path, case(), reversed_case)[0]["status"] == "invalid_scenarios"
    assert run(tmp_path, case(), dict(reason="none", thesis=None))[0]["status"] == "abstained"
    with llm_request_deadline(0.01):
        assert run(tmp_path, case())[0]["status"] == "execution_failed"
    with pytest.raises(ValueError, match="Codex"):
        evaluate(case(), AppConfig(llm=LLMConfig(provider="lmstudio")), factory=lambda _: pytest.fail("local call"))


@pytest.mark.parametrize("answer,status", [
    (critique() | {"evidence": ["qA", "qA", "fA", "qB"]}, "invalid_reference"),
    (critique() | {"evidence": ["qA", "qB", "fA", "ghost"]}, "invalid_reference"),
    (RuntimeError("secret"), "execution_failed"), ({}, "incomplete"),
    (ChatCompletion(content="{}", model="other", provider="codex"), "execution_failed"),
])
def test_challenge_failure_preserves_calculation(tmp_path, answer, status):
    result, _ = run(tmp_path, case(), proposal(), answer)
    assert result["status"] == status and result["stage"] == "challenge" and result["table"]
    assert "challenge" not in result and "secret" not in str(result)


def test_preview_and_no_overwrite(tmp_path, monkeypatch):
    src, dst = tmp_path / "case", tmp_path / "result"
    src.write_text(case().model_dump_json())
    monkeypatch.setattr(sys, "argv", ["valuation", str(src), "--output", str(dst)])
    main()
    saved = dst.read_bytes()
    assert json.loads(saved)["status"] == "preview"
    with pytest.raises(SystemExit):
        main()
    assert dst.read_bytes() == saved


@pytest.mark.parametrize("mode,reason", [
    ("missing", "missing_scope_check"), ("stale", "stale_scope_check"),
    ("change", "unresolved_capital_or_reporting_change"),
])
def test_capital_scope_blocks_subject_and_dependent_peer(tmp_path, mode, reason):
    source = case()
    if mode == "missing":
        source.receipts.pop(2)
    elif mode == "stale":
        source.receipts[2].payload["through"] = "2025-04-28"
    else:
        source.receipts[2].payload["unresolved_events"] = ["new issue"]
    result, _ = run(tmp_path, source)
    assert result["gaps"] == {"A": reason, "B": "unmatched_peer"}
    assert result["status"] == "insufficient_data"
