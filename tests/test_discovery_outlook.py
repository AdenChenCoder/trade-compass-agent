"""Public guidance is a possible question. A scan by itself never earns a review."""
from datetime import date
import json
from types import SimpleNamespace

import pytest
import requests

from trade_compass_agent.bots import discovery as worker, discovery_review as reader
from trade_compass_agent.evaluation import discovery_outlook as outlook, discovery_survey as su
from trade_compass_agent.evaluation import discovery_schedule as sc, discovery_repricing as rp
from trade_compass_agent.llm.providers import ChatCompletion, LLMExecutionCancelled
from test_discovery_survey import CODE, DAY, DATES, PERIOD, guidance, quote, statement
import test_discovery_frontier as fx

BASE = date(2025, 9, 30)
FIRST = DAY.replace(day=7)
PEERS = [f"00000{i}.SZ" for i in range(5)]


def inputs():
    history = {d: {k: quote(d, k) for k in [CODE, *PEERS]} for d in DATES}
    for d, table in history.items():
        table[CODE].update(PE_TTM=-10, CLOSE_PRICE=10, CHANGE_RATE=0)
    for i, k in enumerate(PEERS):
        history[DAY][k].update(CLOSE_PRICE=10+i, CHANGE_RATE=10*i)
    return outlook.Inputs(BASE, {CODE: statement(period=str(BASE), NOTICE_DATE="2025-10-15")}, history)


def raw(**updates):
    return dict(dict(guidance(), NOTICE_DATE="2026-01-07", PREYEAR_SAME_PERIOD=-20), **updates)


def stable(inp, *rows):
    return outlook.assemble(inp, DAY, inp.history[DAY], rows or [raw()], {CODE: BASE})


def test_screen_without_new_filing_uses_matching_peers_excludes_self_and_allows_loss():
    inp = inputs()
    assert rp.movement(quote(DAY), [inp.history[d][CODE] for d in DATES]) == "quote_version_mismatch"
    assert rp.movement(inp.history[DAY][CODE], [inp.history[d][CODE] for d in DATES]).startswith("nonpositive")
    sample = stable(inp, raw(), raw(SECUCODE=PEERS[1], PREYEAR_SAME_PERIOD=160))
    data = sample.model_dump(mode="json", exclude_none=True)
    assert outlook.Panel.model_validate(data) == sample
    r = data["rows"][CODE]
    assert r["peers"] == 5 and r["peer_pct"] == pytest.approx(20)
    assert outlook.metrics(r) == [500, 600, -20]
    assert outlook.metrics(data["rows"][PEERS[1]]) == [-50, -37.5, -10]
    assert outlook.summary(data["rows"]) == [2, 1, 1, 2, 1, 0]
    assert outlook.summary({}) == [0]*6 and outlook.metrics(None) == [None]*3
    for prior in (0, None, True):
        unknown = stable(inp, raw(PREYEAR_SAME_PERIOD=prior)).model_dump(mode="json", exclude_none=True)
        assert outlook.metrics(unknown["rows"][CODE]) == [None, None, -20]
    assert outlook.metrics(dict(r, low=-10, high=0)) == [50, 100, -20]


def test_keep_earliest_visible_and_latest_range_but_no_fallback_if_latest_unreadable():
    inp = inputs()
    initial = raw(NOTICE_DATE="2026-01-06", PREDICT_AMT_UPPER=145)
    sample = stable(inp, raw(), initial)
    r = sample.rows[CODE]
    assert (r.first_seen, r.issued, r.high) == (DATES[2], FIRST, 100)
    assert r.gap == "before_quote_window" and r.price_pct is None
    assert not stable(inp, initial, raw(PREDICT_AMT_UPPER=None)).rows
    assert not stable(inp, initial, raw(PREDICT_AMT_LOWER=120)).rows
    assert not stable(inp, raw(REPORT_DATE="2026-03-31")).rows
    assert not stable(inp, raw(NOTICE_DATE="2025-01-07")).rows
    assert not stable(inp, raw(SECUCODE="no-issuer")).rows
    two = outlook.assemble(inp, DAY, inp.history[DAY], [raw(), raw(REPORT_DATE=str(BASE))], {})
    assert two.rows[CODE].period == BASE and two.counts["overlapping_periods"] == 1
    for spec in (dict(NOTICE_DATE=str(DAY)), dict(REPORT_DATE="2025-10-01"), dict(PREDICT_FINANCE_CODE="005")):
        with pytest.raises(ValueError):
            stable(inp, raw(**spec))


