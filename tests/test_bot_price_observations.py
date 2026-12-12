from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe
from threading import Barrier, Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from trade_compass_agent.bots import observations, store
from trade_compass_agent.bots.models import (
    Action, Capabilities, ControlInput, CreateBot, MessageInput, PriceAlertChange, ResolveAttentionInput,
)
from trade_compass_agent.bots.runtime import BotExecutor, BotSupervisor
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.config import AppConfig
from trade_compass_agent.domain import Bar
from trade_compass_agent.runtime.loop import AgentLoop
from trade_compass_agent.runtime.types import TurnResponse
from trade_compass_agent.web import bots_api


@pytest.fixture
def scene(tmp_path, monkeypatch):
    cfg = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    market = SimpleNamespace(config=cfg, at=datetime(2026, 12, 2, 2, tzinfo=timezone.utc),
                             price=10.0, source="fixture", age=0, calls=[], failure=False, received_symbol=None)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return market.at.astimezone(tz)

    def bars(symbol, *, timeframe, limit):
        market.calls.append((symbol, timeframe, limit))
        if market.failure:
            raise RuntimeError("private provider error")
        price = market.price
        when = market.at.astimezone(observations.SHANGHAI).replace(tzinfo=None) - timedelta(seconds=market.age)
        return [Bar(market.received_symbol or symbol, when, price, price, price, price, 100, source=market.source)]

    market.provider = SimpleNamespace(get_bars=bars)
    monkeypatch.setattr(observations.MarketStack, "from_config", lambda *_: market)
    monkeypatch.setattr(observations, "datetime", Clock)
    monkeypatch.setattr("trade_compass_agent.bots.runtime.datetime", Clock)
    monkeypatch.setattr(store, "datetime", Clock)
    service = BotService(cfg.data_dir, cfg.memory_dir)
    return service, service.ensure_primary_bot(), market


def proposal(*, comparison="price_above", threshold=10, symbol="000001"):
    return {"objective": "观察价格", "trigger": {
        "kind": "price_condition", "symbol": symbol, "comparison": comparison, "threshold": threshold,
    }}


def add(service, bot_id, **options):
    service.send(bot_id, MessageInput(request_id=uuid4().hex, content="请长期观察这个价格条件"))
    service.finish(service.claim("coordinate"), Action(kind="create_responsibility", responsibility=proposal(**options)))
    card = next(card for card in service.snapshot(bot_id)["attentions"] if card["state"] == "open")
    service.resolve(bot_id, card["id"], ResolveAttentionInput(
        request_id=uuid4().hex, expected_revision=card["revision"], decision="approve",
    ), actor="web")
    resolved = next(item for item in service.snapshot(bot_id)["attentions"] if item["id"] == card["id"])
    return {"id": resolved["resolution"]["applied"]["responsibility_id"]}


def tick(service, market, *, minutes=1):
    observations.maintain_price_observers(service, config=market.config)
    market.at += timedelta(minutes=minutes)


def test_approval_baseline_and_rearm_survive_restart(scene):
    service, bot_id, market = scene
    service.send(bot_id, MessageInput(request_id=uuid4().hex, content="观察000001，达到或超过10元"))
    service.finish(service.claim("coordinate"), Action(kind="create_responsibility", responsibility=proposal()))
    card = service.snapshot(bot_id)["attentions"][0]
    assert card["payload"]["trigger"]["threshold"] == 10
    tick(service, market)
    assert service.why(bot_id)["records"] == [] and market.calls == []
    resolution = ResolveAttentionInput(request_id=uuid4().hex, decision="approve", expected_revision=card["revision"])
    assert service.resolve(bot_id, card["id"], resolution, actor="web")["attention_state"] == "resolved"
    tick(service, market)
    hit = service.why(bot_id)["records"][0]
    assert hit["outcome"] == "would_notify" and hit["evidence"]["price"] == 10
    assert hit["observed_at"] and hit["analyzed_at"] is None and hit["notified_at"] is None
    assert hit["evidence"]["price_as_of"].endswith("+08:00")
    reopened = BotService(market.config.data_dir, market.config.memory_dir)
    tick(reopened, market)
    assert reopened.why(bot_id)["records"] == [hit]
    market.failure = True
    tick(reopened, market)
    tick(reopened, market)
    market.failure = False
    tick(reopened, market)
    market.price = 9.8
    tick(reopened, market)
    market.price = 10.02
    tick(reopened, market)
    recs = reopened.why(bot_id)["records"]
    assert [r["outcome"] for r in recs] == ["would_notify", "not_matched", "still_matched", "observation_gap", "would_notify"]
    assert recs[3]["observed_at"] is None and recs[3]["evidence"]["reason"] == "quote_unavailable"
    assert reopened.why(bot_id, event_id=hit["event_id"])["records"] == [hit]
    assert reopened.claim("coordinate") is None and reopened.claim("work") is None
    assert len(reopened.snapshot(bot_id)["attentions"]) == 1


