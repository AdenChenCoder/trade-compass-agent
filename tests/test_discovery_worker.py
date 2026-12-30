from datetime import date
import json
from types import SimpleNamespace

import pytest

from trade_compass_agent.bots import discovery as worker
from trade_compass_agent.bots.models import CreateBot
from trade_compass_agent.bots.store import BotService, BotError
from trade_compass_agent.config import AppConfig, LLMConfig
from trade_compass_agent.llm.providers import ChatCompletion


def setup(tmp_path):
    config = AppConfig(data_dir=tmp_path/"data", memory_dir=tmp_path/"memory",
                       llm=LLMConfig(provider="codex", model="test"))
    service = BotService(config.data_dir, config.memory_dir)
    bot = service.create(CreateBot(name="研究", instructions="研究", request_id="test-worker"))["id"]
    args = SimpleNamespace(bot_id=bot, start=date(2026, 1, 6), end=date(2026, 1, 7), period=date(2025, 9, 30),
                           as_of=date(2026, 1, 6), watch=False)
    return service, config, args


def public_feed(day, period, *, survey_sessions=None, valuation_cache=None, scan_guidance=False,
                split_quarters=False, scan_recurring=False, notice_baseline=None, statement_cache=None, daily_baseline=False):
    market = {f"{i:06}.SZ": dict(SECUCODE=f"{i:06}.SZ", BOARD_NAME="行业", CLOSE_PRICE=10, TRADE_DATE=str(day),
                                 CHANGE_RATE=1, PE_TTM=12, PB_MRQ=1.) for i in range(6)}
    return dict(day=str(day), period=str(period), captured=str(day), market=market, finance={}, notices={})


def test_public_worker_installed_contract(tmp_path, monkeypatch):
    service, config, args = setup(tmp_path)
    assert worker.history(service, args.bot_id) == {"status": "not_started"}
    with pytest.raises(BotError):
        worker.history(service, "not-a-bot")
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    calls = []
    def complete(messages, *, tools):
        assert not tools
        calls.append(json.loads(messages[1].content))
        return ChatCompletion(provider="codex", model="test", content=json.dumps(dict(selection=None, reason="无新证据")))
    original = worker.BotDiscovery
    class FakeLane(original):
        def __init__(self, *args):
            super().__init__(*args, factory=lambda _: SimpleNamespace(complete=complete))
    monkeypatch.setattr(worker, "BotDiscovery", FakeLane)
    result = worker.run(service, config, args)
    assert result["status"] == "stopped" and result["calls"] == 1
    assert result["choices"][0]["reason"] == "无新证据"
    restarted = BotService(config.data_dir, config.memory_dir)
    assert worker.run(restarted, config, args) == result and len(calls) == 1
    args.period = date(2025, 6, 30)
    with pytest.raises(ValueError, match="plan changed"):
        worker.run(restarted, config, args)
    assert not restarted.snapshot(args.bot_id, config=config)["messages"]


def test_no_provider_fallback_or_incomplete_history_as_success(tmp_path):
    service, cfg, args = setup(tmp_path)
    with pytest.raises(ValueError, match="Codex"):
        worker.run(service, AppConfig(data_dir=cfg.data_dir, memory_dir=cfg.memory_dir,
                   llm=LLMConfig(provider="lmstudio", model="test")), args)
    with pytest.raises(ValueError):
        worker.window(args.end, args.start, args.period)
    lane = worker.BotDiscovery(service, args.bot_id, worker.window(args.start, args.end, args.period))
    assert worker.history(service, args.bot_id)["status"] == "waiting"
    lane.revoke()
    assert worker.run(service, cfg, args)["status"] == "revoked"


def test_paper_snapshot_read_only_and_date_bound(tmp_path):
    accounts, trades = tmp_path/"accounts.json", tmp_path/"paper_trades.jsonl"
    accounts.write_text(json.dumps([dict(id=k, kind=k, name=k) for k in ("mid_term", "short_stock")]))
    record = dict(symbol="000000", account="mid_term", side="buy", quantity=100, price=10, timestamp="2026-01-06T10:00:00")
    trades.write_text(json.dumps(record))
    pair = [public_feed(date(2026, 1, i), date(2025, 9, 30)) for i in (5, 6)]
    assert worker.portfolio_context(tmp_path, "short_stock", *pair)["positions"] == {}
    data = worker.portfolio_context(tmp_path, "mid_term", *pair)
    held = data["positions"]["000000.SZ"]
    assert len(held["peers"]) == 5 and "000000.SZ" not in held["peers"]
    assert "quantity" not in str(data) and trades.read_text() == json.dumps(record)
    with pytest.raises(ValueError):
        worker.portfolio_context(tmp_path, "invalid", *pair)
    trades.write_text(json.dumps(dict(record, timestamp="2026-01-07T10:00:00")))
    with pytest.raises(ValueError, match="晚于"):
        worker.portfolio_context(tmp_path, "mid_term", *pair)


