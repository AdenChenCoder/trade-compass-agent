"""One public result can have different private constraints without running the Agent again."""
from datetime import date
import json
from types import SimpleNamespace

import pytest
from test_discovery_activity import raw
from test_discovery_portfolio import write_ledger
from test_discovery_settings import at, change, client, cycle, daily, mock_research, setup, worker
from test_free_data_sources import response
from trade_compass_agent.bots.runtime import BotSupervisor
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.evaluation import discovery_sources
from trade_compass_agent.evaluation.agent_research import _hash

BASE = "000001.SZ"
PEER = "000003.SZ"
LIMITS = dict(horizon_months=12, max_scenario_loss_pct=5, min_median_amount_wan=105)
REQUEST = dict(day="2026-01-06", expected_revision=1, cost_bps=20, criteria=LIMITS)


@pytest.fixture
def comparison(tmp_path, monkeypatch):
    def existing(case="candidate", *, evidence="actual", risk="客户集中", growth=20):
        svc, cfg, args = setup(tmp_path)
        write_ledger(cfg.data_dir, "000001")
        at(monkeypatch, args.start)
        path = f"/bots/{args.bot_id}/discovery"
        web = client(monkeypatch, cfg)
        seen = []

        def get(url, params, **kwargs):
            code, _, _, day, *_ = params["param"].split(",")
            seen.append((code, day))
            return response(dict(code=0, data={code: dict(day=raw(date.fromisoformat(day)))}))

        network = discovery_sources.fetch

        def fetch(key, data, day, records):
            code, tool = key.split("/")
            if tool == "trading_activity":
                return network(key, data, day, records)
            result = dict(rows=[dict(SECUCODE=code, REPORT_DATE="2025-09-30", revenue=30 if code == BASE else 60)])
            return dict(subject=code, tool=tool, status="observed", as_of=day, result=result, digest=_hash(result))

        def compare(execute):
            def use(name, **kw):
                return json.loads(execute(SimpleNamespace(name=name, arguments=json.dumps(kw))))
            note = dict(benchmark=BASE, candidate=PEER, mechanism="出口订单", judgment="比较公开的定价假设",
                        invalidate="订单取消", downside=risk, benchmark_key=BASE+"/quality", candidate_key=PEER+"/financials",
                        benchmark_eps_pct=-25, candidate_eps_pct=growth)
            if case:
                note["relative_case"] = case
            for key in (note["benchmark_key"], note["candidate_key"]):
                assert use("research_data", key=key)["status"] == "observed"
            if evidence == "actual":
                for code in (PEER, BASE):
                    assert use("research_data", key=code+"/trading_activity")["status"] == "observed"
            assert use("record_comparison", note=json.dumps(note))["status"] == "staged"

        monkeypatch.setattr("requests.get", get)
        monkeypatch.setattr(discovery_sources, "fetch", fetch)
        calls = mock_research(monkeypatch, compare)
        ledger = daily.accounts(svc, args.bot_id)["ledger"]
        daily.configure(svc, cfg, args.bot_id, change(account_id="scope1", share_position_symbols=True, ledger=ledger))
        supervisor = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            cycle(supervisor)
        finally:
            supervisor.stop()
        return web, path, cfg, args.bot_id, calls, seen
    return existing


def test_current_owner_only_can_test_conditions_without_changing_report_messages_or_agent(comparison):
    web, path, cfg, bot_id, calls, requests = comparison()
    reopened = BotService(cfg.data_dir, cfg.memory_dir)
    history = worker.history(reopened, bot_id)
    original = web.get(path).json()
    assert len(requests) == 2 and len(calls) == 1
    query = path+"/comparisons"
    legacy = web.post(query, json=dict(REQUEST, criteria=None))
    assert legacy.is_success and "fit" not in legacy.json()["comparisons"][0]

    def test(**updates):
        payload = dict(REQUEST, **updates)
        reply = web.post(query, json=payload)
        assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
        pair, = reply.json()["comparisons"]
        ref = worker.portfolio_history(reopened, bot_id, "scope1", cost_bps=payload["cost_bps"],
                                       growth_range=payload.get("growth_range"),
                                       criteria=daily.ComparisonRequest.model_validate(payload).criteria)
        assert pair["fit"] == ref["native_comparisons"][0]["fit"]
        return pair["fit"]

    result = test()
    assert result["status"] == "conditional_peer" and not result["issues"]
    assert result["candidate_loss_pct"] == pytest.approx(4.192)
    assert result["held_loss_pct"] == pytest.approx(40)
    assert result["peer"]["median_amount_yuan"] == result["held"]["median_amount_yuan"] == 1_050_000
    assert test(criteria=dict(LIMITS, max_scenario_loss_pct=4.192))["status"] == "conditional_peer"
    for param, val, reason in [("max_scenario_loss_pct", 4.19, "loss_limit"),
                               ("min_median_amount_wan", 105.01, "liquidity_limit"),
                               ("horizon_months", 3, "different_horizon")]:
        row = test(criteria=dict(LIMITS, **{param: val}))
        assert row["status"] != "conditional_peer" and reason in row["issues"]
        if param == "horizon_months":
            assert "candidate_loss_pct" not in row
        partial = {k: v for k, v in LIMITS.items() if k != param}
        assert test(criteria=partial)["status"] == "incomplete"
    assert test(cost_bps=None)["status"] == "incomplete"
    assert test(cost_bps=0)["status"] == "conditional_peer"
    assert test(cost_bps=3000)["status"] != "conditional_peer"
    assert test(growth_range=[.1, .2])["status"] != "conditional_peer"
    for invalid in ({"horizon_months": True}, {"horizon_months": 0}, {"horizon_months": 1.1},
                    {"max_scenario_loss_pct": "0"}, {"max_scenario_loss_pct": 101},
                    {"min_median_amount_wan": -1}, {"min_median_amount_wan": True},
                    {"secret": "no"}, {"account_id": "other"}):
        assert web.post(query, json=dict(REQUEST, criteria=invalid)).status_code == 422
    assert web.get(path).json() == original
    assert worker.history(reopened, bot_id) == history
    assert not reopened.snapshot(bot_id)["messages"]
    assert len(calls) == 1 and len(requests) == 2
    assert not any(k in str(history)+str(calls)+str(web.get(path+"/settings").json()) for k in LIMITS)
    write_ledger(cfg.data_dir, "000001", "000002")
    assert web.post(query, json=REQUEST).status_code == 403


