"""Human review is a local consumer, independent from the model, trades and delivery."""
import argparse
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from trade_compass_agent.bots import cli
from trade_compass_agent.bots.discovery_review import Feedback, inbox, react
from trade_compass_agent.bots.models import CreateBot
from trade_compass_agent.bots.store import BotService, BotError
from trade_compass_agent.config import AppConfig
from trade_compass_agent.web import bots_api

from test_discovery_frontier import CODE, DAYS, advance, lane_at, peer_final, pick, sc, step


def start(root):
    lane = lane_at(root, sc.ExpectationPlan)
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(selection=dict(subject=CODE, question="核查折价"), reason="现金流"))
    step(lane, peer_final(CODE))
    return lane


def api(monkeypatch, svc):
    app = FastAPI()
    monkeypatch.setattr(bots_api, "service", lambda: svc)
    app.include_router(bots_api.router, prefix="/api")
    return TestClient(app)


def test_preview_roundtrip_restart_and_undo(tmp_path, monkeypatch, capsys):
    lane = start(tmp_path)
    svc, bot = lane.service, lane.bot_id
    config = AppConfig(data_dir=svc.data_dir, memory_dir=svc.memory_dir)
    original = lane.snapshot()
    assert svc.snapshot(bot, config=config)["has_discovery"]
    path = f"/api/bots/{bot}/discovery"
    client = api(monkeypatch, svc)
    data = client.get(path).json()
    assert data["active"] and data["day"] == str(DAYS[1])
    study, = data["items"]
    assert not study["review"] and study["expectation"]["variant"] == "成本"
    assert study["board"] == "A" and study["subject"] == CODE
    assert study["selection"] == dict(state="verified", industry_question="估值", industry_reason="独立反证",
                                      question="核查折价", reason="现金流", alternative=None)
    assert study["feedback"] == dict(revision=0, reaction=None)
    assert "audit" not in study and study["evidence"][0]["kind"] == "行情快照"
    def send(**kw):
        return client.post(path+"/feedback", json=req | kw)
    req = dict(study_id=study["id"], expected_revision=0, request_id="local-feedback", reaction="useful")
    assert send(reaction="buy").status_code == 422
    assert send(extra="change").status_code == 422
    assert send(expected_revision=False).status_code == 422
    response = send().json()
    assert response == send().json() == dict(study_id=study["id"], revision=1, reaction="useful")
    assert send(reaction="not_useful").json()["detail"]["code"] == "request_conflict"
    assert send(request_id="another-attempt").json()["detail"]["code"] == "revision_conflict"
    restarted = BotService(svc.data_dir, svc.memory_dir)
    assert inbox(restarted, bot)["items"][0]["feedback"] == dict(revision=1, reaction="useful")
    parser = argparse.ArgumentParser()
    cli.configure_parser(parser)
    monkeypatch.setattr(cli, "load_app_config", lambda: config)
    feedback = tmp_path/"undo.json"
    feedback.write_text(json.dumps(dict(req, expected_revision=1, request_id="clear-feedback", reaction="clear")))
    cli.run(parser.parse_args(["discovery-feedback", bot, str(feedback)]))
    assert json.loads(capsys.readouterr().out)["revision"] == 2
    cli.run(parser.parse_args(["discovery", bot, "--reviews"]))
    assert json.loads(capsys.readouterr().out) == client.get(path).json()
    assert client.get(path).json()["items"][0]["feedback"] == dict(revision=2, reaction="clear")
    assert send().json() == response
    assert lane.snapshot() == original and not svc.snapshot(bot, config=config)["messages"]
    with svc.connect() as db:
        assert db.execute("SELECT count(*) FROM bot_discovery_feedback").fetchone()[0] == 2
        assert not db.execute("SELECT 1 FROM job_runs").fetchone()


