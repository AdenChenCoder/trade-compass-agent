from datetime import datetime, timedelta, timezone
import json
from secrets import token_urlsafe
from types import SimpleNamespace
from uuid import uuid4

import http_ece
import pytest
import requests

from trade_compass_agent.bots import observations, runtime, store, suspension_alerts, suspension_observations
from trade_compass_agent.bots.models import Action, MessageInput, ResolveAttentionInput
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.config import AppConfig
from trade_compass_agent.data.suspensions import SuspensionGap, SuspensionListing, SuspensionNotice
from trade_compass_agent.domain import AccountKind, PaperTrade
from trade_compass_agent.mobile import task_push
from trade_compass_agent.mobile.pairing import DeviceStore
from trade_compass_agent.mobile.push import PushStore
from trade_compass_agent.ops.notifications import JsonNotificationStore
from trade_compass_agent.portfolio import JsonPaperPortfolio
from trade_compass_agent.portfolio.accounts import AccountStore
from trade_compass_agent.web import api, bots_api
from test_mobile_pwa import subscription


@pytest.fixture
def scene(tmp_path, monkeypatch):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sina")
    clock = SimpleNamespace(at=datetime(2026, 12, 2, 2, tzinfo=timezone.utc), calls=[], data={})

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.at.astimezone(tz)

    def read(venue, day, **_params):
        clock.calls.append((venue, day))
        cases = clock.data.get(venue, [])
        if isinstance(cases, Exception):
            raise cases
        url = f"https://www.{venue}se.cn/notices"
        return SuspensionListing(venue, day, url, tuple(SuspensionNotice(venue, code, start, end, day, url)
                                                       for (code, start, end) in cases), ())

    for module in (observations, runtime, store, suspension_observations):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(suspension_observations, "read_market_suspensions", read)
    service = BotService(config.data_dir, config.memory_dir)
    AccountStore(config.data_dir / "accounts.json")
    monkeypatch.setattr(bots_api, "service", lambda: service)
    return service, service.ensure_primary_bot(), config, clock


def card(service, bot, account=None):
    old = {item["id"] for item in service.snapshot(bot)["attentions"]}
    service.send(bot, MessageInput(request_id=uuid4().hex, content="请持续盯着我的持仓股停牌情况"))
    service.finish(service.claim("coordinate"), Action(kind="create_responsibility", responsibility={
        "objective": "观察停牌", "trigger": {"kind": "holding_suspension", "account": account},
    }))
    created, = [item for item in service.snapshot(bot)["attentions"] if item["id"] not in old]
    assert created["title"] == "确认观察持仓股停牌"
    return created


def approve(client, route, proposal):
    return client.post(f"{route}/attentions/{proposal['id']}/resolve", json=ResolveAttentionInput(
        request_id=uuid4().hex, expected_revision=proposal["revision"], decision="approve").model_dump(mode="json"))


def trade(config, clock, symbol, *, account="short_stock", side="buy"):
    JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl").record(PaperTrade(
        symbol=symbol, account=AccountKind(account), side=side, quantity=100, price=10,
        timestamp=clock.at - timedelta(days=1) if side == "buy" else clock.at, reason="隔离持仓",
    ))


def tick(service, config, clock):
    suspension_observations.maintain_suspension_observers(service, config=config)
    service.flush_outbox()
    clock.at += timedelta(minutes=1)


