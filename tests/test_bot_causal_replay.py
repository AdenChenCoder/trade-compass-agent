from datetime import datetime, timedelta, timezone
import json
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

from trade_compass_agent import cli
from trade_compass_agent.bots import observations, store, why
from trade_compass_agent.bots.decisions import DecisionCreateInput, DecisionUpdateInput
from trade_compass_agent.bots.models import Action, CreateBot, MessageInput, ResolveAttentionInput
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.config import AppConfig
from trade_compass_agent.domain import Bar
from trade_compass_agent.runtime.session import SessionMessageRecord
from trade_compass_agent.web import bots_api


@pytest.fixture
def scene(tmp_path, monkeypatch):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    clock = SimpleNamespace(at=datetime(2026, 12, 2, 2, tzinfo=timezone.utc), price=10)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.at.astimezone(tz)

    def quote(_, symbol, **_kwargs):
        price = clock.price
        return Bar(symbol, clock.at, price, price, price, price, 100, source="fixture")

    for module in (observations, store, why):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(observations.MarketStack, "from_config", lambda *_: object())
    monkeypatch.setattr(observations, "read_verified_minute_bar", quote)
    service = BotService(config.data_dir, config.memory_dir)
    monkeypatch.setattr(bots_api, "service", lambda: service)
    return service, service.ensure_primary_bot(), config, clock


def coordinate(service, bot, action, content):
    received = service.send(bot, MessageInput(request_id=uuid4().hex, content=content))
    service.finish(service.claim("coordinate"), action)
    return received


def grant(service, bot, trigger):
    coordinate(service, bot, Action(kind="create_responsibility", responsibility={"objective": "观察该条件", "trigger": trigger}), "请观察这项已指定条件")
    card, = [item for item in service.snapshot(bot)["attentions"] if item["state"] == "open"]
    approve(service, bot, card)
    return card


def approve(service, bot, card):
    return service.resolve(bot, card["id"], ResolveAttentionInput(
        request_id=uuid4().hex, expected_revision=card["revision"], decision="approve",
    ), actor="web")


def test_observation_timeline_scopes_records_before_pagination(scene, client, monkeypatch):
    service, bot, config, clock = scene
    for symbol in ("000001", "600519"):
        grant(service, bot, {"kind": "price_condition", "symbol": symbol, "comparison": "price_above", "threshold": 10})
    path = f"/api/bots/{bot}/why"
    duties = {item["condition"]["symbol"]: item["id"] for item in client.get(path).json()["rules"]}
    focus = {"responsibility": duties["000001"]}
    assert client.get(path, params=focus).json()["records"] == []
    for price in (9, 10):
        clock.price = price
        observations.maintain_price_observers(service, config=config)
        clock.at += timedelta(minutes=1)
    monkeypatch.setattr(observations, "PAGE_SIZE", 1)
    page = client.get(path, params=focus).json()
    older = client.get(path, params={**focus, "before": page["next_before"]}).json()
    assert [item["id"] for item in page["rules"]] == [duties["000001"]]
    assert [item["responsibility_id"] for item in page["records"] + older["records"]] == [duties["000001"]] * 2
    assert [item["outcome"] for item in page["records"] + older["records"]] == ["would_notify", "not_matched"]
    assert older["next_before"] is None
    assert client.get(path, params={**focus, "event": page["records"][0]["event_id"]}).status_code == 422
    other = service.create(CreateBot(request_id=uuid4().hex, name="另一位 Bot", instructions="观察"))["id"]
    assert client.get(f"/api/bots/{other}/why", params=focus).status_code == 404