def test_absent_and_cross_owner_bot_scope(tmp_path):
    lane = start(tmp_path)
    svc, bot = lane.service, lane.bot_id
    other = svc.create(CreateBot(name="第二个", instructions="独立", request_id="different"))["id"]
    outsider = BotService(svc.data_dir, svc.memory_dir, owner_id="another")
    assert inbox(svc, other) == dict(status="not_started", active=False, day=None, items=[])
    f = Feedback(study_id=inbox(svc, bot)["items"][0]["id"], expected_revision=0,
                 request_id="owner-test", reaction="not_useful")
    for call in [lambda: inbox(outsider, bot), lambda: react(outsider, bot, f), lambda: react(svc, other, f)]:
        with pytest.raises(BotError) as exc:
            call()
        assert exc.value.code == "not_found"
    react(svc, bot, f)
    with pytest.raises(BotError):
        react(outsider, bot, f)


def test_pause_revoke_and_history_do_not_create_user_notifications(tmp_path):
    lane = start(tmp_path)
    svc, bot = lane.service, lane.bot_id
    study = inbox(svc, bot)["items"][0]
    for mode in ["paused", "revoked"]:
        with svc.connect(write=True) as db:
            lane._book(db).control(paused=mode == "paused", revoke=mode == "revoked")
        result = inbox(svc, bot)
        expected = dict(study, outcome=dict(state="revoked" if mode == "revoked" else "pending", sessions=20))
        assert result["status"] == mode and not result["active"] and result["items"] == [expected]
        with pytest.raises(BotError) as exc:
            react(svc, bot, Feedback(study_id=study["id"], expected_revision=0, request_id="no-write", reaction="useful"))
        assert exc.value.code == "disabled"


@pytest.mark.parametrize("damage", ["missing", "identity", "price", "json"])
def test_evidence_changes_block_feedback_and_never_become_empty_inbox(tmp_path, monkeypatch, damage):
    lane = start(tmp_path)
    svc, bot = lane.service, lane.bot_id
    original = inbox(svc, bot)["items"][0]
    with svc.connect(write=True) as db:
        s = json.loads(db.execute("SELECT data FROM bot_discovery_books WHERE bot_id=?", (bot,)).fetchone()[0])
        k = f"{DAYS[1]}/{CODE}"
        if damage == "missing":
            del s["docs"][k]
        else:
            value = json.loads(s["docs"][k]["text"])
            value["本日"]["CLOSE_PRICE" if damage == "price" else "SECUCODE"] = 5
            s["docs"][k]["text"] = json.dumps(value)
        db.execute("UPDATE bot_discovery_books SET data=? WHERE bot_id=?", ("{" if damage == "json" else json.dumps(s), bot))
    assert api(monkeypatch, svc).get(f"/api/bots/{bot}/discovery").status_code == 409
    with pytest.raises(BotError):
        react(svc, bot, Feedback(study_id=original["id"], request_id="bad-price", expected_revision=0, reaction="useful"))


def test_comparison_matures_in_place_and_preserves_feedback(tmp_path, monkeypatch):
    from test_discovery_frontier import STOP

    lane = lane_at(tmp_path, sc.SurveyPlan, observation_sessions=2)
    svc, bot = lane.service, lane.bot_id
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(reason="落后", selection=dict(subject=CODE, question="订单")))
    step(lane, peer_final(CODE))
    step(lane, sc.PriorityChoice(selection=None, preference="stop", outside_board="B", decision_test="现金差异",
                                 alternative_question="持续性", reason="依据不足"))
    step(lane, sc.marginal.Reopen(reason="暂无其他证据", decision="stop"))
    client = api(monkeypatch, svc)
    path = f"/api/bots/{bot}/discovery"
    first, = client.get(path).json()["items"]
    assert first["outcome"] == dict(state="pending", sessions=2)
    assert client.post(path+"/feedback", json=dict(study_id=first["id"], request_id="reaction-1",
                                                   expected_revision=0, reaction="useful")).status_code == 200
    advance(lane, 2)
    step(lane, STOP)
    assert client.get(path).json()["items"][0]["outcome"] == first["outcome"]
    advance(lane, 3)
    step(lane, STOP)
    latest, = client.get(path).json()["items"]
    assert latest["id"] == first["id"] and latest["feedback"]["reaction"] == "useful"
    assert latest["outcome"] == dict(state="scored", sessions=2, end=str(DAYS[3]), stock_pct=pytest.approx(10),
                                     median_pct=pytest.approx(4.04), peers=5, excess_pp=pytest.approx(5.96))
    restored = BotService(svc.data_dir, svc.memory_dir)
    assert inbox(restored, bot)["items"] == [latest]
    with restored.connect(write=True) as db:
        s = json.loads(db.execute("SELECT data FROM bot_discovery_books WHERE bot_id=?", (bot,)).fetchone()[0])
        s["frontier"]["forecasts"][0]["excess_pp"] += .1
        db.execute("UPDATE bot_discovery_books SET data=? WHERE bot_id=?", (json.dumps(s), bot))
    damaged, = client.get(path).json()["items"]
    assert damaged == dict(latest, outcome=dict(state="unverified"))