def test_comparable_requires_price_and_shares_same_sessions_and_five_others():
    inp = inputs()
    no_quotes = outlook.assemble(inp._replace(history={}), DAY, inp.history[DAY], [raw()], {})
    assert no_quotes.rows[CODE].gap == "missing_quote_window"
    inp.history[FIRST][PEERS[0]]["TOTAL_SHARES"] = 1
    r = stable(inp).rows[CODE]
    assert r.gap == "thin_peer_sample" and r.peers == 4 and r.price_pct is r.peer_pct is None
    inp.history[FIRST][CODE]["BOARD_NAME"] = "其他"
    assert stable(inp).rows[CODE].gap == "classification"
    del inp.history[FIRST]
    assert stable(inp).rows[CODE].gap == "missing_session"


def test_capture_separates_issued_from_visible_and_reuses_period_queries(monkeypatch):
    inp = inputs()
    calls = []
    def rows(report, fields, where, order, key):
        calls.append(report)
        if report == outlook.FINANCE:
            assert "2026-01-07" in where and PERIOD in where
            return [statement(PEERS[1], NOTICE_DATE="2026-01-06")]
        assert "PREYEAR_SAME_PERIOD" in fields and str(BASE) in where
        return [raw(SECUCODE=k, NOTICE_DATE="2026-01-06") for k in (CODE, *PEERS[:3])] + [
            raw(REPORT_DATE=str(BASE))]
    monkeypatch.setattr(su, "_rows", rows)
    monkeypatch.setattr(su, "statements", lambda *_: [statement(PEERS[0]), statement(PEERS[2], UPDATE_DATE=str(DAY))])
    monkeypatch.setattr(su, "ranges", lambda *_: pytest.fail("duplicate call"))
    result = su.capture(DAY, inp.history[DAY], 2, inputs=inp)
    assert result.first == FIRST and result.pending.status == result.status == "observed"
    assert calls == [outlook.estimates.GUIDANCE, outlook.FINANCE]
    assert list(result.matched) == [PEERS[0]] and list(result.pending.rows) == [CODE]
    assert result.pending.counts["already_issued"] == 4


@pytest.mark.parametrize("failure,expected", [(su.Unavailable, "unavailable"), (requests.Timeout, "execution_failed"),
                                             (ValueError, "execution_failed")])
def test_optional_panel_failure_does_not_drop_actual_comparisons(monkeypatch, failure, expected):
    inp = inputs()
    def fail(*_):
        raise failure("private response")
    monkeypatch.setattr(outlook, "_guidance", fail)
    monkeypatch.setattr(su, "statements", lambda *_: [statement()])
    monkeypatch.setattr(su, "ranges", lambda *_: [guidance()])
    result = su.capture(DAY, inp.history[DAY], 2, inputs=inp)
    assert result.status == "observed" and result.pending.status == expected
    assert not result.pending.rows and list(result.matched) == [CODE] and "private" not in result.model_dump_json()
    monkeypatch.setattr(su, "statements", fail)
    result = su.capture(DAY, inp.history[DAY], 2, inputs=inp)
    assert result.status == result.pending.status == expected and not result.pending.rows


def test_cancellation_and_corrupt_coverage(monkeypatch):
    inp = inputs()
    def cancel(*_):
        raise LLMExecutionCancelled()
    monkeypatch.setattr(outlook, "_guidance", cancel)
    with pytest.raises(LLMExecutionCancelled):
        outlook.capture(inp, FIRST, DAY, inp.history[DAY], [])
    monkeypatch.setattr(outlook, "_guidance", lambda *_: [raw(NOTICE_DATE=str(DAY))])
    result, indexed = outlook.capture(inp, FIRST, DAY, inp.history[DAY], [])
    assert result.status == "execution_failed" and not indexed
    with pytest.raises(ValueError):
        outlook._issued(inp, FIRST, DAY, [statement(NOTICE_DATE=str(DAY))], [])
    with pytest.raises(ValueError):
        outlook._issued(inp._replace(finance={CODE: statement(PEERS[1])}), FIRST, DAY, [], [])


