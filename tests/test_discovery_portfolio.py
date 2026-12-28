"""Account inputs stay local even when the public research has a second earnings measure."""
from datetime import date
import json

import pytest

from trade_compass_agent.bots import discovery as worker
from trade_compass_agent.evaluation import discovery_recurring as adjusted
from test_discovery_frontier import CODE, DAYS, advance
from test_discovery_outlook import prepared
from test_discovery_review import start
from test_discovery_worker import public_feed


def write_ledger(root, *symbols):
    (root/"accounts.json").write_text(json.dumps([dict(id="scope1", name="private-account", kind="mid_term")]))
    (root/"paper_trades.jsonl").write_text("\n".join(
        json.dumps(dict(symbol=symbol, account="mid_term", side="buy", quantity=200, price=8,
                        timestamp="2026-01-06T10:00:00")) for symbol in symbols))


def data():
    pair = [public_feed(day, date(2025, 9, 30)) for day in DAYS[:2]]
    for snap in pair:
        rows = snap["market"]
        for i, pe in enumerate((40, 10, 11, 12, 14, 16, 19, -10, None)):
            code = f"{i:06}.SZ"
            rows[code] = dict(rows[CODE], SECUCODE=code, PE_TTM=pe)
    return pair


def test_account_isolation_with_offsets_across_midnight_and_closed_positions(tmp_path):
    write_ledger(tmp_path, "000000")
    accounts = tmp_path/"accounts.json"
    accounts.write_text(json.dumps(json.loads(accounts.read_text()) + [
        dict(id="scope2", name="second", kind="long_term")]))
    trades = tmp_path/"paper_trades.jsonl"
    original = json.loads(trades.read_text())
    records = [
        dict(original, account="long_term", timestamp="2026-01-06T16:00:00+00:00"),
        dict(original, symbol="000001", timestamp="2026-01-06T02:10:00Z"),
        original,
        dict(original, side="sell", timestamp="2026-01-06T03:00:00+00:00"),
    ]
    pair = data()
    for rows, expected in [(records[:1], set()), (records[:3], {CODE, "000001.SZ"}),
                           (records, {"000001.SZ"}), (records[::-1], {"000001.SZ"})]:
        raw = "\n".join(map(json.dumps, rows))
        trades.write_text(raw)
        with pytest.raises(ValueError, match="晚于行情截面"):
            worker.portfolio_context(tmp_path, "scope2", *pair)
        result = worker.portfolio_context(tmp_path, "scope1", *pair)
        assert result["positions"].keys() == expected
        assert trades.read_text() == raw


@pytest.mark.parametrize("bad", [
    dict(timestamp="private-bad-date"), dict(account="private-bad-account"),
    dict(side="private-unknown"), dict(price=-1), dict(quantity=0), dict(side="sell"),
    dict(price=float("nan")), dict(timestamp=None), None,
])
def test_invalid_local_trade_is_not_exposed_or_treated_as_zero_positions(tmp_path, bad):
    write_ledger(tmp_path, "000000")
    trades = tmp_path/"paper_trades.jsonl"
    trades.write_text(json.dumps(dict(json.loads(trades.read_text()), **bad) if bad else {}))
    with pytest.raises(ValueError, match="账本") as exc:
        worker.portfolio_context(tmp_path, "scope1", *data())
    assert "private" not in str(exc.value)


def test_same_exit_pe_excludes_both_companies_and_keeps_their_original_quotes(tmp_path):
    write_ledger(tmp_path, "000000", "000001")
    a, b = data()
    before = {f: f.read_bytes() for f in tmp_path.iterdir()}
    result = worker.portfolio_context(tmp_path, "scope1", a, b)
    assert before == {f: f.read_bytes() for f in tmp_path.iterdir()}
    assert result["pricing_basis"]["horizon_months"] == 12
    first = result["positions"][CODE]
    pair = first["hurdles"]["000001.SZ"]
    assert pair["other_peers"] == 5 and pair["exit_pe"] == 14 and pair["peer_already_held"]
    assert pair["held"]["flat_pct"] == pytest.approx(100*(40/14-1))
    assert pair["peer"]["plus_ten_pct"] == pytest.approx(100*(1.1*10/14-1))
    assert pair["flat_diff_pp"] == pytest.approx(-3000/14)
    assert pair["held"]["close"] == 10 and pair["held"]["pe"] == 40
    reverse = result["positions"]["000001.SZ"]["hurdles"][CODE]
    assert reverse["exit_pe"] == 14 and reverse["flat_diff_pp"] == -pair["flat_diff_pp"]
    assert first["hurdles"]["000007.SZ"]["gap"] == "nonpositive_or_missing_pe"
    assert "exit_pe" not in first["hurdles"]["000008.SZ"]
    assert first["advantage"] == "unverified" and first["driver"] == "unverified"
    assert result["outlooks"] == dict(status="not_captured", rows={})
    assert not any(field in json.dumps(result) for field in ("scope1", "private-account", "quantity", "timestamp"))
    b["market"]["000006.SZ"]["PE_TTM"] = 0
    limited = worker.portfolio_context(tmp_path, "scope1", a, b)
    thin = limited["positions"][CODE]["hurdles"]["000001.SZ"]
    assert thin["other_peers"] == 4 and thin["gap"] == "thin_peer_sample" and "held" not in thin