def test_sustained_suspension_source_failure_is_diagnosed_and_empty_listing_clears_it(scene, client):
    service, bot, config, clock = scene
    route = f"/api/bots/{bot}"
    trade(config, clock, "601091")
    trade(config, clock, "000001")
    ledger = (config.data_dir / "paper_trades.jsonl").read_bytes()
    assert approve(client, route, card(service, bot)).status_code == 200
    clock.data["sh"] = SuspensionGap("source_unavailable")
    first_failure = clock.at

    def diagnose(service):
        service.maintain(config=config)
        service.flush_outbox()
        return [item for item in client.get(route).json()["attentions"] if item["kind"] == "health_diagnostic"]

    tick(service, config, clock)
    assert diagnose(service) == []
    clock.at = first_failure + timedelta(days=1, minutes=5)
    reopened = BotService(config.data_dir, config.memory_dir)
    assert diagnose(reopened) == []  # The symptom still needs a new observation after restart.
    clock.at += timedelta(minutes=5)
    tick(reopened, config, clock)
    diagnostic, = diagnose(reopened)
    issue, = diagnostic["payload"]["diagnostics"]
    assert issue["title"].endswith("601091") and issue["since"] == first_failure.isoformat()
    records = client.get(f"{route}/why", params={"event": issue["event_id"]}).json()["records"]
    assert records[0]["evidence"]["reason"] == "suspension_source_unavailable"
    notice, = [entry for entry in client.get(route).json()["messages"]
               if entry.get("metadata", {}).get("attention_id") == diagnostic["id"]]
    assert not notice["metadata"].get("notify")
    assert reopened.claim("coordinate") is None and reopened.claim("work") is None

    clock.at += timedelta(minutes=5)
    tick(reopened, config, clock)
    assert diagnose(reopened) == [diagnostic]
    clock.data["sh"] = []
    clock.at += timedelta(minutes=5)
    tick(reopened, config, clock)
    settled, = diagnose(reopened)
    assert settled["id"] == diagnostic["id"] and settled["state"] == "superseded"
    assert settled["payload"] == diagnostic["payload"]
    events = client.get(f"{route}/why", params={"date": clock.at.date().isoformat()}).json()["events"]
    assert any(row["reason"] == "suspension_coverage_unconfirmed" for row in events)
    assert (config.data_dir / "paper_trades.jsonl").read_bytes() == ledger


def test_suspension_diagnostic_leaves_pending_after_holding_is_sold(scene, client):
    service, bot, config, clock = scene
    route = f"/api/bots/{bot}"
    trade(config, clock, "601091")
    assert approve(client, route, card(service, bot)).status_code == 200
    tick(service, config, clock)
    clock.at += timedelta(days=1)
    tick(service, config, clock)
    service.maintain(config=config)
    assert not any(item["kind"] == "health_diagnostic" for item in service.snapshot(bot)["attentions"])

    clock.data["sh"] = SuspensionGap("source_unavailable")
    tick(service, config, clock)
    clock.at += timedelta(days=1, minutes=5)
    tick(service, config, clock)
    service.maintain(config=config)
    diagnostic, = [item for item in service.snapshot(bot)["attentions"] if item["kind"] == "health_diagnostic"]
    assert diagnostic["state"] == "open"

    trade(config, clock, "601091", side="sell")
    clock.at += timedelta(minutes=5)
    tick(service, config, clock)
    service.maintain(config=config)
    settled, = [item for item in service.snapshot(bot)["attentions"] if item["kind"] == "health_diagnostic"]
    assert settled["state"] == "superseded" and settled["id"] == diagnostic["id"]


def test_holding_suspension_replay_marks_the_missing_session_without_refetching_after_close(scene, client):
    service, bot, config, clock = scene
    clock.at = clock.at.replace(hour=3, minute=30)
    trade(config, clock, "601091")
    route = f"/api/bots/{bot}"
    assert approve(client, route, card(service, bot)).status_code == 200
    tick(service, config, clock)
    assert len(clock.calls) == 1
    clock.at = clock.at.replace(hour=7, minute=30)
    tick(BotService(config.data_dir, config.memory_dir), config, clock)
    result = client.get(f"{route}/why", params={"date": "2026-12-02"})
    assert result.status_code == 200, result.text
    (gap,) = [event for event in result.json()["events"] if event.get("reason") == "missed_check"]
    assert gap["trading_gaps"] == [{"starts_at": "2026-12-02T13:00:00+08:00", "ends_at": "2026-12-02T15:00:00+08:00"}]
    assert len(clock.calls) == 1


