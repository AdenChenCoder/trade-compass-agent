from dataclasses import replace
from datetime import datetime, timedelta
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4
from zoneinfo import ZoneInfo

from test_mobile_pwa import HEADERS, pair_browser, pwa as pwa

from trade_compass_agent.bots.models import ControlInput, CreateBot
from trade_compass_agent.bots.runtime import BotSupervisor
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.domain import Bar
from trade_compass_agent.ops import watch_plans
from trade_compass_agent.ops.tick_scheduler import TickScheduler


def configured(config):
    return replace(config, llm=replace(config.llm, provider="disabled"),
                   notifications=replace(config.notifications, enabled=False))


def monitor_for(config, monkeypatch):
    analyze = Mock(return_value="原计划私有研判")
    monkeypatch.setattr(watch_plans, "run_specialist", analyze)
    bar_time = datetime(2026, 12, 2, 10, 1, tzinfo=ZoneInfo("Asia/Shanghai"))
    bar = Bar("000001", bar_time, 10.05, 10.2, 9.9, 10.1, 600, source="sample")
    stack = SimpleNamespace(provider=SimpleNamespace(get_bars=Mock(return_value=[bar])))
    monitor = watch_plans.WatchPlanMonitor(config, stack=stack)
    plan = monitor.store.create(name="价格关注", symbols=[bar.symbol], notification_channels=["web_log"],
                                conditions=[watch_plans.WatchCondition("price_above", 10.0)])
    return monitor, plan, analyze, bar_time


def projection_tick(cfg):
    supervisor = BotSupervisor(cfg, automatic=False)
    try:
        supervisor.tick()
        supervisor.tick()
        return supervisor.service
    finally:
        supervisor.stop()


def test_watch_plan_history_recovers_across_supervisor_restart_and_primary_change(pwa, monkeypatch):
    config, _, _, phone, desktop = pwa
    config = configured(config)
    monitor, plan, analyze, at = monitor_for(config, monkeypatch)
    legacy, = monitor.tick(at)
    path = monitor.store.path
    source = json.loads(path.read_text())
    earlier = {**source["events"][0], "id": "persisted-old", "triggered_at": "2026-12-01T10:00:00"}
    del earlier["observed_at"]
    earlier["results"] = [{k: v for k, v in result.items() if not k.startswith("latest_bar_")}
                          for result in earlier["results"]]
    source["events"] = [earlier, {**earlier, "id": "bad-time", "triggered_at": "oops"}, *source["events"]]
    path.write_text(json.dumps(source, ensure_ascii=False))
    original = path.read_bytes()

    pending = projection_tick(config)
    assert pending.primary_bot_id() is None
    primary = desktop.get("/api/bots").json()["primary_bot_id"]
    assert phone.get(f"/mobile/v1/bots/{primary}/why", headers=HEADERS, params={"date": "2026-12-02"}).status_code == 401
    pair_browser(pwa)

    with monkeypatch.context() as interruption:
        broken = Mock(side_effect=sqlite3.OperationalError("isolated simulated writer unavailable"))
        interruption.setattr(BotService, "_event", broken)
        assert not any(item["kind"] == "watch_plan_triggered" for item in projection_tick(config).events(primary))
    assert broken.call_count >= 1
    recovered = projection_tick(config)

    def get(path, **qs):
        response = desktop.get(f"/api{path}", params=qs)
        response.raise_for_status()
        companion = phone.get(f"/mobile/v1{path}", headers=HEADERS, params=qs)
        assert companion.status_code == 200 and companion.json() == response.json()
        return response.json()

    route = f"/bots/{primary}/why"
    old, = [item for item in get(route, date="2026-12-01")["events"] if item["kind"] == "watch_plan_triggered"]
    assert old["watch_plan"]["trigger_id"] == "persisted-old" and old["watch_plan"]["local_date"] == "2026-12-01"
    old_detail, = get(route, event=old["id"])["trace"]["events"]
    assert old_detail["watch_plan"]["checks"][0]["latest_bar_at"] is None
    event, = [item for item in get(route, date="2026-12-02")["events"] if item["kind"] == "watch_plan_triggered"]
    assert event["watch_plan"]["trigger_id"] == legacy.id and event["watch_plan"]["local_date"] is None
    assert "checks" not in event["watch_plan"]
    assert event["created_at"] == "2026-12-02T02:01:00+00:00"
    trace = get(route, event=event["id"])["trace"]
    assert not trace["runs"] and not trace["dispositions"] and not trace["attentions"]
    assert "原计划私有研判" not in json.dumps(trace, ensure_ascii=False)
    details, = trace["events"]
    assert details["taint"] == "external"
    check, = details["watch_plan"]["checks"]
    assert check == {"kind": "price_above", "label": "", "timeframe": "1m", "threshold": 10.0, "actual": 10.1,
                     "matched": True, "latest_bar_at": at.isoformat(), "latest_bar_source": "sample"}
    assert original == path.read_bytes() and analyze.call_count == 1
    assert recovered.claim("coordinate", config=config) is None

    path.write_text('[]')
    assert projection_tick(config).why(primary, event_id=event["id"])["trace"] == trace
    assert path.read_text() == '[]'
    path.write_bytes(original)

    successor = recovered.create(CreateBot(name="新主幕僚", instructions="查看去向", request_id=uuid4().hex))
    recovered.control(successor["id"], ControlInput(action="set_primary", expected_revision=1, request_id=uuid4().hex))
    second, = monitor.tick(at + timedelta(hours=1))
    projection_tick(config)
    successor_route = f"/bots/{successor['id']}/why"
    observed, = [item for item in get(successor_route, date="2026-12-02")["events"] if item["kind"] == "watch_plan_triggered"]
    assert observed["watch_plan"]["trigger_id"] == second.id and details["watch_plan"]["id"] == plan.id
    assert desktop.get(f"/api{successor_route}", params={"event": event["id"]}).status_code == 404
    assert get(route, event=event["id"])["trace"] == trace
    assert analyze.call_count == 2 and not (config.data_dir / "paper_trades.jsonl").exists()


def test_headless_scheduler_hands_off_existing_plan_hit_to_bot_without_new_dispatch(pwa, monkeypatch):
    config, _, _, _, desktop = pwa
    config = configured(config)
    bot = desktop.get("/api/bots").json()["primary_bot_id"]
    monitor, _, analyze, at = monitor_for(config, monkeypatch)
    scheduler = TickScheduler(config)
    monkeypatch.setattr(scheduler, "list_jobs", lambda: [])
    monkeypatch.setattr(scheduler.watch_plan_monitor, "tick", lambda _: monitor.tick(at))
    scheduler._tick()
    scheduler._tick()

    event, = [entry for entry in desktop.get(f"/api/bots/{bot}/why", params={"date": "2026-12-02"}).json()["events"]
              if entry["kind"] == "watch_plan_triggered"]
    hit, = monitor.store.recent_events()
    assert event["watch_plan"]["trigger_id"] == hit.id
    assert analyze.call_count == 1
