from datetime import date, datetime, timedelta
import json
from types import SimpleNamespace

import pytest

from trade_compass_agent.config import AppConfig, LLMConfig
from trade_compass_agent.evaluation.discovery_inquiry import Market, Revision, investigate, stress
from trade_compass_agent.evaluation.discovery_replay import ReplayCase
from trade_compass_agent.evaluation.discovery_valuation import Proposal, calculate, evaluate
from trade_compass_agent.llm.providers import ChatCompletion

T = "2025-05-30T15:00:00+08:00"
LATE = "2025-05-31T15:00:00+08:00"


def row(key, tool, payload, when=T, subject="A", **overrides):
    return dict(id=key, kind="market" if tool in ("mark", "quote") else "document",
                subject=subject, observed_at=when, available_at=when, source="fixture",
                tool=tool, payload=payload) | overrides


def market(**overrides):
    return dict(spot=10, pe=10, ps=1, shares=100, scope="same", history={}) | overrides


def origin():
    rows = []
    for key in "AB":
        rows.extend([
            row("q"+key, "quote", dict(close=10, pe=10, ps=1, industry="sample",
                                      peer="B" if key == "A" else "A",
                                      history={f"2025-04-{day:02}": day for day in range(1, 21)}), subject=key),
            row("s"+key, "scope_check", dict(window_start="2025-01-01", through="2025-05-29",
                                            unresolved_events=[]), subject=key),
            row("f"+key, "filing", dict(period="2025-03-31", revenue_yoy_pct=2, profit_yoy_pct=5,
                                       core_yoy_pct=1, ytd_core_yoy_pct=1, net_margin_pct=9), subject=key),
        ])
    panel = ReplayCase(as_of=T, receipts=rows)
    leg = dict(sales_growth_pct=0, margin_pct=10, basis="test")
    thesis = dict(subject="A", driver="volume", stress=dict(leg, multiple="low"),
                  base=dict(leg, multiple="median"), favorable=dict(leg, multiple="high"))
    proposal = Proposal(reason="test", thesis=thesis)
    seed = evaluate(panel)
    seed.update(status="evaluated", proposal=proposal.model_dump(mode="json"),
                challenge=dict(verdict="wait", weakest_assumption="volume", counterevidence="costs",
                               next_check="cash", pricing="test", evidence=["qA", "fA", "qB", "fB"]),
                table=calculate(seed["view"]["facts"]["A"], proposal.thesis))
    return panel, seed


def case(later=False):
    return ReplayCase(as_of=LATE if later else T, receipts=[
        row("m", "mark", market()), row("next", "mark", market(spot=11), LATE, supersedes="m"),
        row("a", "excerpt", {"note": "visible-one"}), row("b", "excerpt", {"note": "visible-two"}),
        row("x", "excerpt", {"note": "another-subject"}, subject="B"),
        row("c", "excerpt", {"note": "future-note"}, LATE, supersedes="a")])


def read(*ids):
    return dict(question="which item?", read=list(ids))


def revise(*ids, growth=10):
    return dict(change="higher", sales_growth_pct=growth, margin_pct=10, basis="hypothesis", evidence=list(ids))


def decide(*ids, action="wait"):
    return dict(action=action, reason="test", counterevidence="risk", next_check="next", evidence=list(ids))


def run(tmp_path, source, *answers, audit=False, fulltext=False, track_until=None):
    config = AppConfig(llm=LLMConfig(provider="codex", model="test"),
                       data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    packets = []

    def complete(messages, *, tools):
        assert tools == []
        packets.append(json.loads(messages[1].content))
        answer = answers[len(packets) - 1]
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, ChatCompletion):
            return answer
        return ChatCompletion(content=json.dumps(answer), provider="codex", model="test")

    result = investigate(*origin(), source, tmp_path, config, factory=lambda _: SimpleNamespace(complete=complete),
                         audit=audit, fulltext=fulltext, track_until=track_until)
    assert len(packets) == len(answers)
    return result, packets


def test_inquiry_reads_on_demand_and_resumes_on_corrected_disclosure(tmp_path):
    early, packets = run(tmp_path, case(), read("a"), read("b"), revise("a", "b"), decide("b"))
    assert "future-note" not in str(packets) and "another-subject" not in str(packets)
    assert "visible-one" not in str(packets[0]) and "visible-one" in str(packets[1])
    assert "visible-two" not in str(packets[1]) and "visible-two" in str(packets[2])
    assert early["stress"]["return_pct"] == {"flat": "10.0000", "minus20": "-12.0000", "minus40": "-34.0000"}
    assert early["stress"]["historical_status"] == "insufficient_history"
    assert run(tmp_path, case())[0]["status"] == "unchanged"
    late, packets = run(tmp_path, case(True), read("c"), revise("c"), decide("c", action="review"))
    assert "visible-one" not in str(packets) and "future-note" in str(packets[1])
    assert packets[0]["previous"]["decision"] == early["decision"]
    assert packets[0]["mark"]["spot"] == "11" and late["status"] == "review"
    assert run(tmp_path, case(True))[0]["last"] == "review"


