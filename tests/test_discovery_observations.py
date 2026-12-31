"""A day's review triggers belong to the observed close, even if research never finishes."""
from threading import Event
from types import SimpleNamespace
import json

import pytest

from test_discovery_claims import CODE, OBSERVED, command, filing, note, run_day
from test_discovery_resident import at
from test_discovery_settings import change, client
from test_discovery_worker import public_feed, setup
from trade_compass_agent.bots import discovery as worker, discovery_settings as daily
from trade_compass_agent.bots.discovery_resident import Resident
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.llm.providers import ChatCompletion


def managed(tmp_path, patch, *items):
    svc, cfg, args = setup(tmp_path)
    bot = args.bot_id
    at(patch, args.start)
    daily.configure(svc, cfg, bot, change())
    if items:
        calls, _, _ = run_day(svc, cfg, args, patch, OBSERVED, args.start, items)
        assert calls == ["staged"] * len(items)
    patch.setattr(worker.shadow, "capture", public_feed)
    patch.setattr(worker.shadow, "_report", lambda *a, **kw: {})
    return cfg, args, client(patch, cfg)


def prepare(cfg, args, patch, day, revision=1):
    at(patch, day)
    svc = BotService(cfg.data_dir, cfg.memory_dir)
    observer = Resident(svc, cfg, None, Event(), managed=(args.bot_id, revision))
    assert observer.prepare()["stage"] == "pending"
    return observer.lane


def execute(lane, cfg, act=None, *, failed=False):
    calls = []

    def run(messages, *, execute_tool, max_calls, timeout, **kwargs):
        assert timeout is max_calls is None
        calls.append(1)
        command(execute_tool, "read_snapshot", key="*")
        if act:
            act(execute_tool)
        return ChatCompletion(provider="codex", model="test", content="" if failed else "按本日可用材料记录。")

    lane.factory = lambda _: SimpleNamespace(run_agent=run)
    claim = lane.service.claim("work", config=cfg, discovery=lane)
    assert claim and not claim["deadline"]
    lane.execute(lane.service, claim, cfg)
    assert calls == [1]


def priced(**kwargs):
    return note(action="watch", revisit=None, source=None, above=12, **kwargs)


def change_price(patch, date, *, gap=False):
    def quotes(day, period, **kw):
        data = public_feed(day, period, **kw)
        if day == date:
            data["market"][CODE]["CLOSE_PRICE"] = 12
            if gap:
                data["market"][CODE]["price_gap"] = "suspended"
        return data

    patch.setattr(worker.shadow, "capture", quotes)


def observed(web, bot):
    res = web.get(f"/bots/{bot}/discovery")
    assert res.status_code == 200
    return res.json()["native_reviews"]


def test_pending_matches_are_visible_before_claim_only_once(tmp_path, monkeypatch):
    cfg, args, web = managed(tmp_path, monkeypatch, priced())
    change_price(monkeypatch, args.end)
    original = observed(web, args.bot_id)[0]
    for _ in range(2):
        lane = prepare(cfg, args, monkeypatch, args.end)
        state = worker.history(lane.service, args.bot_id)
        assert state["calls"] == 1 and state["status"] == "pending"
        study, = observed(web, args.bot_id)
        assert study == state["native_reviews"][0] and study["id"] == original["id"]
        decision, = study["decisions"]
        assert decision["pending_review"] == dict(since=str(args.end), last=str(args.end),
                                                   observations=1, reasons=["above"])
    execute(lane, cfg)
    latest, first = observed(web, args.bot_id)
    assert first["decisions"][0]["pending_review"]["observations"] == 1
    assert latest["due_reviews"][0]["reasons"] == ["above"]


