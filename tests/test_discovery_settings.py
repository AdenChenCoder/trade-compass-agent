"""The owner should be able to start, observe and revoke research on the regular Bot."""
from datetime import date
import json
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from test_discovery_resident import at
from test_discovery_worker import public_feed, setup
from trade_compass_agent.bots import discovery as worker, discovery_review, discovery_settings as daily
from trade_compass_agent.bots.models import CreateBot, MessageInput
from trade_compass_agent.bots.runtime import BotSupervisor
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.llm.providers import ChatCompletion
from trade_compass_agent.web import bots_api


def change(*, version=0, bot_revision=1, enabled=True, **updates):
    return daily.Change(request_id=uuid4().hex, expected_revision=version, bot_revision=bot_revision,
                        options=daily.Options(enabled=enabled, **updates))


def client(monkeypatch, cfg):
    app = FastAPI()
    monkeypatch.setattr(bots_api, "load_app_config", lambda: cfg)
    app.include_router(bots_api.router)
    return TestClient(app)


def mock_research(monkeypatch, run=None):
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    monkeypatch.setattr(worker.shadow, "_report", lambda *a, **kw: {})
    calls = []

    def invoke(messages, *, execute_tool, max_calls, timeout, **kw):
        assert timeout is max_calls is None
        calls.append(messages)
        execute_tool(SimpleNamespace(name="read_snapshot", arguments='{"key":"*"}'))
        if run:
            run(execute_tool)
        return ChatCompletion(provider="codex", model="test", content="已核对公开样本，证据不足，保留观察。")

    class Lane(worker.BotDiscovery):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, factory=lambda _: SimpleNamespace(run_agent=invoke), **kwargs)
    monkeypatch.setattr(worker, "BotDiscovery", Lane)
    return calls


def cycle(sup):
    sup.tick()
    for resident in sup.residents.values():
        if resident.future:
            resident.future.result(timeout=10)
    sup.tick()
    for future, _ in sup.active.values():
        future.result(timeout=10)