@pytest.mark.parametrize("answers,expected", [
    ([read("a", "b"), revise("a"), decide("b", action="reject")], "reject"),
    ([read("a"), revise("a", growth=-10), decide("a", action="review")], "unsupported"),
    ([read("c")], "invalid_reference"), ([read("x")], "invalid_reference"),
    ([read("a", "a")], "invalid_reference"), ([read("a"), read("a")], "invalid_reference"),
    ([read("a"), revise("b")], "invalid_reference"),
    ([read("a"), revise("a"), decide("b")], "invalid_reference"),
    ([read("a"), {}], "incomplete"), ([read("a"), RuntimeError("private")], "execution_failed"),
    ([ChatCompletion(content="{}", provider="other", model="test")], "execution_failed"),
])
def test_rejection_and_stops(tmp_path, answers, expected):
    result, _ = run(tmp_path, case(), *answers)
    assert result["status"] == expected and "private" not in str(result)
    assert run(tmp_path, case())[0]["last"] == expected


def test_changed_history_wrong_identity_and_interruption(tmp_path):
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, case(), KeyboardInterrupt())
    assert run(tmp_path, case())[0]["last"] == "pending"
    other = tmp_path / "other"
    run(other, case(), read("a"), revise("a"), decide("a"))
    changed = case(True)
    changed.receipts[2].payload["note"] = "rewritten"
    with pytest.raises(ValueError, match="history"):
        run(other, changed)
    local = AppConfig(llm=LLMConfig(provider="lmstudio"))
    with pytest.raises(ValueError, match="Codex"):
        investigate(*origin(), case(), tmp_path, local, factory=lambda _: pytest.fail("wrong adapter"))
    panel, seed = origin()
    seed["table"]["base"]["eps"] = "forged"
    with pytest.raises(ValueError, match="thesis"):
        investigate(panel, seed, case(), tmp_path)


def test_stress_horizon_and_future_guard():
    day = date(2025, 1, 1)
    dates = [day - timedelta(days=i) for i in range(720, 0, -1) if (day - timedelta(days=i)).weekday() < 5]
    series = {d: 20 if i < 252 else 10 for i, d in enumerate(dates)}
    revision = Revision(**revise("a"))
    result = stress(Market(**market(history=series)), day, revision)
    assert result["windows"] == len(dates) - 252
    assert result["return_pct"]["historical_p10"] == "-45.0000"
    with pytest.raises(ValueError, match="historical"):
        stress(Market(**market(history=series | {day: 1})), day, revision)


@pytest.mark.parametrize("ids,expected", [
    (["a", "qA", "fA", "m"], "wait"),
    (["qA", "m"], "invalid_reference"),
    (["a", "qB"], "invalid_reference"),
    (["a", "fB"], "invalid_reference"),
    (["a", "next"], "invalid_reference"),
])
def test_mixed_citations_still_require_new_subject_document(tmp_path, ids, expected):
    answers = [read("a"), revise(*ids)]
    if expected == "wait":
        answers.append(decide(*ids))
    result, _ = run(tmp_path, case(), *answers)
    assert result["status"] == expected


def test_stale_citation_collision_and_share_change(tmp_path):
    run(tmp_path, case(), read("b"), revise("b"), decide("b"))
    assert run(tmp_path, case(True), read("c"), revise("b", "qA"))[0]["status"] == "invalid_reference"
    source = case()
    source.receipts[2].id = "qA"
    with pytest.raises(ValueError, match="ambiguous"):
        investigate(*origin(), source, tmp_path)
    other = tmp_path / "shares"
    run(other, case(), read("b"), revise("b"), decide("b"))
    changed = case(True)
    changed.receipts[1].payload["shares"] = 200
    assert run(other, changed)[0]["status"] == "reselect"