@pytest.mark.parametrize("target,field,val", [
    (0, "SECUCODE", "000888.SZ"), (1, "TRADE_DATE", "2026-01-05"), (1, "SECUCODE", "000006.SZ")])
def test_quote_binding_includes_alternative_and_reference(tmp_path, target, field, val):
    write_ledger(tmp_path, "000000")
    pair = data()
    pair[target]["market"][CODE if not target else "000001.SZ"][field] = val
    with pytest.raises(ValueError, match="报价"):
        worker.portfolio_context(tmp_path, "scope1", *pair)


def test_guidance_is_local_dated_and_not_repeated_for_every_peer(tmp_path):
    from test_discovery_recurring import paired_frame
    lane = prepared(tmp_path, paired_frame, worker.PublicRecurringPlan)
    write_ledger(lane.service.data_dir, "000001")
    advance(lane, 1)
    before = lane.snapshot()
    data = worker.portfolio_history(lane.service, lane.bot_id, "scope1")
    assert set(data["outlooks"]["rows"]) == {CODE}
    r = data["outlooks"]["rows"][CODE]
    assert adjusted.direction(r) == "up_down" and r["quarter"]["high_yuan"] == -10
    assert data["public_studies"] == {} and before == lane.snapshot()
    base = lane.service.data_dir/"discovery"/lane.bot_id
    pair = [json.loads((base/f"{day}.json").read_text())["data"] for day in DAYS[:2]]
    pair[1]["release_survey"]["pending"]["rows"][CODE]["board"] = "other"
    with pytest.raises(ValueError, match="预告"):
        worker.portfolio_context(lane.service.data_dir, "scope1", *pair)


@pytest.mark.parametrize("changed", ["paper_trades.jsonl", "accounts.json", "discovery"])
def test_late_ledger_or_research_change_invalidates_pending_response(tmp_path, monkeypatch, changed):
    lane = start(tmp_path)
    svc = lane.service
    write_ledger(svc.data_dir, "000001")
    original = worker.portfolio_context

    def concurrent(*args):
        data = original(*args)
        if changed == "discovery":
            with svc.connect(write=True) as db:
                db.execute("UPDATE bot_discovery_books SET data=json_insert(data,'$.events[#]',json(?))",
                           (json.dumps(dict(topic="test", index=0, action="started")),))
        else:
            p = svc.data_dir/changed
            p.write_text(p.read_text()+"\n")
        return data

    monkeypatch.setattr(worker, "portfolio_context", concurrent)
    with pytest.raises(ValueError, match="发生变化"):
        worker.portfolio_history(svc, lane.bot_id, "scope1")


@pytest.mark.parametrize("enabled", [False, True])
def test_explicit_research_scope_is_process_local(tmp_path, enabled):
    from test_discovery_recurring import paired_frame
    from trade_compass_agent.config import AppConfig, LLMConfig

    lane = prepared(tmp_path, paired_frame, worker.PublicDriverPlan)
    svc = lane.service
    write_ledger(svc.data_dir, CODE[:6])
    advance(lane, 1, None)
    if enabled:
        lane.research_account = "scope1"
    cfg = AppConfig(data_dir=svc.data_dir, memory_dir=svc.memory_dir,
                    llm=LLMConfig(provider="codex", model="test"))
    packet = svc.claim("work", config=cfg, discovery=lane)["packet"]
    assert packet.get("comparison_boards") == (["A"] if enabled else None)
    assert not any(x in str(packet) for x in ("scope1", "private-account", "mid_term", "quantity"))
    assert worker.BotDiscovery(svc, lane.bot_id, lane.plan).research_account is None


