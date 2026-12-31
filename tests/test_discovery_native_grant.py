import json
from types import SimpleNamespace

import pytest

from test_discovery_worker import setup, public_feed
from test_discovery_portfolio import write_ledger
from trade_compass_agent.bots import discovery as worker
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.llm.providers import ChatCompletion


@pytest.mark.parametrize("mode", ["before_save", "before_commit", "restore"])
def test_scope_recovery(tmp_path, monkeypatch, mode):
    svc, cfg, args = setup(tmp_path)
    args.native_research = args.share_position_symbols = True
    args.research_account = "scope1"
    write_ledger(cfg.data_dir, "000001")
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    monkeypatch.setattr("trade_compass_agent.evaluation.discovery_survey._rows", lambda *_: [])
    turns = []
    def run(messages, *, tools, execute_tool, **kw):
        turns.append(1)
        assert "000001.SZ" in messages[0].content
        if len(turns) == 1:
            execute_tool(SimpleNamespace(name="read_snapshot", arguments=json.dumps(dict(key="000001.SZ"))))
            if mode == "restore":
                raise RuntimeError("interrupted")
            write_ledger(cfg.data_dir, "000001", "000003")
            if mode == "before_save":
                execute_tool(SimpleNamespace(name="read_snapshot", arguments=json.dumps(dict(key="*"))))
        return ChatCompletion(provider="codex", model="test", content="报告")
    base = worker.BotDiscovery
    class Lane(base):
        def __init__(self, *a):
            super().__init__(*a, factory=lambda _: SimpleNamespace(run_agent=run))
    monkeypatch.setattr(worker, "BotDiscovery", Lane)
    r = worker.run(svc, cfg, args)
    assert not r["native_reports"] and r["native_progress"]["actions"] == 1
    restart = BotService(cfg.data_dir, cfg.memory_dir)
    args.resume_native = True
    if mode != "restore":
        with pytest.raises(ValueError, match="不能复用"):
            worker.run(restart, cfg, args)
    args.research_account, args.share_position_symbols = None, False
    with pytest.raises(ValueError, match="不能复用"):
        worker.run(restart, cfg, args)
    args.comparison_symbol = ["000001.SZ"]
    with pytest.raises(ValueError, match="不能复用"):
        worker.run(restart, cfg, args)
    assert turns == [1]
    if mode == "restore":
        args.research_account, args.share_position_symbols, args.comparison_symbol = "scope1", True, []
        assert worker.run(restart, cfg, args)["status"] == "stopped" and len(turns) == 2


def test_common_exit_cost_uses_initial_capital():
    from trade_compass_agent.bots.discovery_portfolio import benchmark_fingerprint, native_projection

    grant = ("test", (b"ledger",))
    a, b = "000001.SZ", "000002.SZ"
    note = dict(benchmark=a, candidate=b, mechanism="机制", judgment="判断", invalidate="失效",
                benchmark_eps_pct=None, candidate_eps_pct=None)
    report = dict(day="2026-01-06", failure=None, inputs=["first", "second"], comparisons=[note],
                  benchmark_scope=benchmark_fingerprint("bot", [], grant))
    state = dict(events=[dict(action="native_report", result=report)], receipts=report["inputs"])
    market = {a: dict(PE_TTM=10, BOARD_NAME="A"), b: dict(PE_TTM=8, BOARD_NAME="A")}
    position = dict(board="A", hurdles={b: dict(held=dict(pe=10), peer=dict(pe=8))})
    ctx = dict(day=report["day"], positions={a: position})
    universe = {"A": {a: [0, 0, 10], b: [0, 0, 8]}}

    def project():
        return native_projection(ctx, state, dict(market=market), "bot", grant, 20, None, universe)["native_comparisons"][0]

    pair = project()
    assert pair["equal_growth_common_exit_break_even_bps"] == pytest.approx(2000)
    assert pair["common_exit"]["scenarios"][0]["required_factor_ratio"] == pytest.approx(.8 / .998)
    assert pair["research_stress"]["status"] == "missing_assumption"
    market[b]["BOARD_NAME"] = "B"
    universe["B"] = {b: universe["A"].pop(b)}
    cross = project()
    assert "common_exit" not in cross and "equal_growth_common_exit_break_even_bps" not in cross
    assert cross["independent"]["status"] == "conditional"
    # A current candidate may not have a comparable prior closing quote.
    universe.pop("B")
    position["hurdles"].clear()
    for board in ("A", "B"):
        market[b]["BOARD_NAME"] = board
        unmatched = project()
        assert unmatched["independent"]["status"] == "unavailable"
        assert "common_exit" not in unmatched


@pytest.mark.parametrize("archived", [False, True])
def test_comparison_excerpts_require_matching_issuer_version_and_words(archived):
    from trade_compass_agent.evaluation.discovery_native_comparison import stage, review_pairs
    from trade_compass_agent.evaluation.agent_research import _hash

    day, prior = "2026-01-07", "2026-01-06"
    a, b = "000001.SZ", "000002.SZ"
    codes = {a, b}
    actions = []

    def add(code, tool, value, historical=False):
        status = "historical" if historical else "observed"
        key = code + "/" + tool
        receipt = dict(subject=code, as_of=prior if historical else day, tool=tool,
                       status=status, digest=_hash(value), result=value)
        if historical:
            receipt["origin"] = prior + "/1"
        actions.append(dict(tool="research_data", status=status, key=key, receipt=receipt))
        return key

    note = dict(benchmark=a, candidate=b, mechanism="共同需求", judgment="价格待核", invalidate="回款推迟",
                benchmark_key=add(a, "quality", {"rows": [1]}), candidate_key=add(b, "financials", {"rows": [2]}))
    key = add(a, "pdf/AN202601060000000001", {"excerpt": "项目已签署\n  框架合同"}, archived)
    other = add("000003.SZ", "pdf/AN202601060000000002", {"excerpt": "项目已签署 框架合同"})
    citation = dict(key=key, quote="已签署 框架合同", claim="尚需确认交付")

    def record(item):
        return stage(json.dumps(dict(note, citations=[item])), codes, codes, day, actions)

    assert record(dict(citation, key=other))["status"] == "invalid_citation"
    assert record(dict(citation, quote="已经交付"))["status"] == "invalid_citation"
    pair = record(citation)["comparison"]
    report = dict(actions=actions, comparisons=[pair], day=day)
    source = review_pairs(report)[0]["citations"][0]
    assert source["reused"] is archived
    assert source["excerpt"] == "项目已签署\n  框架合同"
    actions[2]["receipt"]["result"]["excerpt"] += "，后续已取消"
    assert record(citation)["status"] == "invalid_citation"
    assert review_pairs(report)[0]["unavailable"] == 1
    assert not review_pairs(report)[0]["citations"]