def test_corroboration_null_history_is_not_a_conflict_and_conflicts_can_only_downgrade():
    inp = inputs()
    candidate = stable(inp).rows[CODE].model_dump(mode="json")
    doc = {"本日": quote(DAY), "待核预告": candidate}
    base = dict(text=json.dumps(doc), id=f"{DAY}/{CODE}", subject=CODE, available=str(DAY))
    result = dict(assessment=dict(signal="opportunity", attention="silent"), evidence=[base["id"]])
    series = [[str(d), 10., 0., 1000] for d in DATES]
    def settle(tool, data, signal="opportunity", attention="review"):
        result["assessment"] = dict(signal=signal, attention=attention)
        su.settle(base, result, {"extra": dict(status="observed", tool=tool, result=data)})
        public = reader._market_reading(doc, result, {})
        assert public["outlook"] == candidate
        return public["conflict"], result["assessment"]["attention"]
    assert settle("financials", dict(issued_through=None), attention="silent") == (False, "silent")
    assert settle("profit_guidance", dict(ranges=[[PERIOD, str(FIRST), 80, 100]])) == (False, "review")
    assert settle("price_path", dict(closes=series[:2])) == (False, "review")
    assert settle("price_path", dict(closes=series)) == (False, "review")
    assert settle("price_path", dict(gap="quote_version_mismatch")) == (True, "silent")
    assert settle("price_path", dict(closes=[[str(DAY), 11., 10., 1000]] + series[1:])) == (True, "silent")
    assert settle("financials", dict(issued_through=PERIOD)) == (True, "silent")
    assert settle("profit_guidance", dict(ranges=[[PERIOD, str(FIRST), 80, 130]])) == (True, "silent")
    assert settle("profit_guidance", dict(gaps=[[PERIOD, str(FIRST), "gap"]]), signal="risk") == (True, "review")
    with pytest.raises(ValueError):
        reader._market_reading(dict(doc, 待核预告=dict(candidate, high=200)), result, {})
    for edit in (dict(subject="wrong"), dict(board="wrong"), dict(period="2026-03-31"),
                 dict(issued=str(DAY)), dict(gap="thin_peer_sample"), dict(peers=4), dict(peer_pct=None)):
        with pytest.raises(ValueError):
            outlook.bound(dict(candidate, **edit), CODE, candidate["board"], DAY)


def prepared(root, damage=None, plan=worker.PublicOutlookPlan):
    lane = fx.lane_at(root, plan, observation_sessions=2, period=BASE)
    path = lane.service.data_dir/"discovery"/lane.bot_id/f"{fx.DAYS[1]}.json"
    data = json.loads(path.read_text())["data"]
    first, day = map(str, fx.DAYS[:2])
    start = str(outlook.prev_trading_day(fx.DAYS[0]))
    member = dict(board="A", period=PERIOD, first_seen=first, issued=first, low=100, high=130, previous=80,
                  before=start, price_pct=-2, peer_pct=1, peers=5, subject=fx.CODE)
    pending = dict(day=day, period=str(BASE), status="observed", sources={"guidance": "c", "reports": "d"},
                   rows={fx.CODE: member, "000006.SZ": dict(member, board="B", subject="000006.SZ", previous=150)})
    data["release_survey"] = dict(day=day, first=first, status="observed", reports=0, gaps={}, sources={"reports": "a"},
                                  pending=pending, matched={})
    data["repricing"] = dict(day=day, first=start, status="observed", sources={d: "c" for d in (day, first, start)},
                             gaps={"missing_session": 16}, rows={
                                 fx.CODE: dict(board="A", price=-2, multiple=-10, implied=8.89),
                                 "000006.SZ": dict(board="B", price=-2, multiple=-10, implied=8.89)})
    if damage:
        damage(data, pending)
    path.write_text(json.dumps(dict(data=data, digest=sc._hash(data))))
    return lane


@pytest.mark.parametrize("damage", [lambda d, p: d.pop("repricing"), lambda d, p: p.update(period="2025-06-30"),
                                   lambda d, p: p["rows"][fx.CODE].update(board="B")])