@pytest.mark.parametrize("route", ["queued", "abandoned", "suspended", "reviewed"])
def test_short_lived_price_hit_survives_a_missing_report(tmp_path, monkeypatch, route):
    later = note(finding="项目交付进度待核对", hypothesis="工程进度", action="watch",
                 source=None, revisit="2026-03-31")
    cfg, args, web = managed(tmp_path, monkeypatch, priced(), later)
    bot = args.bot_id
    change_price(monkeypatch, args.end, gap=route == "suspended")
    lane = prepare(cfg, args, monkeypatch, args.end)
    if route == "abandoned":
        execute(lane, cfg, failed=True)
        recovery = daily.view(lane.service, cfg, bot)["recovery"]
        daily.recover(lane.service, cfg, bot, daily.Recovery(request_id="end-interrupted",
                      expected_revision=1, observation=recovery["observation"], action="end"))
    if route == "reviewed":
        execute(lane, cfg)
    old = observed(web, bot)[-1]
    day = worker.next_trading_day(args.end)
    lane = prepare(cfg, args, monkeypatch, day)
    due, waiting, staged = [], [], []

    def act(use):
        due.extend(command(use, "check_followups", subject="*", view="due")["prior"])
        waiting.extend(command(use, "check_followups", subject="*", view="waiting")["prior"])
        if due:
            close = dict(subject=CODE, case_id=due[0]["case_id"], parent=str(args.start), action="close",
                         finding="收盘触及后已回落。", method="比较两日收盘。", invalidate="再次上涨")
            staged.append(command(use, "record_review", note=json.dumps(close))["status"])

    execute(lane, cfg, act)
    records = worker.history(lane.service, bot)
    assert records["unreviewed"] == ([str(args.end)] if route in {"queued", "suspended"} else [])
    assert records["calls"] == (3 if route in {"reviewed", "abandoned"} else 2)
    assert records["native_reviews"] == observed(web, bot)
    assert records["native_reviews"][-1]["id"] == old["id"]
    if route == "suspended":
        assert not due and len(waiting) == 2 and not staged
    else:
        assert [r["hypothesis"] for r in waiting] == [later["hypothesis"]]
        hit, = due
        assert hit["close"] == 10 and hit["due"] == ["unresolved"]
        assert hit["pending_review"] == dict(since=str(args.end), last=str(args.end),
                                             observations=1, reasons=["above"])
        assert hit["case_id"] == old["decisions"][0]["case_id"]
        assert staged == ["staged"]
        assert records["native_reviews"][0]["decisions"][0]["action"] == "close"
        assert records["native_reviews"][0]["due_reviews"][0]["reasons"] == ["unresolved"]
    assert all("pending_review" not in n for entry in records["native_reviews"] for n in entry["decisions"])
    assert not lane.service.snapshot(bot, config=cfg)["messages"]


@pytest.mark.parametrize("intervention", ["pause", "takeover", "disable"])
def test_owner_can_stop_tracking_during_capture(tmp_path, monkeypatch, intervention):
    other = priced(finding="订单履行需核实", hypothesis="交货进度")
    cfg, args, web = managed(tmp_path, monkeypatch, priced(), other)
    bid = args.bot_id
    service = BotService(cfg.data_dir, cfg.memory_dir)
    first, second = observed(web, bid)[0]["decisions"]

    def quotes(day, period, **kw):
        assert day == args.end
        if intervention == "disable":
            daily.configure(service, cfg, bid, change(version=1, enabled=False))
        else:
            response = web.post(f"/bots/{bid}/discovery/control", json=dict(
                request_id="while-collecting", action=intervention, study_id=first["id"], expected_revision=0))
            assert response.status_code == 200
        data = public_feed(day, period, **kw)
        data["market"][CODE]["CLOSE_PRICE"] = 13
        return data

    monkeypatch.setattr(worker.shadow, "capture", quotes)
    at(monkeypatch, args.end)
    observer = Resident(service, cfg, None, Event(), managed=(bid, 1))
    stage = observer.prepare()["stage"]
    original, remaining = observed(web, bid)[0]["decisions"]
    assert original["id"] == first["id"] and "pending_review" not in original
    if intervention == "disable":
        assert stage == "inactive" and "pending_review" not in remaining
    else:
        assert stage == "pending" and remaining["pending_review"]["reasons"] == ["above"]
        due = []
        execute(observer.lane, cfg, lambda use: due.extend(command(
            use, "check_followups", subject="*", view="due")["prior"]))
        assert [n["case_id"] for n in due] == [second["case_id"]]
        assert "pending_review" not in observed(web, bid)[-1]["decisions"][0]


