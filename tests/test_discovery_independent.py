"""Additional Codex views have their own evidence and cannot mutate primary decisions."""
import json
from types import SimpleNamespace

import pytest

from test_discovery_worker import public_feed, setup
from trade_compass_agent.bots import discovery as worker
from trade_compass_agent.evaluation import discovery_independent as review, discovery_sources as sources
from trade_compass_agent.llm.providers import ChatCompletion


def branch(monkeypatch, handler):
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    def fetch(key, data, day, records):
        result = {"value": 19}
        return dict(status="observed", subject=key.split("/")[0], as_of=day, tool="valuation",
                    result=result, digest=worker.shadow._hash(result))

    monkeypatch.setattr(sources, "fetch", fetch)
    calls = []

    def run(messages, *, tools, execute_tool, max_calls, timeout):
        assert max_calls is None and timeout is None
        names = {item["function"]["name"] for item in tools}
        calls.append((messages[0].content, names))

        def invoke(name, **params):
            return json.loads(execute_tool(SimpleNamespace(name=name, arguments=json.dumps(params))))

        body = handler(len(calls), messages[0].content, names, invoke)
        return ChatCompletion(provider="codex", model="test", content=body)

    class TestLane(worker.BotDiscovery):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs, factory=lambda _: SimpleNamespace(run_agent=run))
    monkeypatch.setattr(worker, "BotDiscovery", TestLane)
    return calls


def note(code, key, *, action="alert", finding="盈利质量有待复查"):
    return json.dumps(dict(subject=code, action=action, hypothesis="盈利质量", method="区分季度与累计",
                           finding=finding, source=key, invalidate="应收回收", revisit="2026-03-06"))


@pytest.mark.parametrize("mode", ["explore", "challenge"])
def test_branch_is_untrusted_separate_and_repeatable_without_duplicate_cost(tmp_path, monkeypatch, mode):
    svc, cfg, args = setup(tmp_path)
    args.native_research = args.independent_review = True
    code, key = "000002.SZ", "000002.SZ/valuation"
    query = dict(mode=mode, subjects=[] if mode == "explore" else [code], impact="只在本轮记录的用量判断")
    events = []

    def handle(n, prompt, tools, ask):
        if n == 2:
            assert review.TOOL not in tools
            assert query["impact"] not in prompt and "不交接的备注" not in prompt
            assert (code in prompt) == (mode == "challenge")
            assert "search_public_web" not in tools and "read_history" not in tools
            assert ask(review.TOOL, **query)["status"] == "invalid_request"
            assert ask("research_data", key=key)["status"] == "observed"
            assert ask("record_review", note=note(code, key))["status"] == "staged"
            events.append("branch")
            return "独立线索"
        assert n == 1 and review.TOOL in tools
        assert ask("record_test", plan="不交接的备注")["status"] == "recorded"
        if mode == "challenge":
            assert ask(review.TOOL, **query)["status"] == "invalid_request"
            assert ask("research_data", key=key)["status"] == "observed"
            assert ask("record_review", note=note(code, key))["status"] == "staged"
        result = ask(review.TOOL, **query)
        assert result["status"] == "opinion" and result["public_keys"] == [key]
        if mode == "challenge":
            revised = note(code, key, finding="同样资料，更改措辞")
            assert ask("record_review", note=revised)["status"] == "staged"
        assert ask(review.TOOL, **dict(query, impact="更换描述"))["status"] == "duplicate"
        assert ask("recall_action", index=str(result["index"])) == result
        if mode == "explore":
            assert ask("record_review", note=note(code, key))["status"] == "invalid"
            assert ask("research_data", key=key)["status"] == "observed"
        assert ask("record_review", note=note(code, key, action="watch", finding="仍待复查"))["status"] == "staged"
        events.append("parent")
        return "主研究独立核对，保留观察。"

    calls = branch(monkeypatch, handle)
    report = worker.run(svc, cfg, args)
    assert report["status"] == "stopped" and events == ["branch", "parent"]
    assert worker.run(svc, cfg, args) == report and len(calls) == 2
    parent, = report["native_reports"]
    assert [d["action"] for d in parent["decisions"]] == ["watch"]
    child, = [a for a in parent["actions"] if a["tool"] == review.TOOL]
    assert child["branch"]["decisions"][0]["action"] == "alert"
    assert not svc.snapshot(args.bot_id)["messages"]