def test_event_scope_excludes_other_work_batches_but_work_scope_includes_both(scene, client):
    service, bot, config, clock = scene
    origin = coordinate(service, bot, Action(kind="start_work", title="跟踪工作", objective="核对订阅"), "请跟踪这个证券")
    first_work = service.claim("work")
    work = first_work["work"]["id"]
    service.finish(first_work, Action(kind="wait", text="等待新观察"))
    grant(service, bot, {"kind": "work_events", "work_id": work, "symbols": ["000001"]})
    price_card = grant(service, bot, {"kind": "price_condition", "symbol": "000001", "comparison": "price_above", "threshold": 10})
    hits, runs = [], []

    for tool in ("first_batch_quote", "second_batch_quote"):
        clock.price = 10
        observations.maintain_price_observers(service, config=config)
        service.maintain(config=config)
        hit = next(row for row in service.why(bot)["records"] if row["outcome"] == "would_notify")
        hits.append(hit["event_id"])
        clock.at += timedelta(minutes=1)
        claim = service.claim("work")
        assert claim["work"]["id"] == work and claim["event_batch"]
        service.read_work_events(claim)
        service.sessions.append_once(claim["session_id"], SessionMessageRecord(
            role="tool", name=tool, content="raw provider response must not be projected", message_id=tool, timestamp=clock.at,
        ))
        runs.append(claim["run_id"])
        service.finish(claim, Action(kind="finish_work", text="已完成核验"), verification={"status": "complete"})
        clock.price = 8
        observations.maintain_price_observers(service, config=config)
        clock.at += timedelta(minutes=1)

    route = f"/api/bots/{bot}/why"
    result = client.get(route, params={"event": hits[0]}).json()
    trace = result["trace"]
    assert result["records"][0]["event_id"] == hits[0]
    assert [run["run_id"] for run in trace["runs"]] == runs[:1]
    assert [item["name"] for item in trace["runs"][0]["tools"]] == ["first_batch_quote"]
    assert trace["runs"][0]["verification"] == "complete"
    assert trace["batches"][0]["work_id"] == work and trace["batches"][0]["state"] == "analyzed"
    assert price_card["id"] in {item["id"] for item in trace["attentions"]}
    assert "raw provider response" not in json.dumps(trace) and hits[1] not in json.dumps(trace)
    assert trace["dispositions"][0]["analyzed_at"] and trace["dispositions"][0]["notified_at"] is None

    reopened = BotService(config.data_dir, config.memory_dir)
    assert reopened.why(bot, event_id=hits[0])["trace"] == trace
    work_trace = reopened.why(bot, work_id=work)["trace"]
    assert {run["run_id"] for run in work_trace["runs"]}.issuperset(runs)
    assert set(hits).issubset({item["event_id"] for item in work_trace["dispositions"]})
    assert set(hits).isdisjoint({item["event_id"] for item in reopened.why(bot, event_id=origin["event_id"])["trace"]["dispositions"]})


def test_observation_uses_its_historical_grant_and_resolved_card_points_to_its_event(scene, client):
    service, bot, config, clock = scene
    base = grant(service, bot, {"kind": "price_condition", "symbol": "000001", "comparison": "price_above", "threshold": 10})
    observations.maintain_price_observers(service, config=config)
    earlier, = service.why(bot)["records"]
    clock.at += timedelta(days=7, minutes=1)
    clock.price = 9
    observations.maintain_price_observers(service, config=config)
    rid = earlier["responsibility_id"]
    route = f"/api/bots/{bot}"
    requested = client.post(f"{route}/responsibilities/{rid}/alerts", json={"request_id": uuid4().hex, "action": "request", "expected_revision": 1})
    alert = next(card for card in service.snapshot(bot)["attentions"] if card["id"] == requested.json()["attention_id"])
    receipt = approve(service, bot, alert)
    clock.price = 11
    clock.at += timedelta(minutes=1)
    observations.maintain_price_observers(service, config=config)
    service.flush_outbox()
    hit = service.why(bot)["records"][0]
    assert hit["outcome"] == "alert_delivered"

    result = client.get(f"{route}/why", params={"event": earlier["event_id"]}).json()["trace"]
    assert result["mandates"][0]["revision"] == 1 and result["mandates"][0]["current_revision"] == 2
    assert [card["id"] for card in result["attentions"]] == [base["id"]]
    result = service.why(bot, event_id=hit["event_id"])["trace"]
    assert result["mandates"][0]["revision"] == 2 and result["mandates"][0]["grant_id"] == alert["id"]
    assert {item["id"] for item in result["attentions"]} == {base["id"], alert["id"]}
    resolved = service.why(bot, event_id=receipt["event_id"])
    assert resolved["records"] == [] and resolved["trace"]["attentions"][0]["id"] == alert["id"]
    assert resolved["trace"]["attentions"][0]["resolution"]["actor"] == "web"
    assert "device_id" not in str(resolved)