def test_local_coverage_separates_a_peer_study_from_an_operating_link():
    view = dict(day="2026-01-06", positions={"A": {}}, public_studies={"B": {}}, unmatched=[])
    assert worker.portfolio_view.coverage(view)["researched"] == 0
    view["public_studies"]["A"] = {}
    view["operating_comparison"] = dict(status="observed", comparisons={
        "A": {"B": dict(transmission="joint_pressure"), "C": dict(transmission="joint_benefit")}})
    result = worker.portfolio_view.coverage(view)
    assert result["researched"] == result["joint_benefit"] == 1
    assert result["linked"] == 2 and result["advantage"] == "unverified"


@pytest.mark.parametrize("mode", ["denied", "empty", "multiple", "later"])
def test_research_scope_checks_permissions_and_time(tmp_path, mode, monkeypatch):
    from test_discovery_recurring import paired_frame
    from trade_compass_agent.config import AppConfig, LLMConfig

    lane = prepared(tmp_path, paired_frame, worker.PublicDriverPlan)
    svc = lane.service
    symbols = [] if mode == "empty" else ["000000", "000012"]
    write_ledger(svc.data_dir, *symbols)
    advance(lane, 1, None)
    lane.research_account = "scope1"
    cfg = AppConfig(data_dir=svc.data_dir, memory_dir=svc.memory_dir,
                    llm=LLMConfig(provider="codex", model="test"))
    if mode == "denied":
        # BotService.update normalizes capabilities. Simulate an effective denial at the reader.
        read = svc._bot

        def denied(*args, **kwargs):
            bot = read(*args, **kwargs)
            bot["spec"]["capabilities"]["portfolio_readonly"] = False
            return bot

        monkeypatch.setattr(svc, "_bot", denied)
    if mode == "later":
        path = svc.data_dir/"paper_trades.jsonl"
        path.write_text(path.read_text().replace("2026-01-06", "2026-01-08"))
    if mode in ("denied", "later"):
        before = lane.snapshot()
        with pytest.raises(PermissionError if mode == "denied" else ValueError):
            svc.claim("work", config=cfg, discovery=lane)
        assert lane.snapshot() == before
    else:
        packet = svc.claim("work", config=cfg, discovery=lane)["packet"]
        assert packet.get("comparison_boards") == (["A", "C"] if mode == "multiple" else None)


@pytest.mark.parametrize("mode", ["public", "combined", "unknown"])
def test_explicit_public_benchmark_is_not_inferred_from_holdings(tmp_path, mode):
    from test_discovery_recurring import paired_frame
    from trade_compass_agent.config import AppConfig, LLMConfig

    lane = prepared(tmp_path, paired_frame, worker.PublicDriverPlan)
    svc = lane.service
    if mode == "combined":
        write_ledger(svc.data_dir, CODE[:6], "000012")
        lane.research_account = "scope1"
    lane.comparison_symbols = ("123456.SZ",) if mode == "unknown" else ("000001.SZ",)
    advance(lane, 1, None)
    cfg = AppConfig(data_dir=svc.data_dir, memory_dir=svc.memory_dir,
                    llm=LLMConfig(provider="codex", model="test"))
    if mode == "unknown":
        before = lane.snapshot()
        with pytest.raises(ValueError, match="比较基准"):
            svc.claim("work", config=cfg, discovery=lane)
        assert lane.snapshot() == before
        return
    p = svc.claim("work", config=cfg, discovery=lane)["packet"]
    assert p["public_benchmarks"] == {"000001.SZ": dict(board="A", studied=False)}
    assert not any(x in str(p) for x in ("scope1", "private-account", "mid_term", "quantity"))
    assert not worker.BotDiscovery(svc, lane.bot_id, lane.plan).comparison_symbols


@pytest.mark.parametrize("mode", ["empty", "one", "multiple", "changed", "other"])
def test_process_position_grant_scoped_to_unchanged_account(tmp_path, mode):
    from test_discovery_recurring import paired_frame
    from trade_compass_agent.config import AppConfig, LLMConfig

    lane = prepared(tmp_path, paired_frame, worker.PublicDriverPlan)
    svc = lane.service
    symbols = {"empty": [], "multiple": ["000000", "000012"]}.get(mode, ["000000"])
    write_ledger(svc.data_dir, *symbols)
    advance(lane, 1, None)
    lane.research_account = "scope1"
    lane.position_grant = ("other" if mode == "other" else "scope1", worker.portfolio_view.account_version(svc.data_dir))
    cfg = AppConfig(data_dir=svc.data_dir, memory_dir=svc.memory_dir,
                    llm=LLMConfig(provider="codex", model="test"))
    if mode == "changed":
        write_ledger(svc.data_dir, "000012")
    if mode in {"changed", "other"}:
        before = lane.snapshot()
        with pytest.raises(PermissionError):
            svc.claim("work", config=cfg, discovery=lane)
        assert before == lane.snapshot()
        return
    packet = svc.claim("work", config=cfg, discovery=lane)["packet"]
    assert set(packet.get("public_benchmarks", {})) == {f"{code}.SZ" for code in symbols}
    assert not any(x in str(packet) for x in ("private-account", "scope1", "quantity", "mid_term", "paper_trades"))
    assert worker.BotDiscovery(svc, lane.bot_id, lane.plan).position_grant is None