@pytest.mark.parametrize("initial_reply", [
    '<tool_call>\n<function=bot_decide>\n{"symbol":"600519","threshold":59}\n</function>\n</tool_call>',
    "确认卡已经发放，请点击批红。",
])
def test_missing_coordinator_action_recovers_price_card_from_user_request(scene, client, monkeypatch, initial_reply):
    service, _, market = scene
    bot = service.create(CreateBot(request_id=uuid4().hex, name="只读行情 Bot", instructions="观察阈值",
                                  capabilities={name: name == "market_data" for name in Capabilities.model_fields}))["id"]
    monkeypatch.setattr(bots_api, "service", lambda: service)
    path = f"/api/bots/{bot}"
    request = "请长期观察 000001（平安银行），分钟价格达到或高于人民币 10 元时只记录。请发确认卡。"
    assert client.post(path + "/messages", json={"request_id": uuid4().hex, "content": request}).status_code == 202
    monkeypatch.setattr(AgentLoop, "from_config", lambda *a, **k: SimpleNamespace(
        run_turn=lambda *a, **k: TurnResponse("stub", initial_reply),
    ))
    condition = {"kind": "price_condition", "symbol": "000001", "comparison": "price_above", "threshold": 10}
    reviews = []

    def classify(config, text, instructions, cancelled):
        assert text == request and initial_reply not in instructions
        assert "价格观察规则" in instructions and not cancelled()
        reviews.append(text)
        return condition

    monkeypatch.setattr(BotExecutor, "_review_user_request", staticmethod(classify))
    reopened = BotService(market.config.data_dir, market.config.memory_dir)
    BotExecutor(market.config, reopened).execute(reopened.claim("coordinate"))
    snapshot = client.get(path).json()
    (card,) = snapshot["attentions"]
    assert card["payload"]["trigger"] == condition and card["state"] == "open"
    assert reviews == [request] and snapshot["responsibilities"] == [] and snapshot["work"] == []
    assert initial_reply not in [message["content"] for message in snapshot["messages"]]
    tick(reopened, market, minutes=0)
    assert market.calls == []
    approval = client.post(path + f"/attentions/{card['id']}/resolve", json={
        "request_id": uuid4().hex, "expected_revision": card["revision"], "decision": "approve",
    })
    assert approval.status_code == 200, approval.text
    tick(BotService(market.config.data_dir, market.config.memory_dir), market)
    (record,) = client.get(path + "/why").json()["records"]
    assert record["outcome"] == "would_notify" and record["evidence"]["condition"] == condition
    assert len(market.calls) == 1 and record["notified_at"] is None