@pytest.mark.parametrize("venue", ["sh", "sz", "bj"])
def test_holding_observation_logs_both_intraday_bulletins_separately(scene, client, monkeypatch, venue):
    from test_exchange_suspension_listings import (
        bse_source, bulletin, bulletin_body, bulletin_page, sh_page, sz_bulletin, sz_bulletin_page, sz_page,
    )
    from trade_compass_agent.data import suspensions

    service, bot, config, clock = scene
    route = f"/api/bots/{bot}"
    trade(config, clock, {"sh": "601091", "sz": "001381", "bj": "920229"}[venue])

    if venue == "bj":
        _, docs = bse_source(monkeypatch, ("10时01分00秒", "10时11分00秒"), ("13时03分00秒", "13时13分00秒"))
        expected_links = set(docs)
    elif venue == "sh":
        first, second = bulletin(1), bulletin(2)
        bodies = {first["id"]: bulletin_body(first, "10时01分", "10时11分"),
                  second["id"]: bulletin_body(second, "13时03分", "13时13分")}

        def source(_url, *, params, **_kwargs):
            report = params["sqlId"]
            response = (sh_page() if report == "GW_PL_JYTS_TFPXX" else bulletin_page(second, first)
                        if report == "SSE_PZLSTP_LBYCX" else bodies[params["id"]])
            return SimpleNamespace(status_code=200, json=lambda: response)

        expected_links = {f"https://www.sse.com.cn/disclosure/announcement/tradingsuspension/index_article_detail.shtml?id={row['id']}"
                          for row in (first, second)}
    else:
        first = sz_bulletin(623683, "10时01分00秒", "10时11分00秒")
        second = sz_bulletin(623684, "13时03分00秒", "13时13分00秒")

        def source(_url, **_kwargs):
            return SimpleNamespace(status_code=200, json=sz_page)

        monkeypatch.setattr(suspensions.requests, "post", lambda *_a, **_kw: SimpleNamespace(
            status_code=200, json=lambda: sz_bulletin_page(second, first)))
        expected_links = {row["docpuburl"].replace("http://", "https://") for row in (first, second)}

    if venue != "bj":
        monkeypatch.setattr(suspensions, "rate_limit_domain", lambda url: None)
        monkeypatch.setattr(suspensions.requests, "get", source)
    monkeypatch.setattr(suspension_observations, "read_market_suspensions", suspensions.read_market_suspensions)
    assert approve(client, route, card(service, bot)).status_code == 200
    tick(service, config, clock)
    tick(service, config, clock)
    clock.at = clock.at.replace(minute=11)
    tick(service, config, clock)
    clock.at = clock.at.replace(hour=5, minute=3)
    reopened = BotService(config.data_dir, config.memory_dir)
    tick(reopened, config, clock)
    tick(reopened, config, clock)
    records = client.get(f"{route}/why").json()["records"]
    hits = [item for item in records if item["outcome"] == "would_notify"]
    assert len(hits) == 2 and all(item["notified_at"] is None for item in hits)
    assert {item["evidence"]["suspension"]["source_url"] for item in hits} == expected_links
    assert any(item["outcome"] == "suspension_ended" for item in records)


def test_ask_approve_and_replay_keeps_confirmed_halts_and_coverage_distinct(scene, client):
    service, bot, config, clock = scene
    route = f"/api/bots/{bot}"
    for code in ("603030", "000698", "920079", "159501"):
        trade(config, clock, code)
    clock.data["sh"] = [("603030", clock.at - timedelta(days=1), None), ("688059", clock.at, None)]
    ledger = config.data_dir / "paper_trades.jsonl"
    previous = ledger.read_bytes()
    proposal = card(service, bot)
    tick(service, config, clock)
    assert clock.calls == [] and not service.why(bot)["records"]
    assert approve(client, route, proposal).status_code == 200
    conversations = service.snapshot(bot)["messages"]
    tick(service, config, clock)
    snapshot = client.get(f"{route}/why").json()
    rule, = snapshot["rules"]
    assert rule["suspension_scope"] == {"state": "holding", "symbols": 3, "unconfirmed": 2}
    assert rule["hits"] == 1 and rule["valid_records"] == 1
    by_symbol = {item["evidence"]["symbol"]: item for item in snapshot["records"]}
    assert set(by_symbol) == {"603030", "000698", "920079"}
    match = by_symbol["603030"]
    assert match["outcome"] == "would_notify" and match["notified_at"] is None
    assert match["evidence"]["suspension"]["starts_at"] == "2026-12-01T02:00:00+00:00"
    assert by_symbol["000698"]["observed_at"] is None
    assert by_symbol["000698"]["evidence"]["reason"] == "suspension_coverage_unconfirmed"
    assert by_symbol["920079"]["evidence"]["reason"] == "suspension_coverage_unconfirmed"
    trace = client.get(f"{route}/why?event={match['event_id']}").json()["trace"]
    assert trace["dispositions"] == [match] and trace["mandates"][0]["revision"] == 1
    assert any(item["id"] == proposal["id"] for item in trace["attentions"])
    assert {event["id"] for event in client.get(f"{route}/why?date=2026-12-02").json()["events"]} >= {match["event_id"]}
    reopened = BotService(config.data_dir, config.memory_dir)
    tick(reopened, config, clock)
    assert reopened.why(bot)["records"] == snapshot["records"]
    assert reopened.snapshot(bot)["messages"] == conversations
    assert reopened.claim("coordinate") is None and reopened.claim("work") is None
    assert ledger.read_bytes() == previous