def test_different_ledger_during_capture_drops_private_scope_and_recovers(tmp_path, monkeypatch):
    from test_discovery_portfolio import write_ledger

    svc, cfg, args = setup(tmp_path)
    bot = args.bot_id
    at(monkeypatch, args.start)
    write_ledger(cfg.data_dir, "000001")
    daily.configure(svc, cfg, bot, change(account_id="scope1", share_position_symbols=True,
                                         ledger=daily.accounts(svc, bot)["ledger"]))
    statuses, _, _ = run_day(svc, cfg, args, monkeypatch, OBSERVED, args.start, [priced()])
    assert statuses == ["staged"]
    web = client(monkeypatch, cfg)

    def quotes(day, period, **kw):
        assert day == args.end
        data = public_feed(day, period, **kw)
        data["market"][CODE]["CLOSE_PRICE"] = 13
        write_ledger(cfg.data_dir, "000001", "000002")
        return data

    at(monkeypatch, args.end)
    observer = Resident(svc, cfg, None, Event(), managed=(bot, 1))
    monkeypatch.setattr(worker.shadow, "capture", quotes)
    monkeypatch.setattr(worker.shadow, "_report", lambda *a, **kw: {})
    assert observer.prepare()["stage"] == "inactive"
    old, = observed(web, bot)[0]["decisions"]
    assert old["tracking_blocked"] == "scope" and "pending_review" not in old
    assert observer.prepare()["stage"] == "pending"
    assert observer.args.research_account is None
    prior = []
    execute(observer.lane, cfg, lambda use: prior.extend(command(use, "check_followups", subject="*", view="due")["prior"]))
    assert not prior and "pending_review" not in observed(web, bot)[-1]["decisions"][0]


def test_history_reuses_only_the_result_for_identical_facts(tmp_path, monkeypatch):
    from trade_compass_agent.bots import discovery_book
    from trade_compass_agent.evaluation import discovery_claims as claims

    cfg, args, web = managed(tmp_path, monkeypatch, note())
    service = BotService(cfg.data_dir, cfg.memory_dir)
    bot = args.bot_id
    study, = observed(web, bot)
    decision, = study["decisions"]
    assert "claim_issue" not in decision and decision["evidence"]["status"] == "observed"
    original = claims.conflict
    calls = []

    def check(note, proof):
        calls.append(note["finding"])
        return original(note, proof)

    monkeypatch.setattr(claims, "conflict", check)
    assert observed(web, bot) == [study]
    assert not calls
    response = web.post(f"/bots/{bot}/discovery/feedback", json=dict(
        request_id="update-feedback", study_id=study["id"], expected_revision=0, reaction="useful"))
    assert response.status_code == 200 and observed(web, bot)[0]["feedback"]["reaction"] == "useful"
    assert not calls

    def amend(edit):
        # Same event position, including same-size changes. Restore/import and
        # corruption must never inherit checks or reactions for another original.
        with service.connect(write=True) as db:
            state = discovery_book.load(db, bot)
            result, = [e["result"] for e in state["events"] if e["action"] == "native_report"]
            entry, = [e for e in result["actions"] if e["tool"] == "research_data"]
            edit(result["decisions"][0], entry)
            discovery_book.update(db, bot, state)
        row, = observed(web, bot)
        assert row == worker.history(service, bot)["native_reviews"][0]
        assert row["id"] != study["id"] and row["feedback"]["reaction"] is None
        return row["decisions"][0]

    changed = amend(lambda n, _: n.update(finding=n["finding"].replace("260", "360")))
    assert changed["claim_issue"] == "conflict" and len(calls) == 1

    def revised(n, entry):
        entry["receipt"] = filing(OBSERVED.replace("260", "360"), n["day"])
        n["basis"] = entry["receipt"]["result"]["sha256"]

    fresh = amend(revised)
    assert "claim_issue" not in fresh and fresh["evidence"]["excerpt"].startswith("本期预收货款 360")
    assert len(calls) == 2
    lost = amend(lambda _, e: e["receipt"]["result"].update(excerpt=OBSERVED))
    assert lost["evidence"] == {"status": "unavailable"} and "claim_issue" not in lost


