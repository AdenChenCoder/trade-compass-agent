"""The daily research owner must enforce the grant at each handoff and preserve recoverable failures."""
import json
import time
from types import SimpleNamespace

import pytest

from test_discovery_portfolio import write_ledger
from test_discovery_resident import at
from test_discovery_settings import change, cycle, mock_research
from test_discovery_worker import public_feed, setup
from trade_compass_agent.bots import discovery as worker, discovery_settings as daily
from trade_compass_agent.bots.runtime import BotSupervisor
from trade_compass_agent.evaluation import discovery_sources


def record(execute, **note):
    call = SimpleNamespace(name="record_review", arguments=json.dumps({"note": json.dumps(note)}))
    return json.loads(execute(call))["status"]


def _started(tmp_path, monkeypatch):
    from threading import Event
    from trade_compass_agent.bots.discovery_resident import Resident

    service, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    mock_research(monkeypatch)
    bot = args.bot_id
    daily.configure(service, cfg, bot, change())
    resident = Resident(service, cfg, None, Event(), managed=(bot, 1))
    assert resident.prepare()["stage"] == "pending"
    lane = resident.lane
    claim = service.claim("work", config=cfg, discovery=lane)
    with service.connect(write=True) as db:
        assert lane._book(db).start(claim["review_token"])
    return service, cfg, bot, lane, claim


@pytest.mark.parametrize("termination", ["failure", "lost_worker", "revoked"])
def test_progress_and_lease_do_not_rewrite_history_and_recover(tmp_path, monkeypatch, termination):
    from trade_compass_agent.bots.store import BotService

    service, cfg, bot, lane, claim = _started(tmp_path, monkeypatch)
    with service.connect(write=True) as db:
        db.execute("CREATE TABLE writes (at INTEGER)")
        db.execute("CREATE TRIGGER count_writes AFTER UPDATE ON bot_discovery_books "
                   "BEGIN INSERT INTO writes VALUES(1); END")
    events = []
    for i in range(3):
        events.append(dict(tool="read_snapshot", status="observed", key=str(i)))
        lane._save_native(claim, "a"*64, events)
        assert service.heartbeat(claim)
    other = BotService(cfg.data_dir, cfg.memory_dir)
    assert worker.history(other, bot)["native_progress"]["actions"] == 3
    assert lane.snapshot()["native_checkpoint"]["actions"] == events
    with service.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM writes").fetchone()[0] == 0
    if termination == "lost_worker":
        with other.connect(write=True) as db:
            db.execute("UPDATE job_runs SET status='interrupted' WHERE id=?", (claim["run_id"],))
    else:
        if termination == "revoked":
            daily.configure(service, cfg, bot, change(version=1, enabled=False))
            assert not service.heartbeat(claim)
            with other.connect() as db:
                raw = json.loads(db.execute("SELECT data FROM bot_discovery_books WHERE bot_id=?", (bot,)).fetchone()[0])
                assert "native_checkpoint" not in raw
            assert worker.history(other, bot)["native_progress"]["actions"] == 3
        with service.connect(write=True) as db:
            lane.release(db, claim, "execution_failed")
    assert lane.snapshot()["lease"] is None
    assert not service.heartbeat(claim)
    with pytest.raises((RuntimeError, PermissionError)):
        lane._save_native(claim, "b"*64, [])
    with other.connect() as db:
        raw = json.loads(db.execute("SELECT data FROM bot_discovery_books WHERE bot_id=?", (bot,)).fetchone()[0])
        assert raw["native_checkpoint"]["actions"] == events and not raw["lease"]
        assert not db.execute("SELECT 1 FROM bot_discovery_progress WHERE bot_id=?", (bot,)).fetchone()
    assert worker.history(other, bot)["native_progress"]["interrupted"]


@pytest.mark.parametrize("damage", ["missing", "different_run", "legacy"])
def test_missing_active_progress_cannot_be_treated_as_a_legacy_book(tmp_path, monkeypatch, damage):
    from trade_compass_agent.bots.store import BotError, BotService

    service, cfg, bot, lane, claim = _started(tmp_path, monkeypatch)
    lane._save_native(claim, "a"*64, [dict(tool="read_snapshot", status="observed")])
    checkpoint = lane.snapshot()["native_checkpoint"]
    with service.connect(write=True) as db:
        if damage == "different_run":
            db.execute("UPDATE bot_discovery_progress SET run_id='unrelated' WHERE bot_id=?", (bot,))
        else:
            db.execute("DELETE FROM bot_discovery_progress WHERE bot_id=?", (bot,))
            if damage == "legacy":
                # The pre-upgrade writer stored the latest checkpoint inside the book.
                actual = json.loads(db.execute("SELECT data FROM bot_discovery_books WHERE bot_id=?", (bot,)).fetchone()[0])
                actual["lease"].pop("progress_store", None)
                actual["native_checkpoint"] = checkpoint
                db.execute("UPDATE bot_discovery_books SET data=? WHERE bot_id=?", (json.dumps(actual), bot))
                db.execute("UPDATE job_runs SET status='interrupted' WHERE id=?", (claim["run_id"],))
    other = BotService(cfg.data_dir, cfg.memory_dir)
    if damage == "legacy":
        assert lane.snapshot()["lease"] is None
        assert worker.history(other, bot)["native_progress"]["actions"] == 1
        return
    assert not service.heartbeat(claim)
    with pytest.raises(BotError, match="无法读取"):
        worker.history(other, bot)
    with pytest.raises(ValueError, match="进度"):
        lane.snapshot()
    # An unreadable book must never prevent revocation or get overwritten by that action.
    assert not daily.configure(other, cfg, bot, change(version=1, enabled=False))["enabled"]
    with pytest.raises(BotError):
        worker.history(other, bot)