@pytest.mark.parametrize(("scene_kind", "result", "initial_reply", "expected_text"), [
    ("ambiguous", {"kind": "price_unsupported"}, "确认卡已发。", "请确认要持续观察的单只证券"),
    ("explanation", {"kind": "reply"}, "观察是按设定条件记录。", "观察是按设定条件记录。"),
    ("chat", {"kind": "reply"}, "你好。", "你好。"),
    ("unparsed", {"kind": "reply"}, "<tool_call>无法解析</tool_call>", "本轮处理未完成"),
    ("unresolved", {"kind": "reply"}, "<tool_call>未形成委托</tool_call>", "本轮处理未完成"),
])
def test_price_reply_recovery_keeps_non_actions_out_of_the_ledger(
    scene, client, monkeypatch, scene_kind, result, initial_reply, expected_text,
):
    service, _, market = scene
    bot = service.create(CreateBot(request_id=uuid4().hex, name="隔离 Bot", instructions="只值守授权范围",
        capabilities={name: name == "market_data" for name in Capabilities.model_fields},
    ))["id"]
    monkeypatch.setattr(bots_api, "service", lambda: service)
    path = f"/api/bots/{bot}"
    request = {"explanation": "请告诉我价格观察是什么意思", "chat": "你好"}.get(scene_kind, "长期观察 000001 的价格")
    assert client.post(path + "/messages", json={"request_id": uuid4().hex, "content": request}).status_code == 202
    monkeypatch.setattr(AgentLoop, "from_config", lambda *a, **k: SimpleNamespace(
        run_turn=lambda *a, **k: TurnResponse("stub", initial_reply),
    ))
    reviews = []

    def classify(*_args):
        reviews.append(result)
        return result

    monkeypatch.setattr(BotExecutor, "_review_user_request", staticmethod(classify))
    BotExecutor(market.config, service).execute(service.claim("coordinate"))
    snapshot = client.get(path).json()
    assert snapshot["attentions"] == [] and snapshot["responsibilities"] == [] and snapshot["work"] == []
    assert expected_text in snapshot["messages"][-1]["content"]
    assert "<tool_call>" not in snapshot["messages"][-1]["content"]
    assert reviews == [result]


@pytest.mark.parametrize(("source", "age", "symbol", "reason"), [
    ("sample", 0, None, "sample_quote"),
    ("fixture", 121, None, "stale_quote"),
    ("fixture", 0, "600519", "quote_symbol_mismatch"),
])
def test_unusable_quote_is_a_gap_and_baseline_recovers(scene, source, age, symbol, reason):
    service, bot_id, market = scene
    add(service, bot_id, comparison="price_below")
    market.source, market.age, market.received_symbol = source, age, symbol
    tick(service, market)
    record = service.why(bot_id)["records"][0]
    assert record["outcome"] == "observation_gap" and record["evidence"]["reason"] == reason
    assert "price" not in record["evidence"]
    market.source, market.age, market.received_symbol = "fixture", 0, None
    tick(service, market)
    assert service.why(bot_id)["records"][0]["outcome"] == "would_notify"


def test_clock_uses_actual_wake_and_never_guesses_missed_hits(scene):
    service, bot_id, market = scene
    market.at = market.at.replace(hour=1, minute=15)
    add(service, bot_id)
    tick(service, market)
    preopen = service.why(bot_id)["records"][0]
    assert preopen["outcome"] == "market_closed" and preopen["evidence"]["market_phase"] == "pre_open"
    assert market.calls == []
    market.at = market.at.replace(hour=4, minute=15)
    tick(service, market)
    closed, gap, _ = service.why(bot_id)["records"]
    assert market.calls == []
    assert closed["evidence"]["market_phase"] == "midday_break"
    assert gap["evidence"]["reason"] == "missed_check"
    assert gap["evidence"]["scheduled_for"] == "2026-12-02T01:30:00+00:00"
    assert gap["evidence"]["actual_wake_at"] == "2026-12-02T04:15:00+00:00"
    market.at = market.at.replace(hour=5, minute=0)
    tick(service, market)
    assert service.why(bot_id)["records"][0]["outcome"] == "would_notify"
    market.at = datetime(2026, 12, 5, 2, tzinfo=timezone.utc)
    tick(service, market)
    closed, gap = service.why(bot_id)["records"][:2]
    assert closed["evidence"]["market_phase"] == "holiday_closed" and gap["evidence"]["reason"] == "missed_check"
    assert len(market.calls) == 1