def test_reject_changed_window_board_or_baseline_before_spending(tmp_path, damage):
    lane = prepared(tmp_path, damage)
    with pytest.raises(ValueError):
        fx.advance(lane, 1)
    assert not lane.snapshot()["used"]


def test_no_bulletin_guidance_reaches_agenda_probe_outside_reader_and_matured_prior(tmp_path):
    lane = prepared(tmp_path)
    assert fx.advance(lane, 1)
    assert not fx.advance(lane, 1)
    proposal = dict(group="guidance_floor_change", bins=2, where={"guidance_ceiling_change": "positive"},
                    match={"guidance_peer_return": "negative"})
    def validate(packet, decision):
        def mock(messages, tools):
            assert not tools and "guidance_peer_return" in messages[0].content
            return ChatCompletion(provider="codex", model="test", content=decision.model_dump_json())
        cfg = SimpleNamespace(llm=SimpleNamespace(provider="codex", model="test"))
        parsed = sc.review_packet(cfg, packet, {}, lambda _: SimpleNamespace(complete=mock))
        assert parsed == decision
    choice = sc.OutlookAgenda(reason="盈利分歧", selection=dict(subject="A", question="改善能否维持", test=proposal))
    agenda = fx.step(lane, choice)
    validate(agenda, choice)
    assert agenda["release_survey"]["outlook"]["sectors"] == {"A": [1, 1, 0, 1, 1, 0], "B": [1, 0, 1, 1, 0, 0]}
    with pytest.raises(ValueError):
        sc.SurveyAgenda.model_validate(choice.model_dump())
    lane = fx.BotDiscovery(lane.service, lane.bot_id, lane.plan)
    choice = sc.OutlookMembers(reason="经营证据", selection=dict(subject=fx.CODE, question="能否兑现"))
    packet = fx.step(lane, choice)
    validate(packet, choice)
    first = str(fx.DAYS[0])
    assert packet["release_survey"]["outlook"]["issuers"] == {fx.CODE: [PERIOD, first, first, 25, 62.5, -3, None]}
    calculation, = packet["calculations"]
    assert calculation["eligible"] == 1 and calculation["unknown_filter"] == 5
    assert calculation["centers"]["guidance_peer_return"] == -3
    packet = fx.step(lane, fx.peer_final(fx.CODE))
    base = json.loads(packet["disclosures"][f"{fx.DAYS[1]}/{fx.CODE}"]["text"])
    assert base["当日公告数量"] == 0 and base["待核预告"]["previous"] == 80
    choice = sc.OutlookPriority(selection=None, preference="stop", outside_board="B", decision_test="重复",
                                reason="没有不同的解释", alternative_question="预告是否过度悲观")
    outside = fx.step(lane, choice)
    validate(outside, choice)
    assert list(outside["release_survey"]["outlook"]["sectors"]) == ["B"]
    gate = fx.step(lane, sc.marginal.Reopen(decision="stop", reason="依据不足"))
    assert list(gate["release_survey"]["outlook"]["sectors"]) == ["B"]
    study, = reader.inbox(lane.service, lane.bot_id)["items"]
    assert not study["review"] and study["market"]["outlook"] == base["待核预告"]
    lane = fx.BotDiscovery(lane.service, lane.bot_id, lane.plan)
    for i, state in [(2, "pending"), (3, "scored")]:
        assert fx.advance(lane, i)
        view = fx.step(lane, fx.STOP)["release_survey"]
        assert "outlook" not in view
        cohort, = view["prior"]["pending_guidance/True"].values()
        assert cohort["states"] == {state: 1}
        assert ("median_excess_pp" in cohort) == (i == 3)