@pytest.mark.parametrize("route", ["same", "morning", "prepared", "restart", "gap"])
def test_only_untouched_observations_retired_when_a_new_close_is_due(tmp_path, monkeypatch, route):
    from datetime import date
    from threading import Event
    from trade_compass_agent.bots.discovery_resident import Resident

    service, cfg, args = setup(tmp_path)
    bot = args.bot_id
    at(monkeypatch, args.start)
    daily.configure(service, cfg, bot, change())
    calls = mock_research(monkeypatch)
    resident = Resident(service, cfg, None, Event(), managed=(bot, 1))
    assert resident.prepare()["stage"] == "pending"
    baseline = cfg.data_dir / "discovery" / bot / f"{args.start}.json"
    captured = baseline.read_bytes()
    day = date(2026, 1, 8) if route == "gap" else args.start if route == "same" else args.end
    at(monkeypatch, day, 10 if route == "morning" else 20)
    if route == "prepared":
        assert not service.claim("work", config=cfg, discovery=resident.lane)
    if route in ("restart", "gap"):
        resident = Resident(service, cfg, None, Event(), managed=(bot, 1))
    task = resident.prepare()
    stale = route in ("gap", "restart", "prepared")
    expected = str(day if stale else args.start)
    assert task["stage"] == "pending" and task["day"] == expected
    claim = service.claim("work", config=cfg, discovery=resident.lane)
    assert claim["packet"]["day"] == expected
    resident.lane.execute(service, claim, cfg)
    assert len(calls) == 1 and baseline.read_bytes() == captured
    view = daily.view(service, cfg, bot)
    history = worker.history(service, bot)
    assert view["unreviewed"] == history["unreviewed"] == ([str(args.start)] if stale else [])
    assert bool(view["gaps"]) == (route == "gap")
    assert [r["day"] for r in history["native_reports"]] == [expected]
    assert history["calls"] == 1 and not history["failures"]


def test_hidden_successor_cannot_resurrect_a_previously_shared_judgment():
    from trade_compass_agent.evaluation import discovery_native, discovery_followup

    def event(day, *, web=False, case="交付"):
        n = dict(subject="000001.SZ", hypothesis=case, day=day)
        return dict(action="native_report", result=dict(day=day, live_web=web, decisions=[n]))

    original = event("2026-01-05")
    private = event("2026-01-06", web=True)
    state = dict(events=[original, private, event("2026-01-07", case="成本"),
                         event("2026-01-12")])
    packet = dict(day="2026-01-08", sources_enabled=True)
    blocked = set()
    history = discovery_native._history(state, packet, blocked=blocked)
    assert list(history) == ["2026-01-05", "2026-01-07"]
    assert blocked == {discovery_followup.owner_key(original["result"]["decisions"][0])}
    assert "2026-01-06" not in str(history) and "2026-01-12" not in str(history)
    packet["live_web"] = True
    permitted = set()
    assert len(discovery_native._history(state, packet, blocked=permitted)) == 3
    assert not permitted