@pytest.mark.parametrize("opts,reason", [
    (dict(case=None), "no_case"), (dict(case="different"), "different_driver"),
    (dict(case="benchmark"), "benchmark_preferred"), (dict(case="sensitive"), "research_sensitive"),
    (dict(case="uncertain"), "no_case"), (dict(growth=None), "missing_assumption"),
    (dict(risk=None), "missing_downside"), (dict(evidence="absent"), "liquidity_unknown"),
    (dict(growth=-20), "scenario_sensitive")])
def test_optimistic_cost_or_growth_input_cannot_override_missing_or_contrary_evidence(comparison, opts, reason):
    web, path, *_ = comparison(**opts)
    result = web.post(path+"/comparisons", json=dict(REQUEST, cost_bps=0, growth_range=[1.7, 2]))
    assert result.status_code == 200
    row, = result.json()["comparisons"]
    assert row["fit"]["status"] != "conditional_peer" and reason in row["fit"]["issues"]


@pytest.mark.parametrize("positions, unmatched", [((), 0), (("999900",), 1)])
def test_absent_benchmarks_do_not_block_market_observation(tmp_path, monkeypatch, positions, unmatched):
    svc, cfg, args = setup(tmp_path)
    write_ledger(cfg.data_dir, *positions)
    at(monkeypatch, date.fromisoformat(REQUEST["day"]))
    calls = mock_research(monkeypatch)
    ledger = daily.accounts(svc, args.bot_id)["ledger"]
    daily.configure(svc, cfg, args.bot_id, change(account_id="scope1", share_position_symbols=True, ledger=ledger))
    supervisor = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        cycle(supervisor)
    finally:
        supervisor.stop()
    assert len(calls) == 1 and "公开比较基准" not in calls[0][0].content and "999900" not in calls[0][0].content
    web = client(monkeypatch, cfg)
    query = f"/bots/{args.bot_id}/discovery/comparisons"
    response = web.post(query, json=REQUEST)
    assert response.status_code == 200
    result = response.json()
    assert result["positions"] == 0 and result["unmatched"] == unmatched and result["day"] == REQUEST["day"]
    assert not result["comparisons"]
    (cfg.data_dir/"paper_trades.jsonl").unlink()
    assert web.post(query, json=REQUEST).status_code == 403


@pytest.mark.parametrize("previous", ["new", "different_board"])
def test_local_range_cannot_pass_when_current_candidate_has_no_comparable_history(
        comparison, monkeypatch, previous):
    import test_discovery_settings as settings

    public_feed = settings.public_feed

    def feed(day, *args, **kwargs):
        frame = public_feed(day, *args, **kwargs)
        if str(day) < REQUEST["day"]:
            if previous == "new":
                frame["market"].pop(PEER)
            else:
                frame["market"][PEER]["BOARD_NAME"] = "原行业"
        return frame

    monkeypatch.setattr(settings, "public_feed", feed)
    web, path, cfg, bot_id, calls, requests = comparison()
    query = path + "/comparisons"
    plain, = web.post(query, json=REQUEST).json()["comparisons"]
    assert plain["fit"]["status"] == "conditional_peer"
    assert plain["independent"]["status"] == "unavailable"
    payload = dict(REQUEST, growth_range=[0.1, 0.2])
    tested, = web.post(query, json=payload).json()["comparisons"]
    assert tested["sensitivity"]["status"] == "unavailable"
    assert tested["research_stress"] == plain["research_stress"]
    assert tested["fit"]["status"] == "incomplete"
    assert tested["fit"]["issues"] == ["range_unavailable"]
    reopened = BotService(cfg.data_dir, cfg.memory_dir)
    ref = worker.portfolio_history(reopened, bot_id, "scope1", cost_bps=payload["cost_bps"],
                                   growth_range=payload["growth_range"],
                                   criteria=daily.ComparisonRequest.model_validate(payload).criteria)
    assert tested["fit"] == ref["native_comparisons"][0]["fit"]
    assert len(calls) == 1 and len(requests) == 2