def watching(root, until, expiry):
    lane = lane_at(root, sc.PagedPlan, observation_sessions=2)
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(selection=dict(subject=CODE, question="核查折价"), reason="盈利"))
    fields = peer_final(CODE).model_dump()
    fields.update(action="next_observation", watch=dict(kind="close", operator="gte", threshold=11,
                                                        on_hit="再算估值", until=str(until), on_expiry=expiry))
    step(lane, sc.GapStudy(**fields))
    step(lane, sc.PriorityChoice(selection=None, preference="stop", outside_board="B", decision_test="现金差异",
                                 alternative_question="持续性", reason="依据不足"))
    step(lane, sc.marginal.Reopen(reason="暂无其他证据", decision="stop"))
    return lane


@pytest.mark.parametrize("event", ["hit", "expiry", "expire", "revoked"])
def test_wake_history_is_bound_to_the_original_condition(tmp_path, monkeypatch, event):
    from test_discovery_frontier import STOP

    lane = watching(tmp_path, DAYS[3] if event == "hit" else DAYS[2], "expire" if event == "expire" else "review")
    svc, bot = lane.service, lane.bot_id
    path = f"/api/bots/{bot}/discovery"
    client = api(monkeypatch, svc)
    original, = client.get(path).json()["items"]
    assert original["condition"]["state"] == "recorded" and not original["follow_up"]
    assert client.post(path+"/feedback", json=dict(study_id=original["id"], request_id="rated-earlier",
                                                   expected_revision=0, reaction="useful")).status_code == 200
    if event == "revoked":
        with svc.connect(write=True) as db:
            lane._book(db).control(revoke=True)
        assert client.get(path).json()["items"][0]["condition"]["state"] == "revoked"
        return
    advance(lane, 2)
    if event == "expire":
        item, = client.get(path).json()["items"]
        assert item["condition"]["state"] == "expired" and "next_id" not in item["condition"]
        return
    if event == "hit":
        step(lane, STOP)
        p = svc.data_dir/"discovery"/bot/f"{DAYS[3]}.json"
        data = json.loads(p.read_text())["data"]
        data["market"][CODE]["CLOSE_PRICE"] = 11
        p.write_text(json.dumps(dict(data=data, digest=sc._hash(data))))
        advance(lane, 3)
    day = DAYS[3] if event == "hit" else DAYS[2]
    pending, = client.get(path).json()["items"]
    condition = pending["condition"]
    assert condition["state"] == "ready" and condition["cause"] == event and condition["last"] == str(day)
    assert "next_id" not in condition
    fields = peer_final(CODE).model_dump()
    fields.update(evidence=[f"{day}/{CODE}"], reason="现金流没有变化", action="next_observation",
                  watch=dict(kind="new_report", on_hit="核算利润", until="2026-05-01", on_expiry="expire"))
    packet = step(lane, sc.GapStudy(**fields))
    assert packet["wake"]["cause"] == event
    restarted = BotService(svc.data_dir, svc.memory_dir)
    latest, prior = inbox(restarted, bot)["items"]
    assert prior["id"] == original["id"] and latest["id"] != prior["id"]
    assert prior["condition"] == dict(condition, state="settled", next_id=latest["id"])
    assert latest["previous"] == dict(id=prior["id"], day=prior["day"], cause=event)
    assert latest["selection"] is None and prior["previous"] is None
    assert prior["feedback"]["reaction"] == "useful" and latest["feedback"]["reaction"] is None
    assert latest["condition"]["kind"] == "new_report"
    assert latest["condition"]["state"] == ("window_ended" if event == "hit" else "recorded")
    assert latest["condition"]["covered_until"] == str(DAYS[3])
    if event == "hit":
        assert latest["outcome"] == dict(state="expired", sessions=2)
    with restarted.connect(write=True) as db:
        s = json.loads(db.execute("SELECT data FROM bot_discovery_books WHERE bot_id=?", (bot,)).fetchone()[0])
        s["research_outcomes"][-1]["wake"]["observations"][-1]["digest"] = "bad"
        db.execute("UPDATE bot_discovery_books SET data=? WHERE bot_id=?", (json.dumps(s), bot))
    one, two = client.get(path).json()["items"]
    assert one == dict(latest, previous=None) and two == dict(prior, condition=dict(state="unverified"))