@pytest.mark.parametrize("mode", ["once", "release", "revoke"])
def test_background_admission_wait_only_before_claim(tmp_path, monkeypatch, mode):
    service, cfg, args = setup(tmp_path)
    lane = worker.BotDiscovery(service, args.bot_id, worker.window(args.start, args.end, args.period))
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    calls, sleeps = [], []

    def complete(messages, *, tools):
        calls.append(messages)
        return ChatCompletion(provider="codex", model="test", content=json.dumps(dict(selection=None, reason="证据不足")))

    lane.factory = lambda _: SimpleNamespace(complete=complete)
    real_claim = service.claim
    monkeypatch.setattr(service, "claim", lambda *a, **kw: None)

    def unblock(seconds):
        assert not sleeps and not calls and not lane.snapshot()["lease"]
        sleeps.append(seconds)
        monkeypatch.setattr(service, "claim", real_claim)
        if mode == "revoke":
            lane.revoke()

    monkeypatch.setattr(worker, "time", SimpleNamespace(sleep=unblock))
    result = worker.cycle(lane, cfg, args.as_of, watch=mode != "once")
    assert result["status"] == {"once": "pending", "release": "stopped", "revoke": "revoked"}[mode]
    assert len(calls) == result["calls"] == int(mode == "release")
    assert sleeps == ([] if mode == "once" else [30])


def test_local_differences_do_not_imply_exposure_or_superiority(tmp_path):
    accounts, trades = tmp_path/"accounts.json", tmp_path/"paper_trades.jsonl"
    accounts.write_text(json.dumps([dict(id="account1", kind="mid_term", name="test")]))
    trade = dict(symbol="000000", account="mid_term", side="buy", quantity=100, price=10, timestamp="2026-01-06T10:00:00")
    trades.write_text(json.dumps(trade))
    pair = [public_feed(date(2026, 1, i), date(2025, 9, 30)) for i in (5, 6)]
    ref, peer = "000000.SZ", "000001.SZ"
    pair[1]["market"][peer]["PE_TTM"] = 9
    pair[1]["repricing"] = dict(day="2026-01-06", first="2026-01-05", status="observed",
                                sources={"2026-01-05": "a", "2026-01-06": "b"},
                                rows={ref: dict(board="行业", price=0, multiple=0, implied=0),
                                      peer: dict(board="行业", price=-1, multiple=-10, implied=10)},
                                gaps={"missing_session": 4})
    result = worker.portfolio_context(tmp_path, "account1", *pair)
    own = result["positions"][ref]
    assert own["driver"] == own["advantage"] == "unverified"
    assert own["differences"][peer] == dict(relative_pe_pct=-25, revenue_growth_diff_pp=None,
                                            profit_growth_diff_pp=None, movement_diff_pp=[-1, -10, 10])
    assert own["differences"]["000002.SZ"]["movement_diff_pp"] is None
    assert all(k not in json.dumps(result) for k in ("quantity", "account1", "timestamp", "budget"))
    pair[1]["repricing"]["rows"][peer]["board"] = "other"
    with pytest.raises(ValueError, match="估值窗口"):
        worker.portfolio_context(tmp_path, "account1", *pair)
    assert trades.read_text() == json.dumps(trade)