def test_audit_only_reopens_in_isolated_shadow(tmp_path):
    steps = (read("a", "b"), revise("b"), decide("b", action="reject"))
    original, _ = run(tmp_path, case(), *steps)
    trial, packets = run(tmp_path, case(), read("a"), read("b"), *steps[1:], audit=True)
    assert trial["status"] == original["status"] == "reject"
    assert trial["audit"] and not trial["shadow"] and len(packets) == 4
    assert run(tmp_path, case(True))[0]["last"] == "reject"
    shadow, packets = run(tmp_path, case(True), read("c"), revise("c"), decide("c", action="review"), audit=True)
    assert shadow["shadow"] and shadow["status"] == "review"
    assert packets[0]["previous"]["decision"] == original["decision"]
    assert run(tmp_path, case(True))[0]["last"] == "reject"


def test_audit_cannot_silently_drop_required_material(tmp_path):
    source = case()
    extra = [row(k, "excerpt", {"note": k}) for k in ("d", "e", "f")]
    source = ReplayCase(as_of=T, receipts=[*source.receipts, *extra])
    assert run(tmp_path, source, audit=True)[0]["status"] == "coverage_gap"
    source.receipts.pop()
    result, _ = run(tmp_path, source, read("a"), read("b"), audit=True)
    assert result["status"] == "coverage_gap"


def filings(later=False):
    return ReplayCase(as_of=LATE if later else T, receipts=[
        row("m", "mark", market()), row("next", "mark", market(spot=11), LATE, supersedes="m"),
        row("d", "fulltext", {"pages": ["销 售\n成本上升", "未读页", " "]}),
        row("other", "fulltext", {"pages": ["别家成本"]}, subject="B"),
        row("later", "fulltext", {"pages": ["未来成本"]}, LATE, supersedes="d")])


def test_search_then_open_and_resume(tmp_path):
    search = dict(question="查变化", terms=["成本"])
    result, inputs = run(tmp_path, filings(), search, read("d#1"), dict(stop="enough", reason="已找到"),
                         revise("d#1"), decide("d#1"), fulltext=True)
    assert result["status"] == "wait"
    assert "销售" not in str(inputs[0]) and inputs[0]["documents"] == []
    assert "unread" not in inputs[0] and inputs[0]["coverage"]["d"]["unread_pages"] == 3
    assert result["packet"]["coverage"] == inputs[-1]["coverage"] == {"d": {"opened": [1], "unread_pages": 2}}
    assert inputs[1]["exploration"][0]["hits"][0]["page"] == "d#1"
    assert inputs[1]["documents"] == [] and inputs[2]["documents"][0]["id"] == "d#1"
    assert all(text not in str(inputs) for text in ("未来成本", "别家成本", "未读页"))
    assert run(tmp_path, filings(), fulltext=True)[0]["status"] == "unchanged"
    late, inputs = run(tmp_path, filings(True), read("later#1"), dict(stop="enough", reason="更正"),
                       revise("later#1"), decide("later#1"), fulltext=True)
    assert late["status"] == "wait" and "成本上升" not in str(inputs)


@pytest.mark.parametrize("actions,expected", [
    ([read("other#1")], "invalid_reference"),
    ([read("later#1")], "invalid_reference"),
    ([dict(question="查", terms=["未知"])] * 4, "evidence_gap"),
    ([read("d#3"), dict(stop="missing", reason="空白")], "evidence_gap"),
    ([read("d#1"), dict(stop="missing", reason="缺关键材料")], "evidence_gap"),
    ([dict(question="查", terms=["未读"]), read("d#1"), dict(stop="enough", reason="ok"),
      revise("d#2")], "invalid_reference"),
    ([TimeoutError()], "execution_failed"),
])
def test_search_gaps_do_not_authorize_review_or_repeat(tmp_path, actions, expected):
    result, _ = run(tmp_path, filings(), *actions, fulltext=True)
    assert result["status"] == expected and "decision" not in result
    assert run(tmp_path, filings(), fulltext=True)[0]["last"] == expected


END = datetime.fromisoformat("2025-06-03T15:00:00+08:00")


def assess(key, finding="unresolved", attention="silent", follow_up="next_period", growth=10):
    return [read(key), dict(stop="enough", reason="checked"), revise(key, growth=growth),
            dict(finding=finding, attention=attention, follow_up=follow_up, reason="test",
                 counterevidence="risk", next_check="volume", evidence=[key])]