def test_selection_follows_the_actual_choice_not_the_latest_board_or_same_symbol(tmp_path, monkeypatch):
    lane = start(tmp_path)
    svc, bot = lane.service, lane.bot_id
    path = f"/api/bots/{bot}/discovery"
    client = api(monkeypatch, svc)
    first, = client.get(path).json()["items"]
    other = "000001.SZ"
    step(lane, sc.PriorityChoice(selection=dict(subject=other, question="回款与存货能否对上"),
                                  reason="现金流变化与前一家相反", preference="deepen", outside_board="B",
                                  alternative_question="运价何时回落", decision_test="回款未改善则放弃"))
    step(lane, peer_final(other))
    two, one = client.get(path).json()["items"]
    assert one == first and one["selection"]["alternative"] is None
    assert two["selection"]["question"] == "回款与存货能否对上"
    assert two["selection"]["alternative"] == dict(board="B", question="运价何时回落", test="回款未改善则放弃")
    assert two["selection"]["reason"] != two["reason"]
    state = lane.snapshot()
    pick_event, = [e for e in state["events"] if e["action"] == "screened"
                   and (e["result"].get("selection") or {}).get("subject") == other]
    pick_event["result"]["outside_board"] = "A"
    with svc.connect(write=True) as db:
        db.execute("UPDATE bot_discovery_books SET data=? WHERE bot_id=?", (json.dumps(state), bot))
    bad, original = client.get(path).json()["items"]
    assert bad == dict(two, selection=dict(state="unverified")) and original == first