def test_daily_uses_the_open_market_and_one_observation_per_hypothesis(tmp_path, monkeypatch):
    from trade_compass_agent.evaluation import (
        discovery_competition, discovery_gap, discovery_sectors, discovery_survey,
    )

    def legacy(*a, **kw):
        pytest.fail("daily research should not invoke legacy selection or allocation")

    for module, name in ((discovery_gap, "contrast"), (discovery_sectors, "verified"),
                         (discovery_survey, "advance"), (discovery_competition, "context")):
        monkeypatch.setattr(module, name, legacy)
    cfg, args, web = managed(tmp_path, monkeypatch, note(
        action="watch", source=None, above=12, revisit="2026-01-07"))

    def quotes(day, period, **kw):
        data = public_feed(day, period, **kw)
        data["market"][CODE]["CLOSE_PRICE"] = 12
        data["finance"][CODE] = dict(SECUCODE=CODE, REPORTDATE=str(period), YSTZ=3, SJLTZ=2,
                                     NOTICE_DATE=str(day), UPDATE_DATE=str(day))
        data["notices"]["AN202601070000000001"] = dict(
            codes=[dict(stock_code=CODE[:6])], eiTime=str(day)+" 16:00:00", title="交付更新")
        return data

    monkeypatch.setattr(worker.shadow, "capture", quotes)
    lane = prepare(cfg, args, monkeypatch, args.end)
    bot = args.bot_id
    assert str(args.end) == "2026-01-07"
    reasons = ["announcement", "financials", "date", "above"]
    expected = dict(since=str(args.end), last=str(args.end), reasons=reasons, observations=1)
    assert observed(web, bot)[0]["decisions"][0]["pending_review"] == expected
    due = []
    execute(lane, cfg, lambda use: due.extend(command(use, "check_followups", subject="*", view="due")["prior"]))
    assert len(due) == 1 and due[0]["due"] == reasons
    latest, original = observed(web, bot)
    assert latest["due_reviews"][0]["reasons"] == reasons
    assert original["decisions"][0]["pending_review"] == expected


def test_restart_rotates_only_after_committed_claims(tmp_path, monkeypatch):
    from test_discovery_settings import mock_research
    from trade_compass_agent.bots.models import CreateBot
    from trade_compass_agent.bots.runtime import BotSupervisor

    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    calls = mock_research(monkeypatch)
    bots = sorted([args.bot_id, *(svc.create(CreateBot(name=f"观察{i}", instructions="独立复查公开材料",
                   request_id=f"create-bot-{i}"))["id"] for i in (1, 2))])
    for bot in bots:
        daily.configure(svc, cfg, bot, change())
    day = args.start
    claimed = []
    for turn in range(2 * len(bots)):
        at(monkeypatch, day)
        # Simulate a restart after collecting but before any claim, then a
        # single available slot for the day. Only a real claim moves the turn.
        for start in (False, True):
            sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
            try:
                sup.tick()
                for resident in sup.residents.values():
                    resident.future.result(timeout=10)
                if start:
                    sup.tick()
                    (future, claim), = sup.active.values()
                    claimed.append(claim["bot"]["id"])
                    assert claim["packet"]["day"] == str(day)
                    future.result(timeout=10)
            finally:
                sup.stop()
        day = worker.next_trading_day(day)
    assert len(calls) == len(claimed) == 6 and claimed == bots * 2
    for bot in bots:
        history = worker.history(svc, bot)
        assert history["calls"] == 2 and history["native_reviews"][0]["day"] > history["native_reviews"][1]["day"]


def test_pause_during_calendar_extension_does_not_block_other_cases(tmp_path, monkeypatch):
    other = priced(finding="交货变化", hypothesis="实际交付")
    cfg, args, web = managed(tmp_path, monkeypatch, priced(), other)
    bot = args.bot_id
    first, second = observed(web, bot)[0]["decisions"]
    day = worker.next_trading_day(args.end)
    at(monkeypatch, day)
    change_price(monkeypatch, day)
    original = worker._next_period
    paused = False

    def rollover(*a, **kw):
        nonlocal paused
        if not paused:
            reply = web.post(f"/bots/{bot}/discovery/control", json=dict(request_id="pause-in-rollover",
                             action="pause", study_id=first["id"], expected_revision=0))
            assert reply.status_code == 200
            paused = True
        return original(*a, **kw)

    monkeypatch.setattr(worker, "_next_period", rollover)
    svc = BotService(cfg.data_dir, cfg.memory_dir)
    observer = Resident(svc, cfg, None, Event(), managed=(bot, 1))
    assert observer.prepare()["stage"] == "inactive"
    assert observer.prepare()["stage"] == "pending"
    old, active = observed(web, bot)[0]["decisions"]
    assert old["control"]["state"] == "paused" and "pending_review" not in old
    assert active["id"] == second["id"] and active["pending_review"]["since"] == str(day)
