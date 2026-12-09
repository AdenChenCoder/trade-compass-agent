from datetime import timedelta
import json
from uuid import uuid4

import pytest

from test_bot_price_observations import add, scene as scene, tick
from test_bot_work_event_subscriptions import subscribe, work
from trade_compass_agent.bots import price_analysis, runtime, store
from trade_compass_agent.bots.models import PriceAlertChange, PriceAnalysisChange, ResolveAttentionInput
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.web import bots_api


def request(service, bot, rule, action="request", revision=1, generation=None):
    if generation is None:
        generation = next(item["analysis"]["generation"] for item in service.why(bot)["rules"] if item["id"] == rule)
    return service.change_price_analysis(bot, rule, PriceAnalysisChange(
        request_id=uuid4().hex, expected_revision=revision, expected_generation=generation, action=action,
    ))


def approve(service, bot, attention_id):
    service.resolve(bot, attention_id, ResolveAttentionInput(
        request_id=uuid4().hex, expected_revision=1, decision="approve",
    ), actor="web")


def mature(service, market):
    market.price = 9.5
    tick(service, market)
    market.at += timedelta(days=7)
    tick(service, market)


def model_reply(monkeypatch, choose):
    monkeypatch.setattr(runtime, "datetime", store.datetime)
    monkeypatch.setattr(runtime.BotExecutor, "_review_user_request", staticmethod(choose))


def analysis_hits(service, bot):
    return [row for row in service.why(bot)["records"] if "price_analysis" in row]


def test_dual_grants_and_price_analysis_report_use_the_same_verified_hits(scene, monkeypatch, client):
    service, bot, market = scene
    monkeypatch.setattr(bots_api, "service", lambda: service)
    first = add(service, bot)["id"]
    second = add(service, bot, threshold=10.2)["id"]
    with pytest.raises(BotError) as exc:
        request(service, bot, first)
    assert exc.value.code == "observation_review_required"
    mature(service, market)
    response = client.post(f"/api/bots/{bot}/responsibilities/{first}/price-analysis", json={
        "request_id": uuid4().hex, "expected_revision": 1, "expected_generation": 0, "action": "request",
    })
    response.raise_for_status()
    first_card = response.json()["attention_id"]
    assert service.why(bot)["rules"][0]["analysis"]["can_request"]
    approve(service, bot, first_card)
    approve(service, bot, request(service, bot, second)["attention_id"])
    alert = service.change_price_alerts(bot, first, PriceAlertChange(
        request_id=uuid4().hex, expected_revision=1, action="request",
    ))
    approve(service, bot, alert["attention_id"])
    rule = next(item for item in service.why(bot)["rules"] if item["id"] == first)
    assert rule["alerts_enabled"] and rule["analysis"]["enabled"]
    assert not analysis_hits(service, bot) and service.claim("assessment", config=market.config) is None

    market.at += timedelta(seconds=1)
    market.price = 10.3
    tick(service, market)
    hits = analysis_hits(service, bot)
    assert len(hits) == 2 and all(row["price_analysis"]["state"] == "pending" for row in hits)
    assert len({row["price_analysis"]["id"] for row in hits}) == 1
    assert all(row["analyzed_at"] is None for row in hits)
    service.flush_outbox()
    assert next(row for row in analysis_hits(service, bot) if row["responsibility_id"] == first)["notified_at"]

    service = BotService(market.config.data_dir, market.config.memory_dir)
    market.price = 10.1
    payloads = []

    def choose(_config, text, _instructions, _cancelled):
        payloads.append(json.loads(text))
        return {"focus": "check_crossing"}

    model_reply(monkeypatch, choose)
    claim = service.claim("assessment", config=market.config)
    assert claim and claim["event"]["kind"] == "price_analysis"
    runtime.BotExecutor(market.config, service).execute(claim)
    assert len(payloads) == 1 and payloads[0]["symbol"] == "000001"
    assert len(market.calls) == 4   # initial, repeat after seven days, crossing, fresh follow-up
    results = {row["responsibility_id"]: row for row in analysis_hits(service, bot)}
    assert results[first]["price_analysis"]["quote"]["qualifies"] is True
    assert results[second]["price_analysis"]["quote"]["qualifies"] is False
    assert all(record["analyzed_at"] and record["price_analysis"]["run_id"] == claim["run_id"] for record in results.values())
    assert results[second]["notified_at"] is None
    trace = service.why(bot, event_id=results[first]["event_id"])["trace"]
    assert {card["id"] for card in trace["attentions"]} >= {first_card, alert["attention_id"]}
    assert [run["run_id"] for run in trace["runs"]] == [claim["run_id"]]
    assert service.claim("assessment", config=market.config) is None