def test_date_is_local_paginated_and_access_is_bot_scoped(scene, client, monkeypatch, capsys):
    service, bot, _, _ = scene
    with service.connect(write=True) as db:
        first = service._event(db, bot, "source_changed", "first", {}, created_at="2030-12-01T16:00:00+00:00", state="observed")
        last = service._event(db, bot, "source_changed", "last", {}, created_at="2030-12-02T15:59:59.999999+00:00", state="observed")
        outside = service._event(db, bot, "source_changed", "outside", {}, created_at="2030-12-02T16:00:00+00:00", state="observed")
        for index in range(51):
            service._event(db, bot, "source_changed", f"page-{index}", {}, created_at="2030-12-02T15:00:00+00:00", state="observed")
    path = f"/api/bots/{bot}/why"
    page = client.get(path, params={"date": "2030-12-02"}).json()
    earlier = client.get(path, params={"date": "2030-12-02", "before": page["next_before"]}).json()
    seen = [item["id"] for item in page["events"] + earlier["events"]]
    assert len(seen) == len(set(seen)) == 53 and first in seen and last in seen and outside not in seen
    assert earlier["next_before"] is None and page["timezone"] == "Asia/Shanghai"
    assert client.get(path, params={"date": "2030-02-30"}).status_code == 422
    assert client.get(path, params={"date": "20301202"}).status_code == 422
    assert client.get(path, params={"date": "2030-12-02", "event": first}).status_code == 422
    other = service.create(CreateBot(request_id=uuid4().hex, name="另一位 Bot", instructions="测试权限"))["id"]
    with pytest.raises(BotError) as error:
        service.why(other, event_id=first)
    assert error.value.status == 404
    monkeypatch.setattr(sys, "argv", ["trade-compass", "bot", "why", bot, "--date", "2030-12-02"])
    cli.main()
    assert json.loads(capsys.readouterr().out) == page


def test_suppression_replay_keeps_the_decision_version_and_verified_original_card(scene, client, monkeypatch, capsys):
    service, bot, config, clock = scene
    route = f"/api/bots/{bot}/why"
    assert client.get(route, params={"suppressed": True}).json()["suppressed_count"] == 0
    coordinate(service, bot, Action(kind="ask_user", title="确认观察窗口", question="日线窗口用几天？", dedupe_key="window"), "请核对观察窗口")
    card, = service.snapshot(bot)["attentions"]
    receipt = service.resolve(bot, card["id"], ResolveAttentionInput(
        request_id=uuid4().hex, expected_revision=card["revision"], decision="answer", answer="使用 20 个交易日",
        record_decision={"kind": "standing_decision", "scope_type": "attention_key", "scope_value": "window",
                         "user_quote": "日线使用 20 个交易日"},
    ), actor="mobile_pwa", device_id="do-not-expose-device")
    service.finish(service.claim("coordinate"), Action(kind="reply", text="收到。"))
    full_question = "这次的日线观察应使用多少个交易日？" + "详细背景" * 80
    revision = coordinate(service, bot, Action(kind="ask_user", title="再次选择日线窗口", question=full_question, dedupe_key="window"), "继续整理日线")
    saved = receipt["decision_record"]
    service.update_decision(saved["id"], DecisionUpdateInput(
        request_id=uuid4().hex, expected_revision=saved["revision"], user_quote="改用 30 个交易日",
    ))
    rows = client.get(route, params={"suppressed": True}).json()
    new_event, = rows["events"]
    assert rows["suppressed_count"] == 1 and rows["window_days"] == 7
    assert new_event["summary"] == full_question[:240] and new_event["summary_truncated"]
    assert new_event["decision_revision"] == 1 and new_event["origin_attention_id"] == card["id"]
    assert new_event["user_quote"] == "日线使用 20 个交易日"
    trace = client.get(route, params={"event": new_event["id"]}).json()["trace"]
    assert trace["events"][0]["proposal_question"] == full_question
    original, = trace["attentions"]
    assert original["id"] == card["id"] and original["resolution"]["actor"] == "mobile_pwa"
    assert "do-not-expose-device" not in json.dumps(trace)
    assert "改用 30 个交易日" not in json.dumps(trace, ensure_ascii=False)
    via_request = service.why(bot, event_id=revision["event_id"])["trace"]
    assert new_event["id"] in {item["id"] for item in via_request["events"]}
    assert original in via_request["attentions"]

    older_at = clock.at - timedelta(days=7)
    with service.connect(write=True) as db:
        prior = service._event(db, bot, "attention_suppressed", "legacy-applied", {
            "decision_id": saved["id"], "decision_kind": "standing_decision", "user_quote": saved["user_quote"],
        }, state="consumed", created_at=older_at.isoformat())
        service._event(db, bot, "attention_suppressed", "outside", {}, state="consumed",
                       created_at=(older_at - timedelta(microseconds=1)).isoformat())
        service._event(db, bot, "attention_suppressed", "future", {}, state="consumed",
                       created_at=(clock.at + timedelta(minutes=1)).isoformat())
    monkeypatch.setattr(observations, "PAGE_SIZE", 1)
    page = client.get(route, params={"suppressed": True}).json()
    end = client.get(route, params={"suppressed": True, "before": page["next_before"]}).json()
    assert [item["id"] for item in page["events"] + end["events"]] == [prior, new_event["id"]]
    assert page["suppressed_count"] == end["suppressed_count"] == 2 and end["next_before"] is None
    assert "summary" not in page["events"][0] and "origin_attention_id" not in page["events"][0]
    assert client.get(route, params={"suppressed": True, "event": prior}).status_code == 422
    reopened = BotService(config.data_dir, config.memory_dir)
    assert reopened.why(bot, suppressed=True) == page
    other = service.create(CreateBot(request_id=uuid4().hex, name="另一位 Bot", instructions="测试权限"))["id"]
    assert client.get(f"/api/bots/{other}/why", params={"event": new_event["id"]}).status_code == 404
    assert client.get(f"/api/bots/{other}/why", params={"suppressed": True}).json()["suppressed_count"] == 0
    monkeypatch.setattr(sys, "argv", ["trade-compass", "bot", "why", bot, "--suppressed"])
    cli.main()
    assert json.loads(capsys.readouterr().out) == page