@pytest.mark.parametrize("mode", ["off", "no_evidence", "failure", "skipped"])
def test_optional_or_failed_research_does_not_manufacture_a_result(tmp_path, monkeypatch, mode):
    svc, cfg, args = setup(tmp_path)
    args.native_research = True
    args.independent_review = mode != "off"

    def handle(n, prompt, tools, ask):
        if n == 2:
            if mode == "failure":
                raise RuntimeError("child error")
            ask("read_snapshot", key="*")
            return "独立结论"
        if mode == "off":
            assert review.TOOL not in tools
        elif mode != "skipped":
            res = ask(review.TOOL, mode="explore", subjects=[], impact="补盲")
            assert res["status"] == ("opinion" if mode == "no_evidence" else "execution_failed")
        if mode != "no_evidence":
            ask("read_snapshot", key="*")
        return "主结论"

    calls = branch(monkeypatch, handle)
    report = worker.run(svc, cfg, args)
    assert len(calls) == (1 if mode in ("off", "skipped") else 2)
    assert report["status"] == ("incomplete" if mode == "no_evidence" else "stopped")
    if mode == "no_evidence":
        assert report["native_reports"][0]["failure"] == "no_evidence"
        assert not report["native_reviews"]


def test_unconfirmed_request_retained_without_replay(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    args.native_research = args.independent_review = True
    results = []

    def handle(n, prompt, tools, ask):
        if n == 2:
            raise TimeoutError("uncertain child")
        r = ask(review.TOOL, mode="explore", subjects=[], impact="补盲")
        assert n == 3 and r["status"] == "duplicate"
        results.append(ask("recall_action", index=str(r["original"]))["status"])
        ask("read_snapshot", key="*")
        return "仅复核公开行情"

    calls = branch(monkeypatch, handle)
    assert worker.run(svc, cfg, args)["status"] == "incomplete"
    args.resume_native = True
    assert worker.run(svc, cfg, args)["status"] == "stopped"
    assert len(calls) == 3 and results == ["unconfirmed"]


@pytest.mark.parametrize("fault", ["origin", "duplicate", "other_subject", "future", "missing_status",
                                   "missing_key", "child", "different_tool", "content", "basis"])
def test_original_receipt_binds_staging_preview_and_delivery(fault):
    from trade_compass_agent.bots.discovery_delivery import _kind
    from trade_compass_agent.evaluation.discovery_followup import decide, evidence

    symbol, day = "000003.SZ", "2026-02-09"
    source = symbol + "/pdf/AN202602091234567890"
    data = {symbol: {"today": {"CLOSE_PRICE": 18}}}
    raw = json.dumps(dict(subject=symbol, finding="偿债条件发生变化", hypothesis="短债压力",
                          method="对照还款计划", invalidate="完成展期", action="alert",
                          revisit="2026-03-12", source=source))
    value = dict(page=1, through=2, excerpt="偿付期限提前")
    receipt = dict(tool=source.split("/", 1)[1], subject=symbol, as_of=day, status="observed",
                   result=value, digest=worker.shadow._hash(value))
    action = dict(tool="research_data", key=source, status="observed", receipt=receipt)
    report = dict(day=day, actions=[action])
    note = decide(raw, data, day, {}, report["actions"])["decision"]
    observed = evidence(note, report)
    assert observed["excerpt"] == value["excerpt"]
    assert _kind(dict(note, native=True, evidence=observed), None) == "update"
    if fault == "origin":
        receipt["origin"] = "prior"
    elif fault == "duplicate":
        receipt["same_version"] = True
    elif fault == "other_subject":
        receipt["subject"] = "000004.SZ"
    elif fault == "future":
        receipt["as_of"] = "2026-02-10"
    elif fault == "missing_status":
        del receipt["status"]
    elif fault == "missing_key":
        del action["key"]
    elif fault == "child":
        action.update(tool="request_independent_research")
    elif fault == "different_tool":
        receipt["tool"] = "valuation"
    elif fault == "content":
        value["excerpt"] = "已展期"
    else:
        note["basis"] = "unbound"
    if fault != "basis":
        assert decide(raw, data, day, {}, report["actions"])["status"] == "invalid"
    preview = evidence(note, report)
    assert preview == {"status": "unavailable"}
    assert _kind(dict(note, native=True, evidence=preview), None) is None