def test_portfolio_projection_readonly_grants_and_concurrent_revocation(tmp_path, monkeypatch):
    from test_discovery_review import start
    from test_discovery_frontier import CODE, DAYS

    lane = start(tmp_path)
    svc, bot_id = lane.service, lane.bot_id
    accounts, trades = svc.data_dir/"accounts.json", svc.data_dir/"paper_trades.jsonl"
    accounts.write_text(json.dumps([dict(id="scope1", kind="mid_term", name="test")]))
    trade = dict(symbol="000001", account="mid_term", side="buy", quantity=100, price=10, timestamp="2026-01-06T10:00:00")
    trades.write_text(json.dumps(trade))
    before = lane.snapshot()
    projection = worker.portfolio_history(svc, bot_id, "scope1")
    assert projection["day"] == str(DAYS[1]) and set(projection["public_studies"]) == {CODE}
    assert projection["public_studies"][CODE]["verdict"] == "uncertain"
    assert set(projection["positions"]) == {"000001.SZ"} and lane.snapshot() == before
    assert "scope1" not in json.dumps(before) and trades.read_text() == json.dumps(trade)
    original = worker.portfolio_context
    calls = []
    def revoke(*a):
        calls.append(1)
        data = original(*a)
        lane.revoke()
        return data
    monkeypatch.setattr(worker, "portfolio_context", revoke)
    with svc.connect(write=True) as db:
        lane._book(db).control(paused=True)
    with pytest.raises(PermissionError):
        worker.portfolio_history(svc, bot_id, "scope1")
    assert not calls
    with svc.connect(write=True) as db:
        lane._book(db).control(paused=False)
    for _ in range(2):
        with pytest.raises(PermissionError):
            worker.portfolio_history(svc, bot_id, "scope1")
    assert calls == [1] and trades.read_text() == json.dumps(trade)


def test_watcher_waits_for_owner_resume_without_starting_or_replaying_jobs(tmp_path, monkeypatch):
    from trade_compass_agent.bots.discovery_review import ResearchControl, control_research
    service, cfg, args = setup(tmp_path)
    lane = worker.BotDiscovery(service, args.bot_id, worker.window(args.start, args.end, args.period))
    lane.snapshot()
    def switch(action, version):
        control_research(service, args.bot_id, ResearchControl(
            action=action, expected_revision=version, request_id="owner-control-"+action))
    switch("pause", 0)
    assert worker.run(service, cfg, args)["status"] == "paused"
    args.as_of, args.watch = None, True
    def resume(seconds):
        assert seconds == 30 and lane.snapshot()["used"] == 0
        switch("resume", 1)
    monkeypatch.setattr(worker.time, "sleep", resume)
    monkeypatch.setattr(worker.shadow, "capture", lambda *a, **kw: pytest.fail("cannot replay a missed day"))
    with pytest.raises(ValueError, match="错过"):
        worker.run(service, cfg, args)
    assert not lane.snapshot()["paused"] and lane.snapshot()["index"] == -1


@pytest.mark.parametrize("roll", [False, True])
def test_extend_settled_window_without_changing_bot_or_replaying_history(tmp_path, monkeypatch, roll):
    service, config, args = setup(tmp_path)
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    calls = []
    def complete(messages, *, tools):
        calls.append(json.loads(messages[1].content)["day"])
        return ChatCompletion(provider="codex", model="test", content=json.dumps(dict(selection=None, reason="无新证据")))
    original = worker.BotDiscovery
    class FakeLane(original):
        def __init__(self, *params):
            super().__init__(*params, factory=lambda _: SimpleNamespace(complete=complete))
    monkeypatch.setattr(worker, "BotDiscovery", FakeLane)
    args.extend_window = True
    with pytest.raises(ValueError, match="没有可延续"):
        worker.run(service, config, args)
    args.extend_window = False
    worker.run(service, config, args)
    old = original(service, args.bot_id, worker.window(args.start, args.end, args.period))
    longer = worker.window(args.start, date(2026, 1, 9), args.period)
    with pytest.raises(ValueError, match="全部观察"):
        worker._extend_window(service, args.bot_id, longer, date(2026, 1, 8))
    args.as_of = args.end
    worker.run(service, config, args)
    before = old.snapshot()
    with pytest.raises(ValueError, match="顺序推进"):
        worker._extend_window(service, args.bot_id, longer, date(2026, 1, 9))
    with pytest.raises(ValueError, match="财报期"):
        worker._extend_window(service, args.bot_id, longer.model_copy(update={"period":date(2025, 6, 30)}), date(2026, 1, 8))
    assert old.snapshot() == before
    args.extend_window = True
    if roll:
        args.period = date(2025, 12, 31)
        longer = longer.model_copy(update={"period": args.period})
    args.end = date(2026, 1, 9)
    args.as_of = date(2026, 1, 8)
    restarted = BotService(config.data_dir, config.memory_dir)
    result = worker.run(restarted, config, args)
    args.extend_window = False
    assert result == worker.run(restarted, config, args)
    assert calls == ["2026-01-06", "2026-01-07", "2026-01-08"]
    after = original(restarted, args.bot_id, longer).snapshot()
    assert after["plan"] == before["plan"] and after["events"][:len(before["events"])] == before["events"]
    assert len(after["window_history"]) == 1
    with pytest.raises(ValueError, match="plan changed"):
        old.snapshot()