def test_rearm_report_after_wake_and_reject_an_older_revision(tmp_path, monkeypatch):
    from datetime import date
    import test_discovery_frontier as fixture
    from trade_compass_agent.evaluation.discovery_bot import BotDiscovery

    days = [*DAYS, date(2026, 1, 9), date(2026, 1, 12)]
    monkeypatch.setattr(fixture, "DAYS", days)
    lane = lane_at(tmp_path, sc.PagedPlan)
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(selection=dict(subject=CODE, question="利润何时更新"), reason="盈利"))
    svc, bot = lane.service, lane.bot_id

    def wait(day):
        fields = peer_final(CODE).model_dump()
        fields.update(evidence=[f"{day}/{CODE}"], action="next_observation",
                      watch=dict(kind="new_report", on_hit="核实经营增量", until="2026-05-01", on_expiry="expire"))
        return step(lane, sc.GapStudy(**fields))

    def check(i, period, stamp, updated=None):
        p = svc.data_dir/"discovery"/bot/f"{days[i]}.json"
        data = json.loads(p.read_text())["data"]
        row = dict(SECUCODE=CODE, REPORTDATE=period, NOTICE_DATE=stamp, UPDATE_DATE=updated or stamp, EITIME=stamp)
        data["tracking"] = {CODE: dict(rows=[row], missing=[])}
        p.write_text(json.dumps(dict(data=data, digest=sc._hash(data))))
        advance(lane, i)

    first_packet = wait(days[1])
    assert first_packet["report_watch_period"] == "2025-09-30"
    assert first_packet["observation_through"] == str(days[-1])
    step(lane, sc.PriorityChoice(selection=None, preference="stop", outside_board="B", decision_test="同行盈利",
                                 alternative_question="成本变化", reason="暂无增量"))
    step(lane, sc.marginal.Reopen(reason="暂无其他证据", decision="stop"))
    check(2, "2025-12-31", "2026-01-05")
    step(lane, fixture.STOP)
    check(3, "2025-12-31", "2026-01-07")
    assert wait(days[3])["report_watch_period"] == "2025-12-31"
    step(lane, fixture.STOP)
    lane = BotDiscovery(BotService(svc.data_dir, svc.memory_dir), bot, lane.plan)
    check(4, "2025-12-31", "2026-01-07")
    step(lane, fixture.STOP)
    check(5, "2025-12-31", "2026-01-07", "2026-01-09")
    step(lane, fixture.STOP)
    latest, first = inbox(svc, bot)["items"]
    assert latest["condition"]["report_after"] == "2025-12-31"
    assert latest["condition"]["last"] == str(days[5]) and latest["condition"]["state"] == "window_ended"
    from trade_compass_agent.bots.discovery import history
    ended = history(svc, bot)
    assert ended["watches"][0]["state"] == "window_ended"
    assert ended["watches"][0]["covered_until"] == ended["observation_through"] == str(days[5])
    assert first["condition"]["next_id"] == latest["id"] and first["condition"]["cause"] == "hit"
    assert not lane.snapshot()["topics"]["new/"+CODE]["pending"]


@pytest.mark.parametrize(("case", "outcome", "incomplete"), [
    ("prior_revision", "unchanged", 0),
    ("unavailable_newer", "report_gap", 1),
    ("new_report", "hit", 0),
    ("old_receipt", "report_gap", 1),
])
def test_only_missing_new_periods_affect_new_report_checks(tmp_path, monkeypatch, case, outcome, incomplete):
    from trade_compass_agent.evaluation import discovery_online, discovery_tracking

    lane = lane_at(tmp_path, sc.PagedPlan)
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(selection=dict(subject=CODE, question="盈利是否持续"), reason="核实现金回收"))
    fields = peer_final(CODE).model_dump()
    fields.update(action="next_observation",
                  watch=dict(kind="new_report", on_hit="核对下一期", until=str(DAYS[3]), on_expiry="review"))
    step(lane, sc.GapStudy(**fields))
    step(lane, sc.PriorityChoice(selection=None, preference="stop", outside_board="B", decision_test="同行盈利",
                                 alternative_question="成本变化", reason="暂无增量"))
    step(lane, sc.marginal.Reopen(reason="暂无其他证据", decision="stop"))

    def row(period, issued, update):
        return dict(SECUCODE=CODE, REPORTDATE=period, UPDATE_DATE=update, NOTICE_DATE=issued, EITIME=issued)

    rows = [row("2025-09-30", "2025-10-20", "2025-10-20"), row("2025-06-30", "2025-08-01", "2026-02-01")]
    svc, bot = lane.service, lane.bot_id
    p = svc.data_dir/"discovery"/bot/f"{DAYS[2]}.json"
    data = json.loads(p.read_text())["data"]
    data["tracking"] = {CODE: dict(rows=rows[:1], missing=[])}
    p.write_text(json.dumps(dict(data=data, digest=sc._hash(data))))
    advance(lane, 2)
    step(lane, sc.Agenda(reason="等待报告", selection=None))
    if case in ("new_report", "unavailable_newer"):
        rows.insert(0, row("2025-12-31", "2026-01-07", "2026-01-09" if case == "unavailable_newer" else "2026-01-07"))
    p = p.parent/f"{DAYS[3]}.json"
    data = json.loads(p.read_text())["data"]
    monkeypatch.setattr(discovery_online, "_load", lambda *args: rows)
    if case == "old_receipt":
        data["tracking"] = {CODE: discovery_online.summarize(rows, CODE, DAYS[3], "financials", {}, before_close=True)}
    else:
        discovery_tracking.supplement(lane.snapshot(), data)
    p.write_text(json.dumps(dict(data=data, digest=sc._hash(data))))
    advance(lane, 3)
    saved = lane.snapshot()
    watch = saved["topics"]["new/"+CODE]["watch"]
    assert watch["observations"][-1]["outcome"] == outcome
    svc = BotService(svc.data_dir, svc.memory_dir)
    item, = api(monkeypatch, svc).get(f"/api/bots/{bot}/discovery").json()["items"]
    assert item["condition"]["incomplete"] == incomplete
    assert item["condition"]["cause"] == ("hit" if outcome == "hit" else "expiry")
    if case != "old_receipt":
        source = json.loads(saved["docs"][f"{DAYS[3]}/{CODE}"]["text"])["跟踪"]
        assert source["history_missing"] == ["2025-06-30"]
        assert source["missing"] == (["2025-12-31"] if case == "unavailable_newer" else [])