def test_same_episode_recovers_from_gap_and_leaves_scope_when_sold(scene, client):
    service, bot, config, clock = scene
    route = f"/api/bots/{bot}"
    trade(config, clock, "603030")
    trade(config, clock, "000698", account="mid_term")
    proposal = card(service, bot, "short_stock")
    assert proposal["payload"]["risk_scope"]["account_id"] == "short_stock"
    assert approve(client, route, proposal).status_code == 200
    episode = [("603030", clock.at - timedelta(days=1), None)]
    clock.data["sh"] = episode
    tick(service, config, clock)
    clock.data["sh"] = SuspensionGap("source_unavailable")
    tick(service, config, clock)
    assert service.why(bot)["records"][0]["evidence"]["reason"] == "suspension_source_unavailable"
    clock.data["sh"] = episode
    tick(service, config, clock)
    assert service.why(bot)["records"][0]["outcome"] == "suspension_still_observed"
    assert service.why(bot)["rules"][0]["hits"] == 1
    assert {venue for venue, _ in clock.calls} == {"sh"}
    trade(config, clock, "603030", side="sell")
    before = list(clock.calls)
    tick(service, config, clock)
    result = service.why(bot)
    assert clock.calls == before and result["rules"][0]["suspension_scope"]["state"] == "empty"
    assert result["records"][0]["outcome"] == "suspension_holding_removed"
    clock.at = datetime(2026, 12, 5, 2, tzinfo=timezone.utc)
    tick(service, config, clock)
    assert service.why(bot)["records"][0]["outcome"] == "market_closed" and clock.calls == before


def test_sale_while_listing_is_read_fences_the_previous_position(scene, client, monkeypatch):
    service, bot, config, clock = scene
    route = f"/api/bots/{bot}"
    trade(config, clock, "603030")
    assert approve(client, route, card(service, bot)).status_code == 200
    clock.data["sh"] = [("603030", clock.at - timedelta(days=1), None)]
    reader = suspension_observations.read_market_suspensions

    def change(venue, day, **kwargs):
        listing = reader(venue, day, **kwargs)
        trade(config, clock, "603030", side="sell")
        return listing

    monkeypatch.setattr(suspension_observations, "read_market_suspensions", change)
    tick(service, config, clock)
    result = service.why(bot)
    assert result["records"][0]["evidence"]["reason"] == "suspension_holdings_changed"
    assert not any(item["outcome"] == "would_notify" for item in result["records"])
    tick(service, config, clock)
    assert service.why(bot)["rules"][0]["suspension_scope"]["state"] == "empty"


def alerts(client, route, rule, action="request"):
    return client.post(f"{route}/responsibilities/{rule['id']}/alerts", json={
        "action": action, "expected_revision": rule["revision"], "request_id": uuid4().hex,
    })