def test_silent_then_review_then_closed(tmp_path):
    early, _ = run(tmp_path, filings(), *assess("d#1"), track_until=END)
    assert early["lifecycle"] == dict(finding="unresolved", attention="silent",
                                      follow_up="next_period", state="waiting")
    assert run(tmp_path, filings(), track_until=END)[0]["status"] == "unchanged"
    with pytest.raises(ValueError, match="deadline"):
        run(tmp_path, filings(True), track_until=END+timedelta(days=1))
    late, inputs = run(tmp_path, filings(True), *assess("later#1", "supported", "review", "close"),
                       track_until=END)
    assert late["lifecycle"]["attention"] == "review" and late["lifecycle"]["state"] == "closed"
    assert inputs[0]["previous"]["lifecycle"] == early["lifecycle"]
    assert inputs[0]["trigger"] == ["later"] and "成本上升" not in str(inputs)
    assert run(tmp_path, filings(True), track_until=END)[0]["status"] == "stopped"


def test_missing_filing_then_recovery(tmp_path):
    source = filings()
    first = ReplayCase(as_of=T, receipts=source.receipts[:2])
    gap, _ = run(tmp_path, first, track_until=END)
    assert gap["status"] == "evidence_gap" and gap["calls"] == [] and gap["lifecycle"]["state"] == "waiting"
    second = ReplayCase(as_of=LATE, receipts=first.receipts + [
        row("new", "fulltext", {"pages": ["delayed"]}, T, available_at=LATE)])
    result, inputs = run(tmp_path, second, *assess("new#1", "refuted", "silent", "close"), track_until=END)
    assert inputs[0]["previous"]["gap"] == "no_visible_filing"
    assert result["lifecycle"]["state"] == "closed"
    assert run(tmp_path, second, track_until=END)[0]["status"] == "stopped"


@pytest.mark.parametrize("finding,attention,follow,growth", [
    ("unresolved", "review", "close", 10), ("refuted", "silent", "new_filing", 10),
    ("supported", "review", "next_period", -10)])
def test_inconsistent_assessment_never_commits(tmp_path, finding, attention, follow, growth):
    result, _ = run(tmp_path, filings(), *assess("d#1", finding, attention, follow, growth), track_until=END)
    assert result["status"] == "unsupported" and "lifecycle" not in result
    assert run(tmp_path, filings(True), track_until=END)[0]["last"] == "unsupported"


def test_only_material_trigger_wakes_and_must_be_cited(tmp_path):
    first = filings()
    run(tmp_path, first, *assess("d#1", "supported", "review"), track_until=END)
    rows = first.receipts[:-1] + [
        row("copy", "fulltext", {"pages": ["销售成本上升未读页"]}, T, available_at=LATE),
        row("peer", "fulltext", {"pages": ["peer"]}, LATE, subject="B"),
        row("same", "fulltext", {"pages": ["same period"]}, T, available_at=LATE)]
    assert run(tmp_path, ReplayCase(as_of=LATE, receipts=rows), track_until=END)[0]["status"] == "not_due"
    rows.append(row("fix", "fulltext", {"pages": ["revised"]}, T, available_at=LATE, supersedes="d"))
    # A correction to the previous report can wake the topic even with unchanged period.
    updated = ReplayCase(as_of=LATE, receipts=rows)
    gap, inputs = run(tmp_path, updated, read("same#1"), dict(stop="enough", reason="ok"), track_until=END)
    assert inputs[0]["trigger"] == ["fix"] and gap["cause"] == "trigger_unread"
    assert gap["lifecycle"]["attention"] == "silent"


def test_tracking_budget_and_expiry(tmp_path):
    assert run(tmp_path, filings(), track_until=datetime.fromisoformat(T))[0]["status"] == "expired"
    run(tmp_path, filings(), dict(stop="missing", reason="gap"), track_until=END)
    second = filings(True)
    run(tmp_path, second, *assess("later#1"), track_until=END)
    day = "2025-06-01T15:00:00+08:00"
    third = ReplayCase(as_of=day, receipts=second.receipts + [
        row("m3", "mark", market(), day, supersedes="next"), row("d3", "fulltext", {"pages": ["new"]}, day)])
    result, _ = run(tmp_path, third, *assess("d3#1"), track_until=END)
    assert result["lifecycle"]["state"] == "budget_exhausted"
    assert run(tmp_path, third, track_until=END)[0]["status"] == "stopped"


def test_tracking_peer_context_is_not_evidence(tmp_path):
    answers = assess("d#1")
    answers[-1]["evidence"].append("fB")
    result, packets = run(tmp_path, filings(), *answers, track_until=END)
    assert "evidence" not in packets[0]["challenge"]
    assert packets[0]["citations"]["require_one_of"] == []
    assert packets[-1]["citations"] == {"allowed": ["d#1", "fA", "m", "qA"], "require_one_of": ["d#1"]}
    assert result["status"] == "invalid_reference" and "lifecycle" not in result