def test_history_visible_but_old_scope_not_offered_for_review(tmp_path, monkeypatch):
    from trade_compass_agent.bots import discovery_review as review
    from trade_compass_agent.bots.store import BotError

    service, cfg, args = setup(tmp_path)
    bot = args.bot_id
    at(monkeypatch, args.start)

    def grant(version):
        daily.configure(service, cfg, bot, change(version=version, account_id="scope1",
            share_position_symbols=True, ledger=daily.accounts(service, bot)["ledger"]))

    write_ledger(cfg.data_dir, "000001")
    grant(0)

    def plan(execute):
        if len(calls) == 1:
            record(execute, subject="000003.SZ", hypothesis="存量订单", finding="需核实交付时间",
                   invalidate="合同终止", method="查验后续公告", action="watch", revisit=str(args.end))

    calls = mock_research(monkeypatch, plan)
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        cycle(sup)
        first = review.inbox(service, bot)["native_reviews"][0]["decisions"][0]
        assert first["control"]["state"] == "active"
        write_ledger(cfg.data_dir, "000004")
        for revision in (0, 1):
            if revision:
                grant(1)
            for view in (review.inbox(service, bot), worker.history(service, bot)):
                saved = view["native_reviews"][0]["decisions"][0]
                assert saved["id"] == first["id"] and saved["finding"] == "需核实交付时间"
                assert "control" not in saved and saved["tracking_blocked"] == "scope"
            with pytest.raises(BotError, match="刷新"):
                request = review.ResearchControl(action="pause", request_id="pause-original",
                                                 expected_revision=0, study_id=first["id"])
                review.control_research(service, bot, request)
    finally:
        sup.stop()
    at(monkeypatch, args.end)
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        cycle(sup)
        assert len(calls) == 2
        latest, original = review.inbox(service, bot)["native_reviews"]
        assert not latest["prior_day"] and not latest["due_reviews"]
        assert original["decisions"][0]["tracking_blocked"] == "scope"
    finally:
        sup.stop()


@pytest.mark.parametrize("expiry", ["never", "prior", "during", "unreadable"])
def test_ledger_rechecked_before_next_tool_and_response(tmp_path, monkeypatch, expiry):
    service, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    write_ledger(cfg.data_dir, "000001")
    scope = daily.accounts(service, args.bot_id)
    daily.configure(service, cfg, args.bot_id, change(
        account_id="scope1", share_position_symbols=True, ledger=scope["ledger"], local_updates=True))
    dispatched, received = [], []

    def fetch(key, data, day, actions):
        dispatched.append(key)
        if expiry == "during":
            write_ledger(cfg.data_dir, "000003")
        return dict(status="unavailable", subject="000001.SZ", tool="quality", as_of=day)

    def request(execute):
        if expiry == "prior":
            write_ledger(cfg.data_dir, "000003")
        if expiry == "unreadable":
            (cfg.data_dir / "paper_trades.jsonl").unlink()
        call = SimpleNamespace(name="research_data", arguments=json.dumps({"key": "000001.SZ/quality"}))
        received.append(json.loads(execute(call))["status"])

    monkeypatch.setattr(discovery_sources, "fetch", fetch)
    calls = mock_research(monkeypatch, request)
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        cycle(sup)
    finally:
        sup.stop()
    assert len(calls) == 1 and "000001.SZ" in calls[0][0].content
    assert dispatched == (["000001.SZ/quality"] if expiry in ("during", "never") else [])
    assert received == (["unavailable"] if expiry == "never" else [])
    settings = daily.view(service, cfg, args.bot_id)
    if expiry != "never":
        assert not settings["holdings_current"]
        assert settings["recovery"]["saved"] == 1 and not settings["recovery"]["can_resume"]
        assert not worker.history(service, args.bot_id)["native_reports"]
    else:
        assert settings["stage"] == "stopped"
    assert service.snapshot(args.bot_id, config=cfg)["messages"] == []


@pytest.mark.parametrize("restart", [False, True])
def test_malformed_provider_page_recovers_without_authorization_changes(tmp_path, monkeypatch, restart):
    from trade_compass_agent.bots import discovery_resident

    service, cfg, args = setup(tmp_path)
    clock = SimpleNamespace(time=lambda: time.time()-360, monotonic=time.monotonic)
    monkeypatch.setattr(discovery_resident, "time", clock)
    at(monkeypatch, args.start)
    daily.configure(service, cfg, args.bot_id, change())
    calls = mock_research(monkeypatch)
    attempts = []

    def capture(day, *a, **kw):
        attempts.append(str(day))
        if len(attempts) == 1:
            worker.shadow._pages(lambda page: (2, [{"id": 1}]), "id", 500)
        return public_feed(day, *a, **kw)

    monkeypatch.setattr(worker.shadow, "capture", capture)
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        sup.tick()
        resident = sup.residents[args.bot_id]
        status = resident.future.result(10)
        assert status["stage"] == "cooldown" and status["retry_at"] > clock.time()
        assert not calls and resident.lane.snapshot()["index"] == -1
        if restart:
            sup.stop()
            sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
        else:
            sup.tick()
            resident.next_check = 0
        cycle(sup)
        resident = sup.residents[args.bot_id]
        assert resident.status["retry_at"] == status["retry_at"] and len(attempts) == 1
        clock.time = time.time
        resident.next_check = 0
        cycle(sup)
    finally:
        sup.stop()
    assert len(calls) == 1
    view = daily.view(service, cfg, args.bot_id)
    assert view["revision"] == 1 and view["stage"] == "stopped" and not view["gaps"]