def test_mechanism_leads_cross_industries_without_future_titles_or_repeat_studies():
    from trade_compass_agent.bots.discovery_portfolio import _leads

    note = dict(subject=CODE, search_terms=["运费"], factor="结算运费", move="fall",
                effect="benefit", channel="运输成本", falsifier="锁价")
    today = dict(eiTime="2026-01-07", codes=[dict(stock_code=c) for c in ["000001", "000002"]],
                 title="运 费结算方式调整")
    current = dict(day="2026-01-07", finance={}, notices={"a": today, "b": dict(today, eiTime="2026-01-08")})
    pools = {"运输": {"000001.SZ": []}, "零售": {"000002.SZ": []}}
    leads = _leads({"ref": note}, {CODE}, pools, current, {"000002.SZ"})
    assert leads["ref"]["candidates"] == {"000001.SZ": dict(board="运输", notices={"a": ["运费"]})}
    assert not _leads({"ref": note}, {"000002.SZ"}, pools, current, set())


def test_net_switch_hurdle_keeps_unknown_separate_from_zero():
    pricing = dict(status="conditional", required_factor_ratio=.995)
    net = worker.portfolio_view._net_hurdle
    assert net(pricing, None) == {"status": "unknown_cost"}
    assert net(pricing, 0)["scenarios"][0]["equal_growth_edge"] == "peer"
    assert net(pricing, 50)["scenarios"][0]["equal_growth_edge"] == "equal"
    assert net(pricing, 100)["scenarios"][0]["equal_growth_edge"] == "held"
    assert net(dict(status="unavailable"), 100)["status"] == "unavailable"
    for invalid in (True, -1, 10000, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            worker.portfolio_history(None, "id", "a", cost_bps=invalid)


def test_public_explanations_find_unstudied_issuers_and_respect_cutoff(monkeypatch):
    from trade_compass_agent.evaluation import discovery_exposure as ex

    market = {c: {"SECUCODE": c} for c in ("A", "B", "C")}
    rows = [dict(SECUCODE=c, NOTICE_DATE="2026-05-01", REPORT_DATE="2026-06-30",
                 CHANGE_REASON_EXPLAIN="海 运费下降" if c != "C" else "原材料") for c in market]
    monkeypatch.setattr(ex.survey, "_rows", lambda *args: rows)
    day = date(2026, 5, 4)
    source = ex.capture(day, market)
    current = dict(day=str(day), public_explanations=source)
    lead = dict(terms=["海运费"], candidates={})
    seen = ex.attach(current, {"零售": market}, {"ref": lead}, {"A"}, {"A"})
    assert seen["new_matches"] == 1 and seen["issuers"] == 2
    assert lead["candidates"] == {"B": dict(board="零售", notices={}, guidance=[
        dict(issued="2026-05-01", period="2026-06-30", terms=["海运费"], contexts={"海运费": "海运费下降"})])}
    assert ex.attach(current, {"零售": market}, {"ref": dict(terms=["海运费"], candidates={})},
                     {"A"}, {"B"})["new_matches"] == 0
    rows[0]["NOTICE_DATE"] = str(day)
    assert ex.capture(day, market)["status"] == "execution_failed"
    source["records"]["B"][0]["issued"] = str(day)
    with pytest.raises(ValueError):
        ex.attach(current, {"零售": market}, {}, set(), set())
    assert ex.attach({}, {}, {}, set(), set())["status"] == "not_captured"
    rows.clear()
    assert ex.capture(day, market)["status"] == "unavailable"


def test_net_stress_only_claims_an_edge_strictly_outside_all_scenarios():
    stress = worker.portfolio_view._stress
    net = dict(status="conditional", scenarios=[dict(required_factor_ratio=v) for v in (1.2, .8, 1)])
    assert stress(net, None)["status"] == "unknown_growth"
    assert stress(net, (1.21, 1.4))["scenario_edge"] == "peer"
    assert stress(net, (.6, .79))["scenario_edge"] == "held"
    assert stress(net, (.8, 1.2))["scenario_edge"] == "sensitive"
    for bounds in ((0, 2), (1.2, 1), (1, float("inf")), (1,)):
        with pytest.raises(ValueError):
            worker.portfolio_history(None, "b", "a", cost_bps=50, growth_range=bounds)
    with pytest.raises(ValueError):
        worker.portfolio_history(None, "b", "a", growth_range=(1, 2))


def test_context_prefers_specific_terms_but_does_not_drop_broad_hits():
    from trade_compass_agent.evaluation import discovery_exposure as ex

    row = dict(issued="2026-03-01", period="2025-12-31", text="燃料价格上升")
    records = {"A": [row, dict(row, issued="2026-03-02")], "B": [dict(row, text="燃料价格上升，航线减少")]}
    current = dict(day="2026-04-01", public_explanations=dict(status="observed", records=records,
                   captured="2026-04-01", first="2025-04-01", before="2026-04-01"))
    for focus in (None, "运输"):
        lead = dict(terms=["燃料", "航线"], candidates={})
        cover = ex.attach(current, {"运输": records}, {"ref": lead}, set(), set(), focus=focus)
        assert cover["term_issuers"] == {"燃料": 2, "航线": 1}
        assert cover["new_matches"] == 2
        assert ("contexts" in lead["candidates"]["A"]["guidance"][0]) == bool(focus)
        assert "航线减少" in lead["candidates"]["B"]["guidance"][0]["contexts"]["航线"]


def test_unmatched_operating_context_survives_no_shared_words():
    from trade_compass_agent.evaluation import discovery_exposure as ex

    def entry(day, text):
        return dict(issued=day, period="2026-03-31", text=text)

    records = {"A": [entry("2026-03-10", "出口运价")],
               "B": [entry("2026-03-12", "订舱代理按比例收佣"), entry("2026-03-01", "旧合同")],
               "C": [entry("2026-03-13", "已研究")]}
    current = dict(day="2026-04-01", public_explanations=dict(status="observed", records=records,
                   before="2026-04-01", first="2025-04-01", captured="2026-04-01"))
    leads = {"x": dict(terms=["运价"], candidates={})}
    pools = {"运输": records}
    ex.attach(current, pools, leads, {"C"}, set())
    assert set(leads["x"]["candidates"]) == {"A"}
    def examples(**packet):
        return ex.unmatched_context(current, pools, leads, {"C"}, packet)
    sector = examples(market={}, summaries={"运输": []})["sectors"]["运输"]
    assert sector["code"] == "B" and sector["excerpt"] == "订舱代理按比例收佣"
    members = examples(direction={"board": "运输"}, summaries=records)["members"]
    assert members == {"B": sector}
    # A recheck with no new driver must still allow independent business reading.
    fallback = ex.unmatched_context(current, pools, {}, {"C"}, dict(direction={"board": "运输"}, summaries=records))
    assert set(fallback["members"]) == {"A", "B"}
    assert not examples(market={}, summaries={"其他": []})
    assert not examples(online={}, direction={}, summaries=records)
    assert set(leads["x"]["candidates"]) == {"A"}


def test_paired_research_growth_and_switch_thresholds():
    stress = worker.portfolio_view._research_stress
    def case(a, b, fee=50, gaps=()):
        return stress(dict(growth_assumption_pct=a), dict(growth_assumption_pct=b), fee, gaps)
    assert case(None, 40)["status"] == case(10, False)["status"] == "missing_assumption"
    missing = case(0, 50, None)
    assert missing["status"] == "unknown_cost" and "decision" not in missing
    assert all("net_spread_pp" not in r for r in missing["scenarios"])
    assert case(0, 25, 0)["decision"] == "sensitive"
    assert case(0, 50)["decision"] == "review_peer"
    assert case(0, 50, gaps=["risk_review"])["decision"] == "blocked"
    assert case(50, 0)["decision"] == "held_in_scenarios"
    assert case(10, 10)["worst_net_pp"] == pytest.approx(100 * (1.1 * .8 * .995 - 1.1))
    for row in case(10, 10)["scenarios"]:
        assert row["peer_multiple"] * (1 - row["break_even_cost_bps"] / 10000) == pytest.approx(row["held_multiple"])
