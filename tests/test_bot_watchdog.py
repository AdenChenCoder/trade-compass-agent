from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_mobile_pwa import HEADERS, pair_browser, pwa as pwa

from trade_compass_agent.bots import announcement_observations, announcement_review, observations, signal_observations, store
from trade_compass_agent.bots.models import Action, MessageInput, ResolveAttentionInput
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.config import AppConfig
from trade_compass_agent.data.announcements import Announcement
from trade_compass_agent.domain import AccountKind, Bar, PaperTrade
from trade_compass_agent.portfolio import JsonPaperPortfolio
from trade_compass_agent.web import bots_api


@pytest.fixture
def scene(tmp_path, monkeypatch):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    clock = SimpleNamespace(at=datetime(2026, 12, 2, 2, tzinfo=timezone.utc))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.at.astimezone(tz)

    for module in (store, observations, announcement_observations, announcement_review, signal_observations):
        monkeypatch.setattr(module, "datetime", Clock)
    service = BotService(config.data_dir, config.memory_dir)
    monkeypatch.setattr(bots_api, "service", lambda: service)
    return service, service.ensure_primary_bot(), config, clock


def authorize(service, bot_id, objective, trigger):
    service.send(bot_id, MessageInput(request_id=uuid4().hex, content=objective))
    service.finish(service.claim("coordinate"), Action(kind="create_responsibility", responsibility={
        "objective": objective, "trigger": trigger,
    }))
    card = next(card for card in service.snapshot(bot_id)["attentions"] if card["kind"] == "responsibility" and card["state"] == "open")
    service.resolve(bot_id, card["id"], ResolveAttentionInput(
        request_id=uuid4().hex, expected_revision=card["revision"], decision="approve",
    ))


def scan(service, bot_id, config):
    service.maintain(config=config)
    service.flush_outbox()
    return [card for card in service.snapshot(bot_id)["attentions"] if card["kind"] == "health_diagnostic"]


def test_aged_price_gap_is_scoped_deduplicated_and_reopened_on_new_failure(scene, client, monkeypatch):
    service, bot_id, config, clock = scene
    unavailable = {"000001", "600519"}
    monkeypatch.setattr(observations.MarketStack, "from_config", lambda _: object())

    def minute_bar(_, symbol, **_kwargs):
        if symbol in unavailable:
            raise OSError("provider details must stay private")
        return Bar(symbol, clock.at, 6, 6, 6, 6, 100, source="fixture")

    monkeypatch.setattr(observations, "read_verified_minute_bar", minute_bar)
    for symbol in sorted(unavailable):
        authorize(service, bot_id, "观察价格", {"kind": "price_condition", "symbol": symbol,
                                             "comparison": "price_above", "threshold": 10})

    observations.maintain_price_observers(service, config=config)
    first_failure = clock.at
    clock.at += timedelta(hours=23, minutes=58)
    observations.maintain_price_observers(service, config=config)
    assert scan(service, bot_id, config) == []
    unavailable.remove("000001")
    clock.at += timedelta(minutes=7)
    observations.maintain_price_observers(service, config=config)
    reopened = BotService(config.data_dir, config.memory_dir)
    card, = scan(reopened, bot_id, config)
    route = f"/api/bots/{bot_id}"
    issue, = card["payload"]["diagnostics"]
    assert issue["title"].endswith("600519") and issue["since"] == first_failure.isoformat()
    assert client.get(f"{route}/why?event={issue['event_id']}").json()["records"][0]["evidence"]["reason"] == "quote_unavailable"

    clock.at += timedelta(minutes=5)
    assert scan(service, bot_id, config) == [card]
    history = client.get(route).json()["messages"]
    notice, = [entry for entry in history if entry.get("metadata", {}).get("attention_id") == card["id"]]
    assert not notice["metadata"].get("notify") and "provider details" not in str(card)

    unavailable.clear()
    observations.maintain_price_observers(service, config=config)
    clock.at += timedelta(minutes=5)
    finished, = scan(service, bot_id, config)
    assert finished["state"] == "superseded" and finished["payload"] == card["payload"]
    assert reopened.claim("coordinate") is None and reopened.claim("work") is None

    unavailable.add("600519")
    observations.maintain_price_observers(service, config=config)
    clock.at += timedelta(days=1, minutes=5)
    observations.maintain_price_observers(service, config=config)
    next_card, = [item for item in scan(service, bot_id, config) if item["state"] == "open"]
    assert next_card["id"] != card["id"]
    url = f"{route}/attentions/{next_card['id']}/resolve"
    receipt = {"request_id": uuid4().hex, "expected_revision": next_card["revision"], "decision": "approve"}
    assert client.post(url, json={**receipt, "decision": "answer", "answer": "改成别的证券"}).status_code == 422
    result = client.post(url, json=receipt)
    assert result.status_code == 200 and result.json()["state"] == "recorded"
    assert client.post(url, json=receipt).json() == result.json()
    clock.at += timedelta(minutes=5)
    assert not any(item["state"] == "open" for item in scan(service, bot_id, config))
    assert service.claim("coordinate") is None and service.claim("work") is None