@pytest.mark.parametrize("stock,peers,relation,excess", [
    (3.683385579937304, -3.46215780998389, "ahead", 7.15),
    (-3.0, -2.0, "behind", -1.), (0.0, 0.0, "level", 0.), (-1.0001, -1., "level", 0.),
    (0., -8., "ahead", 8.), (7., 9., "behind", -2.),
])
def test_signed_response_from_raw_returns_only(stock, peers, relation, excess):
    row = stable(inputs()).rows[CODE].model_copy(update=dict(price_pct=stock, peer_pct=peers))
    raw = row.document(compare=True)
    assert "peer_pct" not in raw and "price_pct" not in raw
    assert raw["relative"] == dict(direction=relation, excess_pp=excess)
    assert raw["issuer_return_pct"] == stock and raw["other_peers_median_return_pct"] == peers
    assert outlook.bound(raw, CODE, "保险", DAY) == row
    assert outlook.metrics(row.model_dump())[-1] == excess
    for damaged in [dict(relative=dict(raw["relative"], excess_pp=excess + 1)), dict(price_pct=stock),
                    dict(other_peers_median_return_pct=peers-1), dict(relative=dict(direction=relation, excess_pp=True))]:
        with pytest.raises(ValueError):
            outlook.bound(dict(raw, **damaged), CODE, "保险", DAY)


@pytest.mark.parametrize("comparison,valid", [
    ({"direction": "ahead", "excess_pp": 7.15}, True), ("unused", True), (None, False),
    ({"direction": "behind", "excess_pp": -3.46}, False), ({"direction": "ahead", "excess_pp": 7.14}, False),
    ({"direction": "behind", "excess_pp": 7.15}, False),
])
def test_terminal_judgment_uses_bound_direction_or_abstains(tmp_path, comparison, valid):
    def returns(data, pending):
        pending["rows"][fx.CODE].update(price_pct=3.683385579937304, peer_pct=-3.46215780998389)
    lane = prepared(tmp_path, returns, worker.PublicEvidencePlan)
    fx.advance(lane, 1)
    fx.step(lane, fx.pick("A"))
    fx.step(lane, sc.MemberStudy(selection=dict(subject=fx.CODE, question="落后或领先"), reason="验证"))
    final = sc.RelativeStudy(**fx.peer_final(fx.CODE).model_dump(), peer_comparison=comparison)
    packet = fx.step(lane, final, success=valid)
    assert packet["peer_comparison"] == dict(direction="ahead", excess_pp=7.15)
    def mock(messages, tools):
        assert not tools and "peer_comparison" in messages[0].content
        docs = json.loads(messages[1].content)["disclosures"]
        notice = json.loads(docs[f"{fx.DAYS[1]}/{fx.CODE}"]["text"])["待核预告"]
        assert notice["relative"] == packet["peer_comparison"] and "peer_pct" not in notice
        return ChatCompletion(provider="codex", model="test", content=final.model_dump_json())
    cfg = SimpleNamespace(llm=SimpleNamespace(provider="codex", model="test"))
    assert sc.review_packet(cfg, packet, {}, lambda _: SimpleNamespace(complete=mock)) == final
    s = fx.BotDiscovery(lane.service, lane.bot_id, lane.plan).snapshot()
    page = reader.inbox(lane.service, lane.bot_id)
    if not valid:
        assert s["events"][-1]["action"] == "invalid_peer_comparison"
        assert page["status"] == "incomplete" and page["items"] == []
        assert not s["frontier"]["forecasts"]
        return
    study, = page["items"]
    assert study["market"]["peer_response"] == dict(direction="ahead", excess_pp=7.15,
                                                      use="unused" if comparison == "unused" else "cited")
    event, = [e for e in s["events"] if e["action"] == "reviewed"]
    source = json.loads(s["docs"][event["result"]["screen"]["base"]]["text"])
    with pytest.raises(ValueError):
        reader._market_reading(source, dict(event["result"], peer_comparison=dict(direction="ahead", excess_pp=3.68)), {})
    assert not study["review"]


def test_unavailable_window_cannot_gain_a_comparison(tmp_path):
    def remove(data, panel):
        panel["rows"][fx.CODE].update(price_pct=None, peer_pct=None, gap="thin_peer_sample", peers=3)
    lane = prepared(tmp_path, remove, worker.PublicEvidencePlan)
    fx.advance(lane, 1)
    fx.step(lane, fx.pick("A"))
    fx.step(lane, sc.MemberStudy(selection=dict(subject=fx.CODE, question="核查价格"), reason="口径"))
    packet = fx.step(lane, fx.peer_final(fx.CODE))
    assert "peer_comparison" not in packet
    market = reader.inbox(lane.service, lane.bot_id)["items"][0]["market"]
    assert "peer_response" not in market and market["outlook"]["gap"] == "thin_peer_sample"