def test_suppressed_manual_proposal_counts_each_new_request_once(scene, client):
    service, bot, config, clock = scene
    base = grant(service, bot, {"kind": "price_condition", "symbol": "000001", "comparison": "price_above", "threshold": 10})
    observations.maintain_price_observers(service, config=config)
    record, = service.why(bot)["records"]
    clock.at += timedelta(days=7, minutes=1)
    observations.maintain_price_observers(service, config=config)
    service.create_decision(DecisionCreateInput(
        request_id=uuid4().hex, kind="do_not_do", scope_type="action_category",
        scope_value="responsibility", user_quote="观察结果只查看回放。",
    ))
    path = f"/api/bots/{bot}/responsibilities/{record['responsibility_id']}/alerts"
    body = {"request_id": uuid4().hex, "action": "request", "expected_revision": 1}
    for request in (body, body, {**body, "request_id": uuid4().hex}):
        response = client.post(path, json=request)
        assert response.status_code == 200 and response.json()["state"] == "suppressed"
    assert [card["id"] for card in service.snapshot(bot)["attentions"]] == [base["id"]]
    page = service.why(bot, suppressed=True)
    assert page["suppressed_count"] == 2
    assert {event["proposal_title"] for event in page["events"]} == {"确认开启价格提醒"}


def test_source_change_reaches_its_recorded_trigger_without_reexecution(scene):
    service, bot, config, _ = scene
    permission = grant(service, bot, {"kind": "source_changed", "collection": "notes"})
    coordinate(service, bot, Action(kind="reply", text="收到笔记"), "这是另一个用户消息")
    source = service.send(bot, MessageInput(request_id=uuid4().hex, content="存下这份材料", sources=[
        {"name": "跟踪笔记", "content": "只保存这份文本。", "collection": "notes"},
    ]))
    service.finish(service.claim("coordinate"), Action(kind="reply", text="资料已收录"))
    service.maintain(config=config)
    observed = next(event for event in service.events(bot) if event["kind"] == "source_changed"
                    and event["payload"].get("source_id") in source["source_ids"][1:])
    claim = service.claim("coordinate")
    assert claim["event"]["kind"] == "trigger"
    service.finish(claim, Action(kind="reply", text="无需提醒", material_change=False))
    result = service.why(bot, event_id=observed["id"])["trace"]
    assert [item["kind"] for item in result["events"]] == ["source_changed", "trigger", "work_updated"]
    assert result["mandates"][0]["revision"] == 1
    assert result["runs"][0]["chat_state"] is None
    assert result["attentions"][0]["id"] == permission["id"]
    assert service.claim("coordinate") is None