def test_new_report_anchor_must_come_from_the_same_observation(tmp_path, monkeypatch):
    from test_discovery_frontier import marginal_study

    lane = lane_at(tmp_path, sc.PagedPlan)
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(selection=dict(subject=CODE, question="现金"), reason="预期差"))
    base = f"{DAYS[1]}/{CODE}"
    fields = marginal_study(action="fetch", tool="financials", evidence=[base],
                            additional=[dict(tool="price_path", question="核对最近报价")],
                            needs=dict(financials=dict(field="PARENT_NETPROFIT", decision="核实改善"),
                                       price_path=dict(field="price_response", decision="观察价格变化"))).model_dump()
    step(lane, sc.GapStudy(**fields))
    stamp = "2026-01-05"
    def records(code, day, kind):
        if kind == "priced_path":
            return [dict(SECUCODE=code, TRADE_DATE=str(day), PE_TTM=8, CLOSE_PRICE=10, CHANGE_RATE=2, TOTAL_SHARES=100)]
        return [dict(SECUCODE=code, REPORTDATE="2025-12-31", NOTICE_DATE=stamp, UPDATE_DATE=stamp, EITIME=stamp,
                     PARENT_NETPROFIT=500)]
    monkeypatch.setattr(sc.online, "_load", records)
    assert sc.online.fulfill(lane)
    fields = peer_final(CODE).model_dump()
    scoped = base+"/online/financials"
    fields.update(evidence=[base, base+"/online/price_path"], action="next_observation",
                  watch=dict(kind="new_report", on_hit="复核增长", until="2026-05-01", on_expiry="expire"))
    packet = step(lane, sc.GapStudy(**fields))
    assert packet["report_watch_period"] == "2025-12-31"
    state = lane.snapshot()
    w = state["topics"]["new/"+CODE]["watch"]
    assert w["report_source_id"] == scoped and w["report_source_hash"] == sc._hash(state["docs"][scoped])
    item, = inbox(lane.service, lane.bot_id)["items"]
    assert item["condition"]["report_after"] == "2025-12-31"
    with lane.service.connect(write=True) as db:
        with lane._book(db)._transaction() as state:
            state["docs"][scoped]["subject"] = "000001.SZ"
    assert inbox(lane.service, lane.bot_id)["items"][0]["condition"] == {"state": "unverified"}