@pytest.mark.parametrize("case", ["stale_then_success", "revoked", "expired"])
def test_price_analysis_distinguishes_quote_gaps_and_withdrawn_scope(scene, monkeypatch, case):
    service, bot, market = scene
    rule = add(service, bot)["id"]
    mature(service, market)
    approve(service, bot, request(service, bot, rule)["attention_id"])
    market.at += timedelta(seconds=1)
    market.price = 10.5
    tick(service, market)

    if case == "expired":
        market.at = market.at.replace(hour=7, minute=1)
        service.maintain(config=market.config)
        assert service.claim("assessment", config=market.config) is None
        record, = analysis_hits(service, bot)
        assert record["price_analysis"]["state"] == "expired" and record["analyzed_at"] is None
        return

    calls = []

    def choose(*_args):
        calls.append(True)
        if case == "revoked":
            request(service, bot, rule, "revoke")
        return {"focus": "repeat_quote"}

    model_reply(monkeypatch, choose)
    if case == "stale_then_success":
        market.age = 60
    runtime.BotExecutor(market.config, service).execute(service.claim("assessment", config=market.config))
    service.maintain(config=market.config)
    record, = analysis_hits(service, bot)
    assert record["analyzed_at"] is None and record["notified_at"] is None
    if case == "revoked":
        assert calls == [True]
        assert record["price_analysis"]["state"] == "withdrawn"
        assert "quote" not in record["price_analysis"]
        return
    assert calls == []
    assert record["price_analysis"]["state"] == "quote_gap" and record["price_analysis"]["retry_pending"]
    assert service.claim("assessment", config=market.config) is None
    market.at += timedelta(seconds=31)
    market.age = 0
    service = BotService(market.config.data_dir, market.config.memory_dir)
    runtime.BotExecutor(market.config, service).execute(service.claim("assessment", config=market.config))
    assert analysis_hits(service, bot)[0]["price_analysis"]["state"] == "analyzed" and calls == [True]


def test_approved_subscription_owns_the_hit_before_standalone_analysis(scene):
    service, bot, market = scene
    rule = add(service, bot)["id"]
    mature(service, market)
    approve(service, bot, request(service, bot, rule)["attention_id"])
    work_id, _ = work(service, bot)
    subscribe(service, bot, work_id, symbols=["000001"])
    market.at += timedelta(seconds=1)
    market.price = 10.5
    tick(service, market)
    # Direct assessment claims also defer while a matching subscription cursor is behind.
    assert service.claim("assessment", config=market.config) is None
    service.maintain(config=market.config)
    assert service.claim("assessment", config=market.config) is None
    record, = analysis_hits(service, bot)
    assert record["price_analysis"]["state"] == "routed"
    assert record["work_routes"][0]["work_id"] == work_id


def test_an_old_device_cannot_revoke_a_new_grant_or_reuse_a_preapproval_quote(scene):
    service, bot, market = scene
    rule = add(service, bot)["id"]
    mature(service, market)
    approve(service, bot, request(service, bot, rule, generation=0)["attention_id"])
    request(service, bot, rule, "revoke", generation=1)
    approve(service, bot, request(service, bot, rule, generation=2)["attention_id"])
    with pytest.raises(BotError) as exc:
        request(service, bot, rule, "revoke", generation=1)
    assert exc.value.code == "analysis_scope_changed"
    assert service.why(bot)["rules"][0]["analysis"] == {"enabled": True, "can_request": False, "generation": 3}
    market.at += timedelta(seconds=1)
    market.price, market.age = 10.5, 5
    tick(service, market)
    assert service.why(bot)["records"][0]["outcome"] == "would_notify"
    assert analysis_hits(service, bot) == []
    assert service.claim("assessment", config=market.config) is None


@pytest.mark.parametrize("legacy_enqueue", [False, True])
def test_minute_overlapping_approval_does_not_run_price_analysis(scene, client, monkeypatch, legacy_enqueue):
    service, bot, market = scene
    rule = add(service, bot)["id"]
    mature(service, market)
    market.at += timedelta(seconds=10)
    approve(service, bot, request(service, bot, rule)["attention_id"])
    market.at += timedelta(seconds=30)
    market.price, market.age, market.source = 10.5, -20, "sina"
    with monkeypatch.context() as prior:
        if legacy_enqueue:
            prior.setattr(price_analysis, "price_observed_after_approval", lambda *_: True)
        tick(service, market)
    old = service.why(bot)["records"][0]
    assert old["outcome"] == "would_notify"
    assert ("price_analysis" in old) is legacy_enqueue

    reopened = BotService(market.config.data_dir, market.config.memory_dir)
    monkeypatch.setattr(bots_api, "service", lambda: reopened)
    market.at += timedelta(minutes=2)
    reopened.maintain(config=market.config)
    assert reopened.claim("assessment", config=market.config) is None
    replay = client.get(f"/api/bots/{bot}/why", params={"event": old["event_id"]})
    replay.raise_for_status()
    (restored,) = replay.json()["records"]
    assert restored["evidence"] == old["evidence"] and restored["analyzed_at"] is None
    if legacy_enqueue:
        assert restored["price_analysis"]["state"] == "withdrawn"
        assert restored["price_analysis"]["reason"] == "quote_outside_approval"

    market.age, market.price = 0, 9.8
    tick(reopened, market)
    market.price = 10.5
    tick(reopened, market)
    new = reopened.why(bot)["records"][0]
    assert new["event_id"] != old["event_id"] and new["price_analysis"]["state"] == "pending"
    market.at += timedelta(minutes=2)
    claim = reopened.claim("assessment", config=market.config)
    assert set(claim["assessment_events"]) == {new["event_id"]}