def test_cross_period_requires_exact_receipt_and_keeps_only_comparable_quotes():
    before = public_feed(date(2026, 3, 31), date(2025, 12, 31))
    current = public_feed(date(2026, 4, 1), date(2026, 3, 31))
    code = "000001.SZ"
    before["finance"][code] = dict(NOTICE_DATE=before["day"], UPDATE_DATE=before["day"], SJLTZ=1)
    current["finance"][code] = dict(NOTICE_DATE="2026-04-02", UPDATE_DATE="2026-04-02", SJLTZ=-1)
    state = dict(topics={})
    with pytest.raises(ValueError):
        worker.shadow.observation(before, current, state, focus=[code])
    state["period_changes"] = {current["day"]: dict(before=before["day"], digest=worker.shadow._hash(before),
                                                   prior=before["period"], current=current["period"])}
    doc = worker.shadow.observation(before, current, state, focus=[code])[code]
    view = json.loads(doc["text"])
    assert view["前次财务"] is view["财务"] is None and view["前次"]["CLOSE_PRICE"] == 10
    before["market"][code]["CLOSE_PRICE"] = 11
    with pytest.raises(ValueError):
        worker.shadow.observation(before, current, state, focus=[code])


def test_review_changes_separates_same_period_revision_from_rollover():
    from trade_compass_agent.evaluation.discovery_lessons import review_changes
    code = "000001.SZ"
    first, last = "2026-04-01", "2026-04-03"
    state = dict(docs={})
    for day, profit in ((first, 12), (last, -4)):
        key = f"{day}/{code}"
        row = dict(SECUCODE=code, REPORTDATE="2025-12-31", NOTICE_DATE=first, UPDATE_DATE=day, SJLTZ=profit)
        state["docs"][key] = dict(subject=code, id=key, available=day, text=json.dumps({"财务": row}))
    def changes():
        packet = dict(subject=code, wake=dict(after=first), day=last)
        review_changes(state, packet)
        return packet.get("review_changes")
    assert changes()["same_period_revision"]["fields"] == ["SJLTZ"]
    row.update(REPORTDATE="2026-03-31")
    state["docs"][key]["text"] = json.dumps({"财务": row})
    assert changes() == dict(different_periods=["2025-12-31", "2026-03-31"])
    row.update(UPDATE_DATE="2026-04-04")
    state["docs"][key]["text"] = json.dumps({"财务": row})
    assert changes() is None


def test_retrospective_keeps_unseen_incomplete_and_missing_separate():
    from trade_compass_agent.evaluation.discovery_omissions import retrospective
    current = public_feed(date(2026, 1, 6), date(2025, 12, 31))
    codes = list(current["market"])
    day = current["day"]
    packets = [dict(day=day, subject="market", market={"before": "2026-01-05"}, summaries={"行业": []}),
               dict(day=day, subject="market", direction={"board": "行业"}, summaries={codes[0]: []}),
               dict(day=day, subject=codes[1]), dict(day=day, subject=codes[2])]
    items = [dict(day=day, subject=codes[2], expectation=dict(verdict="uncertain"))]
    future = {"2026-01-07": dict.fromkeys(codes, 1)}
    future["2026-01-07"][codes[0]] = 10
    rows = retrospective(current, packets, items, future)
    assert [rows[c]["stage"] for c in codes[:4]] == ["shown", "unfinished", "reviewed", "board_only"]
    assert rows[codes[0]]["excess"] == pytest.approx(9)
    del future["2026-01-07"][codes[1]]
    rows = retrospective(current, packets, items, future)
    assert rows[codes[1]]["change"] is None and rows[codes[0]]["excess"] is None
    with pytest.raises(ValueError):
        retrospective(current, packets, items, {day: {}})