@pytest.mark.parametrize("paused", [False, True])
def test_date_replay_finds_cross_day_gap_after_lunch_boundary(scene, client, monkeypatch, paused):
    service, bot_id, market = scene
    market.at = datetime(2026, 12, 3, 3, 30, tzinfo=timezone.utc)
    add(service, bot_id)
    tick(service, market)
    if paused:
        market.at = market.at.replace(hour=6, minute=0)
        service.control(bot_id, ControlInput(action="pause_autonomy", request_id=uuid4().hex, expected_revision=1))
        market.at = datetime(2026, 12, 7, 4, tzinfo=timezone.utc)
        service.control(bot_id, ControlInput(action="resume_autonomy", request_id=uuid4().hex, expected_revision=2))
    market.at = datetime(2026, 12, 7, 7, 30, tzinfo=timezone.utc)
    reopened = BotService(market.config.data_dir, market.config.memory_dir)
    monkeypatch.setattr(bots_api, "service", lambda: reopened)
    tick(reopened, market)
    tick(reopened, market)
    path = f"/api/bots/{bot_id}/why"

    def gaps(day):
        result = client.get(path, params={"date": day})
        assert result.status_code == 200, result.text
        return [e for e in result.json()["events"] if e.get("reason") == "missed_check"]

    (thursday,) = gaps("2026-12-03")
    assert thursday["trading_gaps"] == [{"starts_at": "2026-12-03T13:00:00+08:00",
                                        "ends_at": f"2026-12-03T{14 if paused else 15}:00:00+08:00"}]
    friday = gaps("2026-12-04")
    if paused:
        assert friday == []
    else:
        (friday_gap,) = friday
        assert friday_gap["id"] == thursday["id"]
        assert friday_gap["trading_gaps"] == [
            {"starts_at": "2026-12-04T09:30:00+08:00", "ends_at": "2026-12-04T11:30:00+08:00"},
            {"starts_at": "2026-12-04T13:00:00+08:00", "ends_at": "2026-12-04T15:00:00+08:00"},
        ]
    assert not gaps("2026-12-05") and not gaps("2026-12-06")
    (monday,) = gaps("2026-12-07")
    assert len(monday["trading_gaps"]) == (1 if paused else 2)
    assert monday["id"] == thursday["id"] and monday["market_phase"] == "post_close"
    assert monday["scheduled_for"] == "2026-12-03T03:31:00+00:00"
    assert monday["actual_wake_at"] == "2026-12-07T07:30:00+00:00"
    detail = client.get(path, params={"event": monday["id"]}).json()
    (observation,) = detail["trace"]["dispositions"]
    assert observation["observed_at"] is None and observation["notified_at"] is None
    assert observation["evidence"]["gap_intervals"] == monday["gap_intervals"]
    assert len(market.calls) == 1


def test_lunch_break_without_overdue_trading_keeps_the_normal_closed_record(scene):
    service, bot_id, market = scene
    market.at = market.at.replace(hour=3, minute=30)
    add(service, bot_id)
    tick(service, market)
    market.at = market.at.replace(hour=4, minute=45)
    tick(service, market)
    closed, baseline = service.why(bot_id)["records"]
    assert closed["outcome"] == "market_closed" and closed["evidence"]["market_phase"] == "midday_break"
    assert baseline["outcome"] == "would_notify" and len(market.calls) == 1


def test_one_quote_per_symbol_and_no_publication_by_a_stale_worker(scene, monkeypatch):
    service, bot_id, market = scene
    obsolete = add(service, bot_id)
    current = add(service, bot_id, comparison="price_below", threshold=10.5)
    original = market.provider.get_bars
    def close_during_read(*args, **kwargs):
        service.control(bot_id, ControlInput(request_id=uuid4().hex, expected_revision=1,
                        action="end_responsibility", target_id=obsolete["id"]))
        return original(*args, **kwargs)

    monkeypatch.setattr(market.provider, "get_bars", close_during_read)
    tick(service, market)
    assert len(market.calls) == 1
    assert [r["responsibility_id"] for r in service.why(bot_id)["records"]] == [current["id"]]