def enable_alerts(scene, client, *, overlapping=False):
    service, bot, config, clock = scene
    route = f"/api/bots/{bot}"
    trade(config, clock, "603030")
    assert approve(client, route, card(service, bot)).status_code == 200
    if overlapping:
        assert approve(client, route, card(service, bot, "short_stock")).status_code == 200
    rules = service.why(bot)["rules"]
    assert all(alerts(client, route, rule).json()["detail"]["code"] == "suspension_replay_required" for rule in rules)
    start = clock.at
    clock.at += timedelta(days=7)
    tick(service, config, clock)
    assert all(alerts(client, route, rule).json()["detail"]["code"] == "suspension_replay_required" for rule in rules)
    clock.data["sh"] = [("603030", start - timedelta(days=1), None)]
    tick(service, config, clock)
    approval_ids = set()
    for rule in rules:
        request = alerts(client, route, rule)
        assert request.status_code == 200, request.text
        card_id = request.json()["attention_id"]
        permission = next(item for item in service.snapshot(bot)["attentions"] if item["id"] == card_id)
        assert permission["payload"]["suspension_alert"] and not any(row["alerts_enabled"] for row in service.why(bot)["rules"] if row["id"] == rule["id"])
        assert approve(client, route, permission).status_code == 200
        approval_ids.add(card_id)
    tick(service, config, clock)
    assert not any(item["metadata"].get("suspension_alert_event") for item in service.snapshot(bot)["messages"])
    clock.data["sh"] = [("603030", clock.at, None)]
    suspension_observations.maintain_suspension_observers(service, config=config)
    pending = [item for item in service.why(bot)["records"] if item["outcome"] == "suspension_alert_queued"]
    assert {item["evidence"]["approval_id"] for item in pending} == approval_ids
    return route, pending