def test_daily_opt_in_http_idempotence_owner_and_existing_plans(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    bot = args.bot_id
    path = f"/bots/{bot}/discovery/settings"
    at(monkeypatch, args.start)
    web = client(monkeypatch, cfg)
    v = web.get(path).json()
    assert not v["options"]["enabled"] and v["runtime"]["stage"] == "offline"
    assert not daily.subscriptions(svc)
    body = change(local_updates=True).model_dump()
    for _ in range(2):
        assert web.post(path, json=body).json() == {"revision": 1, "enabled": True}
    assert web.post(path, json=change().model_dump()).status_code == 409
    body["options"]["local_updates"] = False
    assert web.post(path, json=body).status_code == 409
    assert web.get(path).json()["options"]["local_updates"]
    other = BotService(svc.data_dir, svc.memory_dir, owner_id="other")
    assert daily.subscriptions(other) == {}
    with pytest.raises(BotError, match="找不到"):
        daily.configure(other, cfg, bot, change(version=1, enabled=False))
    with pytest.raises(PermissionError):
        worker.bind(svc, cfg, args)
    disabled = change(version=1, enabled=False)
    assert web.post(path, json=disabled.model_dump()).json()["revision"] == 2
    assert not daily.subscriptions(svc)
    other_id = svc.create(CreateBot(name="独立", instructions="仅研究", request_id="test-other"))["id"]
    worker.BotDiscovery(svc, other_id, worker.window(args.start, args.end, args.period))
    assert daily.view(svc, cfg, other_id)["blocked"] == "external"
    with pytest.raises(BotError, match="独立研究"):
        daily.configure(svc, cfg, other_id, change())


def test_daily_weekend_restart_calendar_gap_and_no_replays(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    calls = mock_research(monkeypatch)
    at(monkeypatch, date(2026, 1, 3))
    daily.configure(svc, cfg, args.bot_id, change())
    assert daily.view(svc, cfg, args.bot_id)["start"] == "2026-01-05"
    for day, expected in [(3, 0), (6, 1), (6, 1), (7, 2), (9, 3), (12, 4), (12, 4)]:
        at(monkeypatch, date(2026, 1, day))
        sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            cycle(sup)
            assert len(calls) == expected
            if expected:
                view = discovery_review.inbox(svc, args.bot_id)
                assert view["status"] == "stopped" and len(view["native_reviews"]) == expected
        finally:
            sup.stop()
    assert daily.view(svc, cfg, args.bot_id)["gaps"] == [
        dict(start="2026-01-05", through="2026-01-05", resumed="2026-01-06"),
        dict(start="2026-01-08", through="2026-01-08", resumed="2026-01-09")]
    reports = worker.history(svc, args.bot_id)["native_reports"]
    assert [r["day"] for r in reports] == ["2026-01-06", "2026-01-07", "2026-01-09", "2026-01-12"]
    assert not svc.snapshot(args.bot_id)["messages"]


def test_daily_stop_during_research_no_output_and_no_implicit_retry(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    entered, release = Event(), Event()

    def hold(_):
        entered.set()
        assert release.wait(10)

    calls = mock_research(monkeypatch, hold)
    daily.configure(svc, cfg, args.bot_id, change(local_updates=True))
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        sup.tick()
        sup.residents[args.bot_id].future.result(timeout=10)
        sup.tick()
        assert entered.wait(5)
        daily.configure(svc, cfg, args.bot_id, change(version=1, enabled=False))
        release.set()
        for future, _ in sup.active.values():
            future.result(timeout=10)
        sup.tick()
        assert not sup.residents
        result = discovery_review.inbox(svc, args.bot_id)
        assert not result["active"] and not result["native_reviews"]
        assert not svc.snapshot(args.bot_id)["messages"]
        assert not (svc.data_dir / "notifications.jsonl").exists()
        daily.configure(svc, cfg, args.bot_id, change(version=2))
        cycle(sup)
        assert len(calls) == 1 and daily.view(svc, cfg, args.bot_id)["stage"] == "incomplete"
    finally:
        release.set()
        sup.stop()


def test_daily_multiple_bots_and_activity_does_not_disable_discovery(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    calls = mock_research(monkeypatch)
    bot_ids = [args.bot_id, svc.create(CreateBot(name="第二位", instructions="复核", request_id="test-new-2"))["id"]]
    for bot_id in bot_ids:
        daily.configure(svc, cfg, bot_id, change())
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        svc.send(bot_ids[0], MessageInput(request_id="user-chat-1", content="早上好"))
        foreground = svc.claim("coordinate", config=cfg)
        assert foreground
        cycle(sup)
        cycle(sup)
        assert len(calls) == 2
        assert all(daily.view(svc, cfg, b)["stage"] == "stopped" for b in bot_ids)
    finally:
        sup.stop()
        svc.interrupt_for_shutdown(foreground)


def test_daily_holdings_opt_in_scoped_to_an_unchanged_local_ledger(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    bot = args.bot_id
    with pytest.raises(ValidationError):
        daily.Options(enabled=True, account_id="mid_term", share_position_symbols=True)
    with pytest.raises(BotError):
        daily.accounts(svc, bot)
    assert not (svc.data_dir / "accounts.json").exists()
    (svc.data_dir / "accounts.json").write_text(json.dumps([dict(name="模拟", kind="mid_term", id="private")]))
    trades = svc.data_dir / "paper_trades.jsonl"
    trades.write_text(json.dumps(dict(symbol="000001", account="mid_term", side="buy", price=948.125,
                                      quantity=28337, timestamp="2026-01-05T10:00:00")))
    catalog = daily.accounts(svc, bot)
    assert catalog["accounts"] == [dict(id="private", name="模拟")] and "000001" not in str(catalog)
    consent = dict(account_id="private", share_position_symbols=True, ledger=catalog["ledger"])
    daily.configure(svc, cfg, bot, change(**consent))
    assert "ledger" not in daily.view(svc, cfg, bot)["options"]
    assert daily.binding(svc, cfg, bot, 1).research_account == "private"
    trades.write_text(trades.read_text()+"\n")
    assert not daily.view(svc, cfg, bot)["holdings_current"]
    assert daily.binding(svc, cfg, bot, 1).research_account is None
    with pytest.raises(BotError, match="变化"):
        daily.configure(svc, cfg, bot, change(version=1, **consent))


@pytest.mark.parametrize("action", ["resume", "end"])
def test_owner_resolves_an_interrupted_attempt_once(tmp_path, monkeypatch, action):
    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    daily.configure(svc, cfg, args.bot_id, change())

    def once(_):
        if len(calls) == 1:
            raise RuntimeError("model interrupted after one receipt")

    calls = mock_research(monkeypatch, once)
    for step in ("interruption", "resolution"):
        sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            cycle(sup)
        finally:
            sup.stop()
        view = daily.view(svc, cfg, args.bot_id)
        if step == "interruption":
            info = view["recovery"]
            assert info["saved"] == 1 and info["can_resume"]
            body = daily.Recovery(request_id=uuid4().hex, action=action,
                                  expected_revision=1, observation=info["observation"])
            for _ in range(2):
                assert daily.recover(svc, cfg, args.bot_id, body)["action"] == action
            with pytest.raises(BotError):
                daily.recover(svc, cfg, args.bot_id, body.model_copy(update={"request_id": uuid4().hex}))
    assert view["stage"] == "stopped" and not view["recovery"]
    history = worker.history(svc, args.bot_id)
    if action == "end":
        assert len(calls) == 1 and not history["native_reports"] and view["last_ended"] == str(args.start)
        with svc.connect() as db:
            _, state = discovery_review._load(svc, db, args.bot_id)
            assert state["events"][-1]["checkpoint"]["actions"][0]["tool"] == "read_snapshot"
    else:
        assert len(calls) == 2 and len(history["native_reports"][0]["actions"]) == 1


def test_daily_research_uses_only_authorized_symbols_until_ledger_change(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    (svc.data_dir / "accounts.json").write_text(json.dumps([dict(name="模拟", kind="mid_term", id="paper-secret")]))
    trades = svc.data_dir / "paper_trades.jsonl"
    trades.write_text(json.dumps(dict(symbol="000001", account="mid_term", side="buy", price=948.125,
                                      quantity=28337, timestamp="2026-01-05T10:00:00")))
    at(monkeypatch, args.start)
    ledger = daily.accounts(svc, args.bot_id)["ledger"]
    daily.configure(svc, cfg, args.bot_id, change(account_id="paper-secret", share_position_symbols=True, ledger=ledger))
    calls = mock_research(monkeypatch)
    for n, day in enumerate((args.start, args.end)):
        at(monkeypatch, day)
        sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            if n:
                trades.write_text(trades.read_text() + "\n")
            cycle(sup)
        finally:
            sup.stop()
    assert len(calls) == 2
    assert "000001.SZ" in str(calls[0]) and "000001.SZ" not in str(calls[1])
    assert all(value not in str(calls) for value in ("paper-secret", "948.125", "28337"))
    assert not daily.view(svc, cfg, args.bot_id)["holdings_current"]
    assert not worker.history(svc, args.bot_id)["native_reports"][-1]["prior_day"]


def test_native_admission_and_research_while_owner_is_working(tmp_path, monkeypatch):
    from trade_compass_agent.bots.models import Action, Budget
    svc, cfg, args = setup(tmp_path)
    bot = svc.create(CreateBot(name="边界", instructions="研究", request_id="separate-owner",
                               budget=Budget(runs_per_day=1)))["id"]
    at(monkeypatch, args.start)
    calls = mock_research(monkeypatch)
    daily.configure(svc, cfg, bot, change())
    svc.send(bot, MessageInput(request_id="owner-work", content="独立委托"))
    svc.finish(svc.claim("coordinate", config=cfg), Action(kind="start_work", title="委托", objective="验证"))
    assigned = svc.claim("work", config=cfg)
    assert assigned and assigned["work"]["title"] == "委托"
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        sup.tick()
        assert sup.residents[bot].future.result(timeout=10)["stage"] == "pending"
        assert discovery_review.inbox(svc, bot)["waiting"] is None
        assert worker.history(svc, bot)["waiting"] is None
        sup.tick()
        (future, claim), = sup.active.values()
        assert claim["discovery"].bot_id == bot and claim["deadline"] is None
        future.result(timeout=10)
        assert len(calls) == 1 and daily.view(svc, cfg, bot)["stage"] == "stopped"
    finally:
        sup.stop()
        svc.interrupt_for_shutdown(assigned)


def test_desktop_scoped_cost_never_assumes_zero_or_borrows_another_ledger(tmp_path, monkeypatch):
    from test_discovery_portfolio import write_ledger
    from trade_compass_agent.evaluation import discovery_sources

    svc, cfg, args = setup(tmp_path)
    write_ledger(cfg.data_dir, "000001")
    at(monkeypatch, args.start)
    path = f"/bots/{args.bot_id}/discovery/comparisons"
    web = client(monkeypatch, cfg)
    request = dict(day=str(args.start), expected_revision=1)
    assert web.post(path, json=request).status_code == 403

    def fetch(key, data, day, records):
        code, tool = key.split("/")
        result = dict(revenue=123)
        return dict(subject=code, tool=tool, status="observed", as_of=day, result=result,
                    digest=worker.shadow._hash(result))

    def compare(execute):
        def use(tool, **kw):
            return json.loads(execute(SimpleNamespace(name=tool, arguments=json.dumps(kw))))
        a, b = "000001.SZ", "000003.SZ"
        note = dict(benchmark=a, candidate=b, mechanism="共同需求", judgment="需核对毛利率",
                    invalidate="销量下降", benchmark_key=a+"/quality", candidate_key=b+"/financials",
                    benchmark_eps_pct=3, candidate_eps_pct=9)
        for key in (note["benchmark_key"], note["candidate_key"]):
            assert use("research_data", key=key)["status"] == "observed"
        assert use("record_comparison", note=json.dumps(note))["status"] == "staged"

    monkeypatch.setattr(discovery_sources, "fetch", fetch)
    calls = mock_research(monkeypatch, compare)
    ledger = daily.accounts(svc, args.bot_id)["ledger"]
    daily.configure(svc, cfg, args.bot_id, change(account_id="scope1", share_position_symbols=True, ledger=ledger))
    assert web.post(path, json=request).status_code == 409
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        cycle(sup)
    finally:
        sup.stop()
    response = web.post(path, json=request)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert "quantity" not in response.text and "scope1" not in response.text
    body = response.json()
    assert body["scope"] == "matched" and body["positions"] == body["researched"] == 1
    original = worker.portfolio_history(svc, args.bot_id, "scope1")
    assert original["operating_comparison"] == dict(status="no_link", hypotheses={}, comparisons={})
    assert body["comparisons"][0]["research_stress"]["status"] == "unknown_cost"
    for cost in (0, 28.5):
        stress = web.post(path, json=dict(request, cost_bps=cost)).json()["comparisons"][0]["research_stress"]
        expected, = worker.portfolio_history(svc, args.bot_id, "scope1", cost_bps=cost)["native_comparisons"]
        assert stress == expected["research_stress"]
        assert len(stress["scenarios"]) == 4 and stress["decision"] == "sensitive"
    for bounds in ([1, 1], [1.5, 1.8], [0.4, 0.5]):
        measured = web.post(path, json=dict(request, cost_bps=15, growth_range=bounds))
        pair, = measured.json()["comparisons"]
        expected, = worker.portfolio_history(svc, args.bot_id, "scope1", cost_bps=15,
                                             growth_range=bounds)["native_comparisons"]
        assert pair["sensitivity"] == expected["sensitivity"]
        assert pair["sensitivity"]["status"] == "conditional" and pair["sensitivity"]["growth_range"] == bounds
        assert pair["research_stress"] == expected["research_stress"] and pair["evidence_status"] == "observed"
    assert web.post(path, json=dict(request, growth_range=[1, 1])).status_code == 422
    for invalid in ([1], [1, 2, 3], [1.3, 1.2], [0, 1.1], [False, 1], ["1", 2]):
        assert web.post(path, json=dict(request, cost_bps=0, growth_range=invalid)).status_code == 422
    for changes in (dict(cost_bps=-1), dict(cost_bps=10000), dict(cost_bps=False), dict(account_id="scope2")):
        assert web.post(path, json=dict(request, **changes)).status_code == 422
    assert web.post(path, json=dict(request, day=str(args.end))).status_code == 409
    assert len(calls) == 1
    write_ledger(cfg.data_dir, "000001", "000002")
    assert web.post(path, json=request).status_code == 403
    assert web.post(path, json=dict(request, expected_revision=2)).status_code == 403
    assert len(calls) == 1


@pytest.mark.parametrize("outcome", ["deliver", "revoke", "changed", "unacknowledged"])
def test_pending_alert_revalidated_across_restart(tmp_path, monkeypatch, outcome):
    from test_discovery_portfolio import write_ledger
    from trade_compass_agent.bots import discovery_delivery as delivery
    from trade_compass_agent.evaluation import discovery_sources

    svc, cfg, args = setup(tmp_path)
    bid = args.bot_id
    at(monkeypatch, args.start)
    monkeypatch.setattr(delivery, "_today", lambda: str(args.start))
    write_ledger(cfg.data_dir, "000001")
    settings = dict(account_id="scope1", share_position_symbols=True, ledger=daily.accounts(svc, bid)["ledger"])
    daily.configure(svc, cfg, bid, change(local_updates=True, **settings))
    key = "000003.SZ/pdf/AN202601061234567890"
    receipt = dict(excerpt="经营现金流改善", sha256="9"*64, page=4, through=6)

    def read(key, data, day, records):
        code, tool = key.split("/", 1)
        return dict(subject=code, tool=tool, status="observed", as_of=day, result=receipt,
                    digest=worker.shadow._hash(receipt))

    def alert(execute):
        def use(tool, **kw):
            return json.loads(execute(SimpleNamespace(name=tool, arguments=json.dumps(kw))))
        assert use("research_data", key=key)["status"] == "observed"
        note = dict(subject="000003.SZ", action="alert", finding="回款改善", source=key, invalidate="逾期增加",
                    method="核对回款", revisit=str(args.end))
        assert use("record_review", note=json.dumps(note))["status"] == "staged"

    monkeypatch.setattr(discovery_sources, "fetch", read)
    calls = mock_research(monkeypatch, alert)
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    with monkeypatch.context() as stop:
        stop.setattr(delivery, "drain", lambda *a, **kw: None)
        try:
            cycle(sup)
        finally:
            sup.stop()
    service = BotService(cfg.data_dir, cfg.memory_dir)
    view = discovery_review.inbox(service, bid)
    decision, = view["native_reviews"][0]["decisions"]
    assert decision["delivery"] == "pending"
    assert decision["evidence"] == dict(status="observed", tool="pdf", as_of=str(args.start),
                                       page=4, through=6, excerpt=receipt["excerpt"])
    assert not service.snapshot(bid)["messages"]
    if outcome == "unacknowledged":
        delivery.drain(service, bid, notify=False)
        assert len(service.snapshot(bid)["messages"]) == 1
        with service.connect(write=True) as db:
            db.execute("UPDATE bot_research_delivery SET status='pending' WHERE bot_id=?", (bid,))
    if outcome in ("revoke", "unacknowledged"):
        daily.configure(service, cfg, bid, change(version=1, enabled=False))
        assert discovery_review.inbox(service, bid)["native_reviews"][0]["decisions"][0]["delivery"] == (
            "local" if outcome == "unacknowledged" else "withheld")
        daily.configure(service, cfg, bid, change(version=2, local_updates=True, **settings))
    elif outcome == "changed":
        write_ledger(cfg.data_dir, "000001", "000002")
    for _ in range(2):
        delivery.drain(BotService(cfg.data_dir, cfg.memory_dir), bid, notify=False)
    assert len(calls) == 1
    assert len(service.snapshot(bid)["messages"]) == int(outcome in ("deliver", "unacknowledged"))
    assert not (cfg.data_dir / "notifications.jsonl").exists()


def test_owner_may_disable_without_rewriting_damaged_history(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    bid = args.bot_id
    daily.configure(svc, cfg, bid, change())
    lane, _ = worker.bind(svc, cfg, daily.binding(svc, cfg, bid, 1))
    args.extend_window = args.native_research = True
    with pytest.raises(PermissionError, match="自动延续"):
        worker.bind(svc, cfg, args)
    with svc.connect(write=True) as db:
        db.execute("UPDATE bot_discovery_books SET data='damaged' WHERE bot_id=?", (bid,))
    assert daily.view(svc, cfg, bid)["blocked"] == "unavailable"
    with pytest.raises(BotError, match="暂不可读"):
        daily.configure(svc, cfg, bid, change(version=1))
    daily.configure(svc, cfg, bid, change(version=1, enabled=False))
    assert not daily.subscriptions(svc)
    with svc.connect() as db:
        assert not lane.settings_current(db)
        assert db.execute("SELECT data FROM bot_discovery_books WHERE bot_id=?", (bid,)).fetchone()[0] == 'damaged'


def test_first_unavailable_researcher_does_not_starve_other_bots(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    calls = mock_research(monkeypatch)
    bots = sorted([args.bot_id, svc.create(CreateBot(name="另一位", instructions="复核", request_id="another-bot"))["id"]])
    for bid in bots:
        daily.configure(svc, cfg, bid, change())
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        sup.tick()
        for resident in sup.residents.values():
            resident.future.result(timeout=10)
        # The first Bot is paused after preparing the observation, before admission.
        state = discovery_review.inbox(svc, bots[0])
        discovery_review.control_research(svc, bots[0], discovery_review.ResearchControl(
            action="pause", request_id=uuid4().hex, expected_revision=state["control"]["revision"]))
        sup.tick()
        (future, claim), = sup.active.values()
        assert claim["bot"]["id"] == bots[1]
        future.result(timeout=10)
        assert len(calls) == 1
    finally:
        sup.stop()


@pytest.mark.parametrize("change_kind", ["scope", "receipt"])
def test_interrupted_approval_must_still_match_saved_inputs(tmp_path, monkeypatch, change_kind):
    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    daily.configure(svc, cfg, args.bot_id, change())

    def fail(_):
        raise RuntimeError("interrupted after first receipt")

    mock_research(monkeypatch, fail)
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        cycle(sup)
    finally:
        sup.stop()
    old = daily.view(svc, cfg, args.bot_id)
    assert old["recovery"]["can_resume"]
    if change_kind == "scope":
        daily.configure(svc, cfg, args.bot_id, change(version=1, independent_review=True))
    else:
        with svc.connect(write=True) as db:
            db.execute("UPDATE bot_discovery_books SET data=json_set(data,'$.native_checkpoint.digest','stale')")
    new = daily.view(svc, cfg, args.bot_id)
    assert not new["recovery"]["can_resume"] and new["recovery"]["saved"] == 1
    request = daily.Recovery(request_id=uuid4().hex, action="resume", expected_revision=new["revision"],
                             observation=new["recovery"]["observation"])
    with pytest.raises(BotError, match="无法继续"):
        daily.recover(svc, cfg, args.bot_id, request)
    assert daily.recover(svc, cfg, args.bot_id, request.model_copy(update={"action": "end"}))["action"] == "end"
    assert daily.view(svc, cfg, args.bot_id)["last_ended"] == str(args.start)


def prepare_native_reminders(tmp_path, monkeypatch, mode):
    from trade_compass_agent.bots import discovery_delivery as delivery
    from trade_compass_agent.evaluation import discovery_sources

    service, cfg, args = setup(tmp_path)
    bid = args.bot_id
    at(monkeypatch, args.start)
    minute = ["19:55"]
    monkeypatch.setattr(delivery, "_today", lambda: str(args.start))
    monkeypatch.setattr(delivery, "minute", lambda: minute[0])

    def no_channel(*a, **kw):
        pytest.fail("local research attempted to use an external reminder")

    monkeypatch.setattr(BotService, "_notify_external_im_reminder", no_channel)
    daily.configure(service, cfg, bid, change(local_updates=True, notify=True,
                                             brief_at=None if mode == "end_of_turn" else "21:00"))
    original = "本次征集截止至 2026年1月6日 20：35。"
    def read(key, data, day, records):
        code, tool = key.split("/", 1)
        result = dict(excerpt=original, sha256=worker.shadow._hash(code), page=1, through=1)
        return dict(subject=code, tool=tool, status="observed", as_of=day, result=result,
                    digest=worker.shadow._hash(result))

    def two(execute):
        def use(tool, **kw):
            return json.loads(execute(SimpleNamespace(name=tool, arguments=json.dumps(kw))))
        for index in range(2):
            code = f"00000{index+1}.SZ"
            key = code + f"/pdf/AN20260106123456789{index}"
            assert use("research_data", key=key)["status"] == "observed"
            note = dict(subject=code, action="alert", finding=f"征集材料有变化 {index}", source=key,
                        invalidate="原定条件改变", method="核对原件", revisit=str(args.end))
            if index == 0 and mode in {"urgent", "uncited", "expired"}:
                note["reminder"] = dict(until="20:35", delay_cost="征集已结束", quote=original)
                if mode == "uncited":
                    note["reminder"]["quote"] = "已批准 " + original
                    assert use("record_review", note=json.dumps(note))["status"] == "invalid"
                    del note["reminder"]
            assert use("record_review", note=json.dumps(note))["status"] == "staged"

    monkeypatch.setattr(discovery_sources, "fetch", read)
    calls = mock_research(monkeypatch, two)
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    with monkeypatch.context() as held:
        held.setattr(delivery, "drain", lambda *a, **kw: None)
        try:
            cycle(sup)
        finally:
            sup.stop()
    assert len(calls) == 1
    return service, cfg, bid, minute


@pytest.mark.parametrize("mode", ["end_of_turn", "scheduled", "urgent", "uncited", "expired",
                                   "revoked", "partial_takeover", "lost", "lost_then_revoked", "disabled"])
def test_native_main_updates_and_combined_reminders_have_independent_receipts(tmp_path, monkeypatch, mode):
    from trade_compass_agent.bots import discovery_delivery as delivery
    from trade_compass_agent.ops.notifications import JsonNotificationStore

    service, cfg, bid, minute = prepare_native_reminders(tmp_path, monkeypatch, mode)
    if mode == "expired":
        minute[0] = "20:35"
    delivery.drain(service, bid, notify=True)
    notices = JsonNotificationStore(cfg.data_dir / "notifications.jsonl")
    messages = service.snapshot(bid)["messages"]
    assert len(messages) == (1 if mode == "expired" else 2)
    assert all("依据为公告" in m["content"] for m in messages)
    assert len(notices.events(8)) == int(mode in ("urgent", "end_of_turn"))
    if mode == "urgent":
        assert "20:35" in notices.events(8)[0]["message"]
    if mode == "revoked":
        daily.configure(service, cfg, bid, change(version=1, enabled=False))
    if mode == "partial_takeover":
        decision = discovery_review.inbox(service, bid)["native_reviews"][0]["decisions"][0]
        discovery_review.control_research(service, bid, discovery_review.ResearchControl(
            action="takeover", expected_revision=0, request_id=uuid4().hex, study_id=decision["id"]))
    minute[0] = "21:01"
    if mode.startswith("lost"):
        fn = JsonNotificationStore.append
        def interrupted(*a, **kw):
            fn(*a, **kw)
            raise OSError("lost")
        with monkeypatch.context() as patch:
            patch.setattr(JsonNotificationStore, "append", interrupted)
            with pytest.raises(OSError):
                delivery.drain(service, bid, notify=True)
        if mode == "lost_then_revoked":
            daily.configure(service, cfg, bid, change(version=1, enabled=False))
    fresh = BotService(cfg.data_dir, cfg.memory_dir)
    for _ in range(2):
        delivery.drain(fresh, bid, notify=mode != "disabled")
    assert len(fresh.snapshot(bid)["messages"]) == len(messages)
    sent = notices.events(8)
    assert len(sent) == (0 if mode in {"revoked", "disabled"} else 2 if mode == "urgent" else 1)
    if sent:
        grouped, = [r for r in sent if "简报" in r["title"]]
        assert "000002.SZ" in grouped["message"]
        assert ("000001.SZ" in grouped["message"]) == (mode not in {"urgent", "expired", "partial_takeover"})
    rows = discovery_review.inbox(fresh, bid)["native_reviews"][0]["decisions"]
    assert not any(r["delivery"] in {"pending", "scheduled", "published"} for r in rows)
    if mode.startswith("lost"):
        assert {r["delivery"] for r in rows} == {"delivered"}


def test_ready_researchers_and_explicit_jobs_progress_together_under_continuous_load(tmp_path, monkeypatch):
    """Keep both chat slots occupied and more manual work queued than can fit."""
    from trade_compass_agent.bots.models import Action

    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    calls = mock_research(monkeypatch)
    peers = [svc.create(CreateBot(name=name, instructions="复查", request_id=uuid4().hex))["id"]
             for name in ("甲", "乙", "丙")]
    bots = [args.bot_id, *peers]
    for bot in bots:
        daily.configure(svc, cfg, bot, change())
        for _ in range(2):
            svc.send(bot, MessageInput(request_id=uuid4().hex, content="核对资料"))
            svc.finish(svc.claim("coordinate", config=cfg), Action(kind="start_work", title="核对", objective="比较变化"))

    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    native = sup.executor.execute

    def execute(claim, **kw):
        assert gate.wait(timeout=10)
        if claim.get("discovery"):
            return native(claim, **kw)
        if claim["purpose"] == "coordinate":
            return svc.finish(claim, Action(kind="reply", text="收到"))
        return svc.finish(claim, Action(kind="finish_work", text="核对结束"), verification={"status": "complete"})

    monkeypatch.setattr(sup.executor, "execute", execute)
    seen, assigned = set(), set()
    try:
        for wave in range(len(bots)+1):
            for b in bots[:2]:
                svc.send(b, MessageInput(request_id=uuid4().hex, content="继续交流"))
            gate = Event()
            try:
                sup.tick()
                for resident in sup.residents.values():
                    if resident.future:
                        resident.future.result(timeout=10)
                claims = [claim for _, claim in sup.active.values()]
                assert sum(c["purpose"] == "coordinate" for c in claims) == 2
                explicit = [c["work"]["id"] for c in claims if c.get("work")]
                assert explicit and assigned.isdisjoint(explicit)
                assigned.update(explicit)
                if wave:
                    research, = (c for c in claims if c.get("discovery"))
                    assert research["bot"]["id"] not in seen
                    seen.add(research["bot"]["id"])
            finally:
                gate.set()
            for future, _ in sup.active.values():
                future.result(timeout=10)
    finally:
        sup.stop()
    assert seen == set(bots) and len(calls) == len(bots)
    restored = BotService(cfg.data_dir, cfg.memory_dir)
    completed = set()
    for bot in bots:
        report, = discovery_review.inbox(restored, bot)["native_reviews"]
        assert report["day"] == str(args.start)
        completed.update(w["id"] for w in restored.snapshot(bot)["work"] if w["state"] == "completed")
    assert assigned == completed


@pytest.mark.parametrize(("first_closed", "legacy", "miss_open"), [
    (True, False, False), (False, False, False), (True, True, False), (False, True, False),
    (False, True, True),
])
def test_new_calendar_preserves_initial_book_and_moves_only_unobserved_sessions(
        tmp_path, monkeypatch, first_closed, legacy, miss_open):
    from trade_compass_agent.ops import trading_calendar as calendar

    svc, cfg, args = setup(tmp_path)
    calls = mock_research(monkeypatch)
    before, holiday, reopen = date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 4)
    first = holiday if first_closed else before
    published = calendar._PUBLISHED_HOLIDAYS[2027]
    monkeypatch.setitem(calendar._PUBLISHED_HOLIDAYS, 2027, set())
    at(monkeypatch, first, hour=12)
    daily.configure(svc, cfg, args.bot_id, change())

    def run(day, hour=20):
        at(monkeypatch, day, hour)
        supervisor = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            cycle(supervisor)
            return supervisor.residents[args.bot_id].status
        finally:
            supervisor.stop()

    run(first, hour=12 if first_closed else 20)
    initial = 0 if first_closed else 1
    assert len(calls) == initial
    with svc.connect(write=True) as db:
        old = daily.discovery_book.load(db, args.bot_id)
        assert worker.shadow._hash(old["resident_calendar"]) == old["plan"]
        if legacy:
            # Initial books used to retain just the digest until the first rollover.
            del old["resident_calendar"]
            daily.discovery_book.update(db, args.bot_id, old)
    assert old["index"] == initial - 1
    monkeypatch.setitem(calendar._PUBLISHED_HOLIDAYS, 2027, published)
    assert run(holiday)["next_day"] == str(reopen)
    assert run(reopen, hour=18)["next_day"] == str(reopen)
    assert len(calls) == initial
    with svc.connect() as db:
        assert old == daily.discovery_book.load(db, args.bot_id)
    observed = date(2027, 1, 5) if miss_open else reopen
    run(observed)
    run(observed)
    assert len(calls) == initial + 1
    assert [r["day"] for r in worker.history(svc, args.bot_id)["native_reports"]] == (
        ([] if first_closed else [str(before)]) + [str(observed)])
    gaps = daily.view(svc, cfg, args.bot_id)["gaps"]
    assert gaps == ([dict(start=str(reopen), through=str(reopen), resumed=str(observed))] if miss_open else [])
    with svc.connect() as db:
        current = daily.discovery_book.load(db, args.bot_id)
        assert current["plan"] == old["plan"] and current["index"] == initial
        assert str(holiday) not in current["resident_calendar"]["sessions"]
        assert current["events"][:len(old["events"])] == old["events"]


def test_older_calendar_can_reopen_a_new_book_but_cannot_replace_its_sealed_dates(tmp_path, monkeypatch):
    from trade_compass_agent.ops import trading_calendar as calendar

    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, date(2026, 12, 31), hour=12)
    daily.configure(svc, cfg, args.bot_id, change())
    lane, _ = worker.bind(svc, cfg, daily.binding(svc, cfg, args.bot_id, 1))
    saved = lane.snapshot()
    assert saved["resident_calendar"]["sessions"] == ["2026-12-31", "2027-01-04"]
    monkeypatch.setitem(calendar._PUBLISHED_HOLIDAYS, 2027, set())
    old = daily.binding(svc, cfg, args.bot_id, 1)
    assert old.end == date(2027, 1, 1)
    restored, _ = worker.bind(svc, cfg, old)
    assert restored.snapshot() == saved and restored.plan.sessions == lane.plan.sessions
    with svc.connect(write=True) as db:
        state = daily.discovery_book.load(db, args.bot_id)
        state["resident_calendar"]["sessions"][1] = str(old.end)
        daily.discovery_book.update(db, args.bot_id, state)
    with pytest.raises(ValueError, match="不匹配"):
        worker.bind(svc, cfg, old)


@pytest.mark.parametrize("case", ["scope", "web_expired", "limited_resume", "limited_end"])
def test_managed_pending_work_remains_recoverable_across_restart(tmp_path, monkeypatch, case):
    from datetime import datetime, timedelta, timezone

    from trade_compass_agent.bots import store
    from trade_compass_agent.evaluation import discovery_sources
    from trade_compass_agent.runtime.exceptions import ModelRateLimited

    svc, cfg, args = setup(tmp_path)
    bid = args.bot_id
    at(monkeypatch, args.start)
    clock = [datetime.now(timezone.utc)]
    latest = [args.start]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    monkeypatch.setattr(store, "datetime", Clock)
    monkeypatch.setattr(discovery_sources, "latest_close", lambda: latest[0])
    limited = case.startswith("limited")
    daily.configure(svc, cfg, bid, change(live_web=case == "web_expired"))

    def interrupt(_):
        if limited and len(calls) <= 2:
            raise ModelRateLimited(clock[0] + timedelta(minutes=3), provider="codex", model="test")
        if not limited and len(calls) == 1:
            raise RuntimeError("interrupted after one receipt")

    calls = mock_research(monkeypatch, interrupt)

    def restart():
        sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            cycle(sup)
        finally:
            sup.stop()
        return daily.view(svc, cfg, bid)

    def resolve(view, action):
        return daily.recover(svc, cfg, bid, daily.Recovery(
            request_id=uuid4().hex, action=action, expected_revision=view["revision"],
            observation=view["recovery"]["observation"]))

    first = restart()
    assert len(calls) == 1
    if limited:
        assert first["retry_at"]
        restart()
        assert len(calls) == 1
        clock[0] += timedelta(minutes=4)
        restart()
        assert len(calls) == 2
        clock[0] += timedelta(minutes=4)
    else:
        resolve(first, "resume")
        if case == "scope":
            daily.configure(svc, cfg, bid, change(version=1, independent_review=True))
        else:
            latest[0] = args.end
            at(monkeypatch, args.end)
    current = restart()
    assert current["stage"] == "incomplete" and current["recovery"], current["stage"]
    assert current["recovery"]["can_resume"] == limited
    assert current["recovery"]["saved"] >= 1
    assert not svc.snapshot(bid)["messages"]
    assert not worker.history(svc, bid)["native_reports"]
    assert len(calls) == (2 if limited else 1)
    if case == "limited_resume":
        resolve(current, "resume")
        assert restart()["stage"] == "stopped"
        assert len(calls) == 3
        return
    resolve(current, "end")
    latest[0] = args.end
    at(monkeypatch, args.end)
    assert restart()["stage"] == "stopped"
    assert [r["day"] for r in worker.history(svc, bid)["native_reports"]] == [str(args.end)]