def test_concurrent_checks_publish_one_replay_entry(scene, monkeypatch):
    service, bot_id, market = scene
    add(service, bot_id)
    barrier = Barrier(2)
    original = market.provider.get_bars

    def read(*args, **kwargs):
        barrier.wait(timeout=5)
        return original(*args, **kwargs)

    monkeypatch.setattr(market.provider, "get_bars", read)
    with ThreadPoolExecutor(2) as pool:
        tasks = [pool.submit(observations.maintain_price_observers, service, config=market.config) for _ in range(2)]
        for task in tasks:
            task.result(timeout=10)
    assert len(market.calls) == 2 and len(service.why(bot_id)["records"]) == 1


def test_supervisor_observes_without_a_model_and_keeps_other_ticks_available(scene, monkeypatch):
    service, bot_id, market = scene
    add(service, bot_id)
    config = replace(market.config, llm=replace(market.config.llm, provider="disabled"))
    started, release = Event(), Event()
    original = market.provider.get_bars

    def slow_quote(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(market.provider, "get_bars", slow_quote)
    supervisor = BotSupervisor(config)
    monkeypatch.setattr(supervisor.executor, "execute", lambda *_: pytest.fail("price observation started a model"))
    try:
        supervisor.tick()
        assert started.wait(5)
        supervisor.tick()
        assert service.why(bot_id)["records"] == []
        release.set()
        supervisor.observation.result(timeout=5)
        assert service.why(bot_id)["records"][0]["outcome"] == "would_notify"
    finally:
        release.set()
        supervisor.stop()


def test_replay_window_and_bot_scope(scene, client, monkeypatch):
    from trade_compass_agent.web import bots_api

    service, bot_id, market = scene
    monkeypatch.setattr(bots_api, "service", lambda: service)
    route = f"/api/bots/{bot_id}/why"
    assert client.get(route).json() == {"window_days": 7, "records": [], "next_before": None, "rules": []}
    with pytest.raises(ValidationError, match="threshold"):
        Action(kind="create_responsibility", responsibility=proposal(threshold=0))
    add(service, bot_id)
    for minute in range(55):
        market.price = 10.1 if minute % 2 else 9.9
        tick(service, market)
    page = client.get(route).json()
    remainder = client.get(route, params={"before": page["next_before"]}).json()
    assert len(page["records"]) == 50 and len(remainder["records"]) == 5
    assert page["records"][-1]["seq"] > remainder["records"][0]["seq"]
    market.at += timedelta(days=8)
    assert client.get(route).json()["records"] == []
    event_id = page["records"][0]["event_id"]
    assert client.get(route, params={"event": event_id}).json()["records"] == [page["records"][0]]
    other = BotService(market.config.data_dir, market.config.memory_dir, owner_id="other")
    other_id = other.ensure_primary_bot()
    with pytest.raises(BotError, match="找不到"):
        other.why(bot_id)
    with pytest.raises(BotError, match="找不到"):
        other.why(other_id, event_id=event_id)


def test_mobile_replay_requires_device_approval(scene, monkeypatch):
    from fastapi.testclient import TestClient

    from trade_compass_agent.mobile.api import create_mobile_app
    from trade_compass_agent.mobile.identity import load_or_create_identity
    from trade_compass_agent.mobile.pairing import DeviceStore

    service, bot_id, market = scene
    monkeypatch.setenv("TRADE_COMPASS_DATA_DIR", str(market.config.data_dir))
    monkeypatch.setenv("TRADE_COMPASS_MEMORY_DIR", str(market.config.memory_dir))
    directory = market.config.data_dir / "mobile"
    devices = DeviceStore(directory)
    mobile = TestClient(create_mobile_app(market.config, devices, load_or_create_identity(directory)), base_url="https://computer")
    route = f"/mobile/v1/bots/{bot_id}/why"
    assert mobile.get(route).status_code == 401
    secret = token_urlsafe(32)
    device = devices.claim(devices.create_invitation()["invitation"], "验收设备", secret)
    headers = {"Authorization": f"Bearer {secret}"}
    assert mobile.get(route, headers=headers).status_code == 403
    devices.approve(device["device_id"], device["verification_code"])
    message = mobile.post(f"/mobile/v1/bots/{bot_id}/messages", headers=headers, json={
        "request_id": uuid4().hex, "content": "长期观察 000001，达到 10 元就记一笔",
    })
    assert message.status_code == 202
    service.finish(service.claim("coordinate"), Action(kind="create_responsibility", responsibility=proposal()))
    card = service.snapshot(bot_id)["attentions"][0]
    assert service.snapshot(bot_id)["responsibilities"] == []
    approved = mobile.post(f"/mobile/v1/bots/{bot_id}/attentions/{card['id']}/resolve", headers=headers, json={
        "request_id": uuid4().hex, "expected_revision": card["revision"], "decision": "approve",
    })
    assert approved.status_code == 200
    tick(service, market)
    assert service.why(bot_id)["records"][0]["outcome"] == "would_notify"
    assert mobile.get(route, headers=headers).json() == service.why(bot_id)


def test_alert_approval_only_delivers_new_crossings_and_recovers_the_outbox(scene, client, monkeypatch):
    from trade_compass_agent.web import bots_api

    service, bot_id, market = scene
    monkeypatch.setattr(bots_api, "service", lambda: service)
    rule_id = add(service, bot_id)["id"]
    route = f"/api/bots/{bot_id}/responsibilities/{rule_id}/alerts"
    why = f"/api/bots/{bot_id}/why"
    req = {"request_id": uuid4().hex, "expected_revision": 1, "action": "request"}
    tick(service, market)
    assert client.post(route, json=req).json()["detail"]["code"] == "observation_review_required"
    market.at += timedelta(days=7)
    tick(service, market)
    requested = client.post(route, json=req)
    assert requested.status_code == 200
    card_id = requested.json()["attention_id"]
    assert client.post(route, json=req).json() == requested.json()
    assert client.post(route, json={**req, "request_id": uuid4().hex}).json()["attention_id"] == card_id
    assert not client.get(why).json()["rules"][0]["alerts_enabled"]
    card = next(item for item in service.snapshot(bot_id)["attentions"] if item["id"] == card_id)
    assert card["payload"]["condition"]["threshold"] == 10
    assert card["payload"]["valid_records"] > 0
    approve = ResolveAttentionInput(request_id=uuid4().hex, decision="approve", expected_revision=card["revision"])
    with pytest.raises(BotError, match="桌面 Web"):
        service.resolve(bot_id, card_id, approve, actor="cli")
    assert client.post(f"/api/bots/{bot_id}/attentions/{card_id}/resolve", json=approve.model_dump(mode="json")).status_code == 200
    assert client.get(why).json()["rules"][0]["alerts_enabled"]
    assert client.get(why).json()["rules"][0]["revision"] == 2
    tick(service, market)
    assert not any(r["outcome"] == "alert_queued" for r in client.get(why).json()["records"])

    market.price = 9.9
    tick(service, market)
    market.price = 10.1
    tick(service, market)
    entry = client.get(why).json()["records"][0]
    assert entry["outcome"] == "alert_queued" and entry["notified_at"] is None
    assert entry["evidence"]["approval_id"] == card_id
    append = service.sessions.append_once

    def interrupted(*args, **kwargs):
        append(*args, **kwargs)
        raise OSError("acknowledgement lost after writing the chat")

    with monkeypatch.context() as stopped:
        stopped.setattr(service.sessions, "append_once", interrupted)
        service.flush_outbox()
    assert client.get(why).json()["records"][0]["notified_at"] is None
    market.at += timedelta(minutes=1)
    reopened = BotService(service.data_dir, service.memory_dir)
    reopened.flush_outbox()
    delivered = reopened.why(bot_id, event_id=entry["event_id"])["records"][0]
    assert delivered["outcome"] == "alert_delivered" and delivered["notified_at"] and delivered["analyzed_at"] is None
    tick(reopened, market)
    msgs = [m for m in reopened.snapshot(bot_id)["messages"] if m.get("metadata", {}).get("observation_event_id")]
    assert [m["metadata"]["observation_event_id"] for m in msgs] == [entry["event_id"]]

    revoke = {"request_id": uuid4().hex, "expected_revision": 2, "action": "revoke"}
    assert client.post(route, json=revoke).json()["state"] == "observing"
    market.price = 9.9
    tick(reopened, market)
    market.price = 10.1
    tick(reopened, market)
    assert reopened.why(bot_id)["records"][0]["outcome"] == "would_notify"
    assert not reopened.why(bot_id)["rules"][0]["alerts_enabled"]
    assert reopened.claim("coordinate") is None and reopened.claim("work") is None


@pytest.mark.parametrize(("source", "quote_age"), [("fixture", 30), ("fixture", 60), ("sina", -20), ("akshare", -20)])
def test_price_alert_leaves_quotes_at_or_before_approval_in_replay(scene, client, monkeypatch, source, quote_age):
    service, bot_id, market = scene
    monkeypatch.setattr(bots_api, "service", lambda: service)
    responsibility_id = add(service, bot_id)["id"]
    market.price = 9.9
    tick(service, market)
    market.at += timedelta(days=7)
    tick(service, market)
    path = f"/api/bots/{bot_id}"
    alert = client.post(f"{path}/responsibilities/{responsibility_id}/alerts", json={
        "request_id": uuid4().hex, "expected_revision": 1, "action": "request",
    })
    alert.raise_for_status()
    card_id = alert.json()["attention_id"]
    market.source = source
    if source != "fixture":
        market.at += timedelta(seconds=10)
    approval = client.post(f"{path}/attentions/{card_id}/resolve", json={
        "request_id": uuid4().hex, "expected_revision": 1, "decision": "approve",
    })
    approval.raise_for_status()
    granted_at = market.at

    market.at += timedelta(seconds=30)
    market.age = quote_age
    market.price = 10.1
    tick(service, market)
    service.flush_outbox()
    delayed = client.get(f"{path}/why").json()["records"][0]
    quoted_at = datetime.fromisoformat(delayed["evidence"]["price_as_of"])
    assert granted_at < datetime.fromisoformat(delayed["observed_at"])
    if source == "fixture":
        assert quoted_at <= granted_at
    else:
        assert quoted_at - timedelta(minutes=1) <= granted_at < quoted_at
    assert delayed["outcome"] == "would_notify" and delayed["notified_at"] is None
    assert "approval_id" not in delayed["evidence"]

    market.age = 0
    tick(service, market)
    market.price = 9.9
    tick(service, market)
    market.price = 10.15
    tick(service, market)
    service = BotService(market.config.data_dir, market.config.memory_dir)
    service.flush_outbox()
    service.flush_outbox()
    (delivery,) = [row for row in client.get(path).json()["messages"] if row["metadata"].get("observation_event_id")]
    event_id = delivery["metadata"]["observation_event_id"]
    assert event_id != delayed["event_id"] and delivery["metadata"]["approval_id"] == card_id
    (delivered,) = client.get(f"{path}/why", params={"event": event_id}).json()["records"]
    assert delivered["outcome"] == "alert_delivered" and delivered["notified_at"]
    assert datetime.fromisoformat(delivered["evidence"]["price_as_of"]) > granted_at
    assert not (market.config.data_dir / "paper_trades.jsonl").exists()


@pytest.mark.parametrize(("case", "minute_end"), [
    ("legacy_pending", False), ("legacy_published", False), ("valid_then_revoked", False),
    ("legacy_pending", True), ("legacy_published", True), ("valid_then_revoked", True),
])
def test_price_outbox_rechecks_original_approval_without_rewriting_history(scene, client, monkeypatch, case, minute_end):
    service, bot_id, market = scene
    monkeypatch.setattr(bots_api, "service", lambda: service)
    rid = add(service, bot_id)["id"]
    market.price = 9.5
    tick(service, market)
    market.at += timedelta(days=7)
    tick(service, market)
    path = f"/api/bots/{bot_id}"
    endpoint = f"{path}/responsibilities/{rid}/alerts"
    alert = client.post(endpoint, json={"request_id": uuid4().hex, "action": "request", "expected_revision": 1})
    alert.raise_for_status()
    card = alert.json()["attention_id"]
    if minute_end:
        market.at += timedelta(seconds=10)
        market.source = "sina"
    client.post(f"{path}/attentions/{card}/resolve", json={
        "request_id": uuid4().hex, "expected_revision": 1, "decision": "approve",
    }).raise_for_status()

    market.at += timedelta(seconds=30)
    market.price = 10.1
    with monkeypatch.context() as legacy:
        if case != "valid_then_revoked":
            market.age = -20 if minute_end else 60
            legacy.setattr(observations, "price_observed_after_approval", lambda *_: True)
        elif minute_end:
            market.at += timedelta(minutes=1)
            market.age = -20
        observations.maintain_price_observers(service, config=market.config)
        queued = client.get(f"{path}/why").json()["records"][0]
        assert queued["outcome"] == "alert_queued" and queued["notified_at"] is None
        if case == "legacy_published":
            append = service.sessions.append_once

            def interrupt_after_write(*args, **kwargs):
                append(*args, **kwargs)
                raise OSError("lost acknowledgement after writing to the conversation")

            legacy.setattr(service.sessions, "append_once", interrupt_after_write)
            service.flush_outbox()
            assert client.get(f"{path}/why").json()["records"][0]["notified_at"] is None

    market.at += timedelta(seconds=10)
    if case == "valid_then_revoked":
        revoke = client.post(endpoint, json={"request_id": uuid4().hex, "action": "revoke", "expected_revision": 2})
        revoke.raise_for_status()
    service = BotService(market.config.data_dir, market.config.memory_dir)
    service.flush_outbox()
    service.flush_outbox()
    (restored,) = client.get(f"{path}/why", params={"event": queued["event_id"]}).json()["records"]
    delivered = case != "legacy_pending"
    assert restored["outcome"] == ("alert_delivered" if delivered else "would_notify")
    assert bool(restored["notified_at"]) == delivered
    assert restored["evidence"] == queued["evidence"]
    notices = [m for m in client.get(path).json()["messages"] if m["metadata"].get("observation_event_id")]
    assert len(notices) == int(delivered)
    if delivered:
        assert notices[0]["message_id"] == f"price-alert:{queued['event_id']}"


def test_alert_approval_checks_evidence_and_current_bot_revision(scene):
    service, bot_id, market = scene
    rule_id = add(service, bot_id)["id"]
    market.at += timedelta(days=7)
    market.source = "sample"
    tick(service, market)
    req = PriceAlertChange(request_id=uuid4().hex, expected_revision=1, action="request")
    with pytest.raises(BotError, match="有效行情"):
        service.change_price_alerts(bot_id, rule_id, req)
    market.source = "fixture"
    tick(service, market)
    card_id = service.change_price_alerts(bot_id, rule_id, req)["attention_id"]
    service.control(bot_id, ControlInput(request_id=uuid4().hex, expected_revision=1, action="pause_autonomy"))
    card = next(item for item in service.snapshot(bot_id)["attentions"] if item["id"] == card_id)
    approval = ResolveAttentionInput(request_id=uuid4().hex, decision="approve", expected_revision=card["revision"])
    with pytest.raises(BotError):
        service.resolve(bot_id, card_id, approval, actor="mobile_pwa")
    assert not service.why(bot_id)["rules"][0]["alerts_enabled"]