def test_missed_check_does_not_report_when_provider_recovers(scene, monkeypatch):
    service, bot_id, config, clock = scene
    monkeypatch.setattr(observations.MarketStack, "from_config", lambda _: object())
    monkeypatch.setattr(observations, "read_verified_minute_bar",
                        lambda _, symbol, **_kwargs: Bar(symbol, clock.at, 6, 6, 6, 6, 100, source="fixture"))
    authorize(service, bot_id, "观察价格", {"kind": "price_condition", "symbol": "000001",
                                         "comparison": "price_above", "threshold": 10})
    observations.maintain_price_observers(service, config=config)
    clock.at += timedelta(hours=30)
    observations.maintain_price_observers(service, config=config)
    clock.at += timedelta(days=1, minutes=5)
    assert scan(service, bot_id, config) == []
    assert any(row["evidence"].get("reason") == "missed_check" for row in service.why(bot_id)["records"])


def test_grouped_diagnostic_tracks_partial_recovery_without_losing_acknowledgement(scene, pwa, monkeypatch):
    service, bot_id, config, clock = scene
    unavailable = {"000001", "600519"}
    monkeypatch.setattr(observations.MarketStack, "from_config", lambda _: object())

    def minute_bar(_, symbol, **_kwargs):
        if symbol in unavailable:
            raise OSError("unavailable fixture")
        return Bar(symbol, clock.at, 6, 6, 6, 6, 100, source="fixture")

    monkeypatch.setattr(observations, "read_verified_minute_bar", minute_bar)
    for symbol in sorted(unavailable):
        authorize(service, bot_id, "观察价格", {"kind": "price_condition", "symbol": symbol,
                                             "comparison": "price_above", "threshold": 10})

    def check_all(service, advance):
        clock.at += advance
        observations.maintain_price_observers(service, config=config)
        return scan(service, bot_id, config)

    assert check_all(service, timedelta()) == []
    original, = check_all(service, timedelta(days=1, minutes=5))
    keys = {item["title"].split()[-1]: item["key"] for item in original["payload"]["diagnostics"]}
    assert keys.keys() == unavailable
    unavailable.remove("000001")
    reopened = BotService(config.data_dir, config.memory_dir)
    partial, = check_all(reopened, timedelta(minutes=5))
    assert partial["id"] == original["id"] and partial["payload"] == original["payload"]
    assert partial["state"] == "open" and partial["revision"] == original["revision"] + 1
    assert partial["resolution"]["diagnostic_pending_keys"] == [keys["600519"]]

    pair_browser(pwa)
    _, _, _, phone, desktop = pwa
    path = f"/bots/{bot_id}"
    phone_view = phone.get(f"/mobile/v1{path}", headers=HEADERS).json()
    assert partial in phone_view["attentions"] and partial in desktop.get(f"/api{path}").json()["attentions"]
    ack_path = f"/mobile/v1{path}/attentions/{partial['id']}/resolve"
    request = {"decision": "approve", "request_id": uuid4().hex, "expected_revision": partial["revision"]}
    reply = phone.post(ack_path, json=request, headers=HEADERS)
    assert reply.status_code == 200 and reply.json()["state"] == "recorded"
    acknowledged, = check_all(reopened, timedelta(minutes=5))
    assert acknowledged["state"] == "resolved"
    assert acknowledged["resolution"]["diagnostic_pending_keys"] == [keys["600519"]]

    unavailable.clear()
    settled, = check_all(reopened, timedelta(minutes=5))
    assert settled["state"] == "resolved" and settled["payload"] == original["payload"]
    assert settled["resolution"] == {**acknowledged["resolution"], "diagnostic_pending_keys": []}
    assert phone.post(ack_path, json=request, headers=HEADERS).json() == reply.json()
    assert [m["content"] for m in reopened.snapshot(bot_id)["messages"] if "满 24 小时" in m["content"]] == [original["question"]]
    assert check_all(reopened, timedelta(minutes=5)) == [settled]

    unavailable.add("000001")
    assert check_all(reopened, timedelta(minutes=5)) == [settled]
    current, = [item for item in check_all(reopened, timedelta(days=1, minutes=5)) if item["state"] == "open"]
    assert current["id"] != original["id"]
    assert [item["title"].split()[-1] for item in current["payload"]["diagnostics"]] == ["000001"]
    assert reopened.claim("coordinate") is None and reopened.claim("work") is None


def test_unreadable_signal_log_recovers_even_without_new_signals(scene):
    service, bot_id, config, clock = scene
    authorize(service, bot_id, "信号到期观察", {"kind": "signal_review", "horizons": [1]})
    clock.at = clock.at.replace(hour=8)
    audit = config.data_dir / "audit.jsonl"
    audit.write_text("未能读取的信号账本\n")
    signal_observations.maintain_signal_observers(service, config=config)
    assert scan(service, bot_id, config) == []
    clock.at += timedelta(days=1, minutes=5)
    reopened = BotService(config.data_dir, config.memory_dir)
    signal_observations.maintain_signal_observers(reopened, config=config)
    card, = scan(reopened, bot_id, config)
    assert card["state"] == "open" and "信号账本" in card["payload"]["diagnostics"][0]["detail"]
    audit.write_text("")
    clock.at += timedelta(minutes=5)
    signal_observations.maintain_signal_observers(reopened, config=config)
    updated, = scan(reopened, bot_id, config)
    assert updated["state"] == "superseded" and updated["id"] == card["id"]