def test_overlapping_approvals_publish_once_after_uncertain_conversation_write(scene, client, monkeypatch):
    service, bot, config, clock = scene
    route, pending = enable_alerts(scene, client, overlapping=True)
    original = service.sessions.append_once

    def unacknowledged(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("crash after conversation write")

    with monkeypatch.context() as stopped:
        stopped.setattr(service.sessions, "append_once", unacknowledged)
        service.flush_outbox()
    clock.at += timedelta(seconds=20)
    reopened = BotService(config.data_dir, config.memory_dir)
    reopened.flush_outbox()
    reopened.flush_outbox()
    delivered, = [item for item in reopened.snapshot(bot)["messages"] if item["metadata"].get("suspension_alert_event")]
    delivered_id = delivered["metadata"]["suspension_alert_event"]
    seen = {item["event_id"]: reopened.why(bot, event_id=item["event_id"])["records"][0] for item in pending}
    assert {item["outcome"] for item in seen.values()} == {"suspension_alert_published", "suspension_alert_merged"}
    assert seen[delivered_id]["notified_at"] == delivered["timestamp"]
    trace = client.get(f"{route}/why?event={delivered_id}").json()["trace"]
    approval_id = seen[delivered_id]["evidence"]["approval_id"]
    assert trace["mandates"][0]["grant_id"] == approval_id
    assert next(item for item in trace["attentions"] if item["id"] == approval_id)["resolution"]["applied"]["suspension_alerts"] == "enabled"
    notices = JsonNotificationStore(config.data_dir / "notifications.jsonl").events()
    assert [item["event_id"] for item in notices if str(item["event_id"]).startswith(suspension_alerts.EVENT_PREFIX)] == [suspension_alerts.EVENT_PREFIX + delivered_id]
    notice, = [item for item in api.notifications_payload(config, 20) if item.bot_observation_kind == "suspension"]
    assert notice.bot_observation_event_id == delivered_id and notice.bot_id == bot
    assert reopened.suspension_target(delivered_id) == {"bot_id": bot, "observation_event_id": delivered_id}
    assert suspension_alerts.deadline(reopened, delivered_id) is not None
    for rule in reopened.why(bot)["rules"]:
        assert alerts(client, route, rule, "revoke").status_code == 200
    assert suspension_alerts.deadline(reopened, delivered_id) is None
    assert reopened.suspension_target(delivered_id)["observation_event_id"] == delivered_id


@pytest.mark.parametrize(("end_after", "ttl", "provider_status"), [(90, 30, 429), (150, 60, 201)])
def test_phone_retention_uses_current_and_original_suspension_expiry(scene, client, monkeypatch,
                                                            end_after, ttl, provider_status):
    service, bot, config, clock = scene
    monkeypatch.setattr(BotService, "_notify_external_im_reminder", lambda *_a, **_kw: None)
    monkeypatch.setattr(task_push, "time", SimpleNamespace(time=lambda: clock.at.timestamp()))
    directory = config.data_dir / "mobile"
    devices = DeviceStore(directory)
    device = devices.claim(devices.create_invitation()["invitation"], "隔离浏览器", token_urlsafe(32))
    device_id = device["device_id"]
    devices.approve(device_id, device["verification_code"])
    mobile = PushStore(directory, "https://computer.example")
    private, auth, subscribed = subscription()
    mobile.subscribe(device_id, subscribed)
    mobile.tasks.set_enabled(device_id, True)
    _, (bulletin,) = enable_alerts(scene, client)
    event = bulletin["event_id"]
    started = clock.at
    original = started + timedelta(seconds=120)
    end = started + timedelta(seconds=end_after)
    service.flush_outbox()
    assert suspension_alerts.deadline(service, event) == original.timestamp()
    notifications = JsonNotificationStore(config.data_dir / "notifications.jsonl")
    saved = notifications.path.read_bytes()
    alert = [entry for entry in notifications.events() if entry["event_id"] == f"bot-suspension:{event}"]
    assert len(alert) == 1
    mobile.tasks.reconcile(alert, devices)

    clock.at += timedelta(minutes=1)
    clock.data["sh"] = [("603030", started, end)]
    suspension_observations.maintain_suspension_observers(service, config=config)
    history = service.why(bot)["records"]
    assert history[0]["evidence"]["suspension"]["ends_at"] == end.isoformat()
    original_record, = [entry for entry in history if entry["event_id"] == event]
    assert original_record["evidence"]["suspension"]["ends_at"] is None
    assert original_record["evidence"]["alert_expires_at"] == original.isoformat()
    deliveries = []

    def receive(_session, url, **kwargs):
        payload = json.loads(http_ece.decrypt(kwargs["data"], private_key=private, auth_secret=auth, version="aes128gcm"))
        assert url == subscribed["endpoint"] and kwargs["headers"]["Topic"] == payload["id"]
        assert payload == {"id": payload["id"], "kind": "bot_attention", "title": "Norel Bot 消息",
                           "body": "投资幕僚有一条新消息。打开 Norel 查看。"}
        deliveries.append(int(kwargs["headers"]["ttl"]))
        response = requests.Response()
        response.status_code = provider_status
        return response

    monkeypatch.setattr(requests.Session, "post", receive)

    def validity(event_id):
        reopened = BotService(config.data_dir, config.memory_dir)
        return suspension_alerts.deadline(reopened, event_id)

    assert mobile.tasks.dispatch_one(devices, suspension_deadline=validity)
    assert deliveries == [ttl]
    first = mobile.tasks.status(device_id)["last_task"]
    clock.at += timedelta(seconds=30)
    reopened = PushStore(directory, "https://computer.example")
    retried = provider_status == 429
    assert reopened.tasks.dispatch_one(devices, suspension_deadline=validity) == retried
    assert deliveries == [ttl]
    assert reopened.tasks.status(device_id)["last_task"]["status"] == ("cancelled" if retried else "accepted")
    assert reopened.tasks.bot_target_for_delivery(device_id, first["id"]) == ("suspension_target", event)
    assert service.suspension_target(event)["observation_event_id"] == event
    assert notifications.path.read_bytes() == saved


@pytest.mark.parametrize(("cancel", "outcome"), [
    ("revoke", "revoked"), ("sell", "out_of_scope"), ("expire", "expired"), ("source", "unconfirmed"),
])
def test_unpublished_alert_must_still_be_due_and_authorized(scene, client, cancel, outcome):
    service, bot, config, clock = scene
    route, pending = enable_alerts(scene, client)
    record, = pending
    if cancel == "revoke":
        assert alerts(client, route, service.why(bot)["rules"][0], "revoke").status_code == 200
    elif cancel == "sell":
        trade(config, clock, "603030", side="sell")
    elif cancel == "expire":
        clock.at = clock.at.replace(hour=4, minute=0)
    else:
        clock.at += timedelta(minutes=1)
        clock.data["sh"] = []
        suspension_observations.maintain_suspension_observers(service, config=config)
    reopened = BotService(config.data_dir, config.memory_dir)
    reopened.flush_outbox()
    result, = reopened.why(bot, event_id=record["event_id"])["records"]
    assert result["outcome"] == f"suspension_alert_{outcome}" and result["notified_at"] is None
    assert not any(item["metadata"].get("suspension_alert_event") for item in reopened.snapshot(bot)["messages"])