def test_period_after_original_start_survives_restart_and_second_extension(tmp_path, monkeypatch):
    service, config, args = setup(tmp_path)
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    original = worker.BotDiscovery
    calls = []

    def complete(messages, *, tools):
        calls.append(json.loads(messages[1].content)["day"])
        return ChatCompletion(provider="codex", model="test", content=json.dumps(dict(selection=None, reason="无新证据")))

    class Lane(original):
        def __init__(self, *params):
            super().__init__(*params, factory=lambda _: SimpleNamespace(complete=complete))

    monkeypatch.setattr(worker, "BotDiscovery", Lane)
    args.start = args.as_of = date(2026, 3, 30)
    args.end = date(2026, 4, 1)
    args.period = date(2026, 3, 31)
    with pytest.raises(ValueError, match="首次观察"):
        worker.run(service, config, args)
    args.end = args.period
    args.period = date(2025, 12, 31)
    worker.run(service, config, args)
    args.as_of = args.end
    worker.run(service, config, args)
    root = config.data_dir / "discovery" / args.bot_id
    path = root / "2026-03-31.json"
    saved = path.read_bytes()
    args.period = args.end
    args.as_of = args.end = date(2026, 4, 1)
    args.extend_window = True
    altered = json.loads(saved)["data"]
    altered["captured"] = "changed"
    path.write_text(json.dumps(dict(data=altered, digest=worker.shadow._hash(altered))))
    with pytest.raises(ValueError, match="快照已改变"):
        worker.run(service, config, args)
    path.write_bytes(saved)
    for day in (1, 2):
        args.as_of = args.end = date(2026, 4, day)
        args.extend_window = True
        result = worker.run(service, config, args)
        args.extend_window = False
        service = BotService(config.data_dir, config.memory_dir)
        assert worker.run(service, config, args) == result
    assert path.read_bytes() == saved
    assert calls == ["2026-03-30", "2026-03-31", "2026-04-01", "2026-04-02"]


def test_continuous_restarts_from_original_arguments_and_waits_for_disclosure(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    args.start, args.end = date(2026, 3, 30), date(2026, 3, 31)
    args.period = date(2025, 12, 31)
    args.continuous = args.watch = True
    args.as_of = None
    original = worker.BotDiscovery
    calls = []

    def complete(messages, *, tools):
        calls.append(json.loads(messages[1].content)["day"])
        return ChatCompletion(provider="codex", model="test", content=json.dumps(dict(selection=None, reason="无新证据")))

    class Lane(original):
        def __init__(self, *params):
            super().__init__(*params, factory=lambda _: SimpleNamespace(complete=complete))

    class Waiting(Exception):
        pass

    monkeypatch.setattr(worker, "BotDiscovery", Lane)
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    monkeypatch.setattr(worker.shadow, "_report", lambda *a: {"x": dict(NOTICE_DATE="2026-04-02", UPDATE_DATE="2026-04-02")})
    monkeypatch.setattr(worker, "time", SimpleNamespace(sleep=lambda _: (_ for _ in ()).throw(Waiting())))
    for d in [args.start, args.end, date(2026, 4, 1), date(2026, 4, 2), date(2026, 4, 2)]:
        monkeypatch.setattr(worker, "datetime", SimpleNamespace(now=lambda zone: worker.shadow.datetime(
            d.year, d.month, d.day, 20, tzinfo=zone)))
        with pytest.raises(Waiting):
            worker.run(BotService(cfg.data_dir, cfg.memory_dir), cfg, args)
    assert calls == ["2026-03-30", "2026-03-31", "2026-04-01", "2026-04-02"]
    plan = worker.window(args.start, d, args.end, continuing=True)
    state = original(svc, args.bot_id, plan).snapshot()
    assert list(state["period_changes"]) == ["2026-04-02"]
    assert len(state["window_history"]) == 2


def test_unwatched_review_only_for_fresh_issuer_evidence(tmp_path):
    from trade_compass_agent.evaluation.discovery_lessons import revisit
    pair = [public_feed(date(2026, 1, n), date(2025, 9, 30)) for n in (6, 7)]
    day = pair[1]["day"]
    pair[1]["notices"]["new"] = dict(title="更正公告", notice_date=day, eiTime=day, codes=[dict(stock_code="000001")])
    for data in pair:
        (tmp_path / (data["day"] + ".json")).write_text(json.dumps(dict(data=data)))
    receipts = list(map(worker.shadow._hash, pair))
    topic = dict(status="closed", subject="000001.SZ", previous=dict(expectation=dict(verdict="risk")))
    packet = dict(day=day, market=dict(before=pair[0]["day"], receipts=receipts))
    state = dict(receipts=receipts, topics=dict(a=topic, b=dict(topic, subject="000002.SZ")))
    revisit(tmp_path, state, packet)
    only, = packet.pop("revisit")
    assert only["subject"] == topic["subject"] and only["articles"][0][0] == "new"
    topic["taken_over"] = True
    revisit(tmp_path, state, packet)
    assert "revisit" not in packet