def test_expired_announcement_retry_reports_only_when_aged_and_withdraws_with_holding(scene, monkeypatch):
    service, bot_id, config, clock = scene
    config = replace(config, data_provider="auto")
    holdings = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    holdings.record(PaperTrade(symbol="000001", account=AccountKind.MIXED, side="buy", quantity=100, price=10,
                               timestamp=clock.at - timedelta(days=1), reason="固定验收持仓"))
    authorize(service, bot_id, "核对持仓公告", {"kind": "holding_announcements", "review_documents": True})
    notices = [Announcement("AN209912312345678901", date(2026, 12, 2), "公告基线")]
    monkeypatch.setattr(announcement_observations, "recent_announcements", lambda _symbol, **_kwargs: list(notices))
    announcement_observations.maintain_announcement_observers(service, config=config)
    clock.at += timedelta(minutes=15)
    notices.insert(0, Announcement("AN209912312345678902", date(2026, 12, 2), "补充公告", ("001002008",)))
    announcement_observations.maintain_announcement_observers(service, config=config)
    clock.at += timedelta(minutes=1)
    abandoned = service.claim("assessment")
    assert abandoned
    clock.at += timedelta(minutes=1)
    assert scan(service, bot_id, config) == []
    clock.at += timedelta(minutes=1)
    abandoned_again = service.claim("assessment")
    assert abandoned_again and abandoned_again["event"]["id"] == abandoned["event"]["id"]
    clock.at += timedelta(minutes=1)
    assert scan(service, bot_id, config) == []
    clock.at += timedelta(days=1, minutes=5)
    reopened = BotService(config.data_dir, config.memory_dir)
    with reopened.connect(write=True) as db:
        db.execute("INSERT INTO bot_model_cooldowns VALUES(?,?)", (reopened._model_scope(config),
                                                                  (clock.at + timedelta(minutes=10)).isoformat()))
    assert scan(reopened, bot_id, config) == []
    clock.at += timedelta(minutes=10)
    card, = scan(reopened, bot_id, config)
    issue, = card["payload"]["diagnostics"]
    assert issue["title"] == "000001 持仓公告研判"
    assert reopened.why(bot_id, event_id=issue["event_id"])["records"][0]["evidence"]["announcements"]
    assert not reopened.claim("assessment")
    assert all(run["status"] == "timed_out" for run in reopened.snapshot(bot_id)["runs"] if run["purpose"] == "assessment")

    holdings.record(PaperTrade(symbol="000001", account=AccountKind.MIXED, side="sell", quantity=100, price=10,
                               timestamp=clock.at, reason="结束验收持仓"))
    announcement_observations.maintain_announcement_observers(reopened, config=config)
    clock.at += timedelta(minutes=5)
    updated, = scan(reopened, bot_id, config)
    assert updated["id"] == card["id"] and updated["state"] == "superseded"


def test_subscription_belongs_to_original_work_and_settles_on_verified_result(scene, monkeypatch):
    service, bot_id, config, clock = scene
    monkeypatch.setattr(observations.MarketStack, "from_config", lambda _: object())
    monkeypatch.setattr(observations, "read_verified_minute_bar",
                        lambda _, symbol, **_kwargs: Bar(symbol, clock.at, 12, 12, 12, 12, 100, source="fixture"))
    service.send(bot_id, MessageInput(request_id=uuid4().hex, content="研究观察事件"))
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="事件跟踪", objective="核实观察结果"))
    claim = service.claim("work")
    work_id = claim["work"]["id"]
    service.finish(claim, Action(kind="wait", text="等待新事件"))
    authorize(service, bot_id, "订阅该项工作", {"kind": "work_events", "work_id": work_id, "symbols": ["000001"]})
    authorize(service, bot_id, "观察价格", {"kind": "price_condition", "symbol": "000001",
                                         "comparison": "price_above", "threshold": 10})
    observations.maintain_price_observers(service, config=config)
    assert scan(service, bot_id, config) == []
    clock.at += timedelta(days=1, minutes=5)
    card, = scan(service, bot_id, config)
    issue, = card["payload"]["diagnostics"]
    assert issue["title"] == "事件跟踪" and issue["work_id"] == work_id
    claim = service.claim("work")
    assert claim["work"]["id"] == work_id and claim["event_batch"]
    assert service.read_work_events(claim)["events"]
    service.finish(claim, Action(kind="finish_work", text="这批核对已完成"), verification={"status": "complete"})
    clock.at += timedelta(minutes=5)
    updated, = scan(service, bot_id, config)
    assert updated["state"] == "superseded" and updated["id"] == card["id"]