def test_independent_pause_restart_resume_and_stale_request(tmp_path, monkeypatch, capsys):
    lane = start(tmp_path)
    svc, bot = lane.service, lane.bot_id
    path = f"/api/bots/{bot}/discovery"
    client = api(monkeypatch, svc)
    before = lane.snapshot()
    original = client.get(path).json()
    assert original["control"] == dict(revision=0, available="pause", busy=False)
    req = dict(action="pause", expected_revision=0, request_id="pause-only-research")
    assert client.post(path+"/control", json=req).json() == dict(paused=True, revision=1)
    fresh = BotService(svc.data_dir, svc.memory_dir)
    paused = inbox(fresh, bot)
    assert paused["status"] == "paused" and not paused["active"]
    assert paused["control"]["available"] == "resume"
    assert [i["id"] for i in paused["items"]] == [i["id"] for i in original["items"]]
    with svc.connect(write=True) as db:
        book = lane._book(db)
        assert book.claim() is None
        book.control(paused=False)
        assert book.snapshot()["paused"]
    assert client.post(path+"/control", json=dict(req, request_id="old-request")).status_code == 409
    parser = argparse.ArgumentParser()
    cli.configure_parser(parser)
    config = AppConfig(data_dir=svc.data_dir, memory_dir=svc.memory_dir)
    monkeypatch.setattr(cli, "load_app_config", lambda: config)
    f = tmp_path/"resume.json"
    f.write_text(json.dumps(dict(action="resume", expected_revision=1, request_id="resume-only-research")))
    cli.run(parser.parse_args(["discovery-control", bot, str(f)]))
    assert json.loads(capsys.readouterr().out) == dict(paused=False, revision=2)
    assert client.post(path+"/control", json=req).json()["revision"] == 1
    assert lane.snapshot() == dict(before, owner_paused=False, control_revision=2)
    assert client.get(path).json()["items"] == original["items"]


def test_active_claim_and_supervisor_pause_cannot_be_overridden(tmp_path, monkeypatch):
    lane = lane_at(tmp_path, sc.ExpectationPlan)
    advance(lane, 1)
    svc = lane.service
    client = api(monkeypatch, svc)
    path = f"/api/bots/{lane.bot_id}/discovery/control"
    with svc.connect(write=True) as db:
        token, _ = lane._book(db).claim()
    req = dict(action="pause", expected_revision=0, request_id="cannot-interrupt")
    assert client.post(path, json=req).json()["detail"]["code"] == "research_busy"
    assert lane.snapshot()["lease"]["token"] == token
    with svc.connect(write=True) as db:
        lane._book(db).control(paused=True)
    assert client.post(path, json=dict(req, action="resume")).status_code == 409
    assert lane.snapshot()["paused"]


def test_pause_does_not_cancel_an_explicit_worker_or_registered_responsibility(tmp_path, monkeypatch):
    from trade_compass_agent.bots.models import Action, MessageInput, ResolveAttentionInput
    lane = start(tmp_path)
    svc, bot = lane.service, lane.bot_id
    svc.send(bot, MessageInput(request_id="existing-duty", content="笔记变化时复查"))
    svc.finish(svc.claim("coordinate"), Action(kind="create_responsibility", responsibility={
        "objective": "复查最新笔记", "trigger": {"kind": "source_changed"}}))
    card, = [r for r in svc.snapshot(bot)["attentions"] if r["kind"] == "responsibility"]
    svc.resolve(bot, card["id"], ResolveAttentionInput(
        request_id="accept-duty", expected_revision=card["revision"], decision="approve"), actor="web")
    svc.send(bot, MessageInput(request_id="explicit-work", content="研究这份笔记"))
    svc.finish(svc.claim("coordinate"), Action(
        kind="start_work", text="开始研究笔记", title="笔记研究", objective="核对样本"))
    job = svc.claim("work")
    work_id = svc.snapshot(bot)["work"][0]["id"]
    duties = svc.snapshot(bot)["responsibilities"]
    assert duties
    client = api(monkeypatch, svc)
    path = f"/api/bots/{bot}/discovery/control"
    assert client.post(path, json=dict(action="pause", expected_revision=0, request_id="pause-only")).is_success
    svc.finish(job, Action(kind="ask_user", text="还缺少窗口", question="选择哪个时间窗口？", choices=["20 日", "60 日"]))
    fresh = BotService(svc.data_dir, svc.memory_dir)
    view = fresh.snapshot(bot)
    assert view["responsibilities"] == duties
    assert view["work"][0]["state"] == "waiting_input" and view["work"][0]["id"] == work_id
    assert inbox(fresh, bot)["status"] == "paused"
