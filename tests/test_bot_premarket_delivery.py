from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from test_mobile_pwa import HEADERS, pair_browser, pwa as pwa

from trade_compass_agent.bots import job_run_events, premarket
from trade_compass_agent.bots.models import ControlInput, CreateBot, primary_capabilities
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.config import AppConfig, LLMConfig, NotificationConfig
from trade_compass_agent.ops import job_executor, tick_scheduler
from trade_compass_agent.ops.builtin_job_delivery import BuiltinJobDeliveryStore
from trade_compass_agent.ops.job_definition import DeliveryConfig
from trade_compass_agent.ops.tick_scheduler import TickScheduler
from trade_compass_agent.ops.trading_calendar import is_trading_day
from trade_compass_agent.runtime.workflows import engine
from trade_compass_agent.web import api, bots_api
from trade_compass_agent.web.app import create_app


def _clock(hour=8, minute=50, date=2):
    return datetime(2026, 12, date, hour, minute, tzinfo=premarket.SHANGHAI)


def _reports(monkeypatch, *, degraded=False, late=False, clock=_clock, issuer=None,
             calendar_state="observed", coverage=()):
    monkeypatch.setattr(premarket, "market_now", clock)
    monkeypatch.setattr("trade_compass_agent.ops.job_executor._is_trading_day", lambda _day: True)

    def run(_workflow, inputs, **_kwargs):
        at = clock()
        if late:
            at = at.replace(hour=15, minute=30)
        day = at.date().isoformat()
        event = {"security": "002653.SZ", "kind": "dividend_ex", "day": day,
                 "source": "巨潮深市日历", "source_url": "https://www.cninfo.com.cn/", "period": ""}
        if issuer is not None:
            event["issuer_confirmation"] = issuer
        return {"run_id": inputs["run_id"], "artifact_id": "fixture-report", "degraded": degraded,
                "verification": {"schema_version": 1, "status": "incomplete" if degraded else "complete"},
                "data": {"analysis": "## 今日日历\n002653.SZ 除权除息。\n\n开盘前核对自己的计划。",
                         "corporate_calendar": {"day": day, "late": late, "state": calendar_state,
                                                "checked_at": at.isoformat(), "excluded": [], "securities": ["002653.SZ"],
                                                "events": [event] if calendar_state == "observed" else [],
                                                "coverage": list(coverage)}}}

    monkeypatch.setattr("trade_compass_agent.runtime.workflows.engine.run_workflow_asset_by_id", run)


def _setup(tmp_path, *, primary=True):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="disabled"), notifications=NotificationConfig(enabled=False))
    service = BotService(config.data_dir, config.memory_dir)
    bot_id = service.ensure_primary_bot() if primary else None
    scheduler = TickScheduler(config)
    job = replace(scheduler.registry.get("premarket"), agent_session=None, delivery=DeliveryConfig(channels=("web_log",)))
    return config, service, bot_id, scheduler, job


def _run(scheduler, job, *, trigger="scheduler"):
    return asyncio.run(scheduler.executor.execute(job, trigger=trigger, as_of=premarket.market_now().date()))


def _read(service, bot_id):
    return [m for m in service.snapshot(bot_id)["messages"] if m.get("metadata", {}).get("premarket_run_id")]


def _card(service, bot_id, title, *, expiry=None, state="open", kind="question"):
    with service.connect(write=True) as db:
        card_id, _, created = service._insert_attention(
            db, service.get(bot_id), work_id=None, run_id=None, kind=kind,
            dedupe_key=title, title=title, question="请核对证据并决定。", choices=["确认", "继续核对"],
            expires_at=expiry.astimezone(timezone.utc).isoformat() if expiry else None,
        )
        assert created
        if state != "open":
            db.execute("UPDATE bot_attentions SET state=? WHERE id=?", (state, card_id))
        return card_id


@pytest.mark.parametrize(
    "market_day,schedule_zone,configured_time,minute,expected_status",
    [
        (date(2026, 12, 7), "Asia/Shanghai", "08:50", 50, "completed"),
        (date(2026, 12, 7), "UTC", "00:50", 50, "completed"),
        (date(2026, 10, 5), "Asia/Shanghai", "08:50", 50, "skipped"),
        (date(2026, 12, 7), "Asia/Shanghai", "08:50", 56, None),
    ],
)
def test_scheduled_brief_uses_configured_clock_and_shanghai_trading_date(
    tmp_path, monkeypatch, market_day, schedule_zone, configured_time, minute, expected_status,
):
    market_time = datetime(market_day.year, market_day.month, market_day.day, 8, minute, tzinfo=premarket.SHANGHAI)
    host_time = market_time.astimezone(ZoneInfo("America/Los_Angeles")).replace(tzinfo=None)
    assert host_time.date() != market_day

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return host_time if tz is None else market_time.astimezone(tz)

    class HostDate(date):
        @classmethod
        def today(cls):
            return host_time.date()

    monkeypatch.setattr(tick_scheduler, "datetime", Clock)
    monkeypatch.setattr(job_executor, "date", HostDate)
    _reports(monkeypatch, clock=lambda: market_time)
    monkeypatch.setattr(job_executor, "_is_trading_day",
                        lambda day: is_trading_day(day or HostDate.today()))
    report = engine.run_workflow_asset_by_id
    inputs_seen = []

    def model_report(workflow_id, inputs, **kwargs):
        inputs_seen.append((workflow_id, inputs["as_of"]))
        return report(workflow_id, inputs, **kwargs)

    monkeypatch.setattr(engine, "run_workflow_asset_by_id", model_report)
    config, service, bot_id, _, _ = _setup(tmp_path)
    config = replace(config, scheduler=replace(config.scheduler, timezone=schedule_zone, premarket_time=configured_time))

    def tick():
        scheduler = TickScheduler(config)
        job = replace(scheduler.registry.get("premarket"), agent_session=None,
                      delivery=DeliveryConfig(channels=("web_log",)))
        monkeypatch.setattr(scheduler, "list_jobs", lambda: [job])
        scheduler._tick()
        assert scheduler._join_workers()
        return scheduler.run_store.recent_runs(job_id="premarket")

    runs = tick()
    assert [run.status for run in runs] == ([expected_status] if expected_status else [])
    assert [run.id for run in tick()] == [run.id for run in runs]
    service.flush_outbox()
    if expected_status == "completed":
        assert inputs_seen == [("premarket_briefing", market_day.isoformat())]
        brief, = _read(service, bot_id)
        assert brief["metadata"]["premarket_day"] == market_day.isoformat()
        assert brief["metadata"]["premarket_run_id"] == runs[0].id
    else:
        assert not inputs_seen and not _read(service, bot_id)


@pytest.mark.parametrize("scene", ["restart", "first_use", "changed_schedule", "holiday", "no_bot", "delivery_off", "write_failure"])
def test_expired_premarket_slot_is_explained_without_running_or_publishing(tmp_path, monkeypatch, scene):
    day = date(2026, 10, 5) if scene == "holiday" else date(2026, 12, 7)
    market_now = datetime(day.year, day.month, day.day, 8, 40, tzinfo=premarket.SHANGHAI)
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="disabled"), notifications=NotificationConfig(enabled=False))
    config = replace(config, scheduler=replace(config.scheduler, timezone="UTC", premarket_time="00:50"))
    if scene != "no_bot":
        service = BotService(config.data_dir, config.memory_dir)
        bot_id = service.ensure_primary_bot()
    if scene == "delivery_off":
        BuiltinJobDeliveryStore(config.data_dir / "scheduler.db").set("premarket", ("feishu",))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return market_now.astimezone(tz) if tz else market_now.replace(tzinfo=None)

    def unexpected_dispatch(name, _):
        pytest.fail(f"Expired slot dispatched work: {name}")

    def scheduler_for(settings):
        scheduler = TickScheduler(settings)
        monkeypatch.setattr(scheduler, "list_jobs", lambda: [scheduler.registry.get("premarket")])
        monkeypatch.setattr(scheduler, "_dispatch", unexpected_dispatch)
        return scheduler

    monkeypatch.setattr(tick_scheduler, "datetime", Clock)
    monkeypatch.setattr(api, "load_app_config", lambda: config)
    if scene != "first_use":
        scheduler_for(config)._tick()
    if scene == "changed_schedule":
        config = replace(config, scheduler=replace(config.scheduler, premarket_time="00:55"))
    market_now = market_now.replace(hour=15, minute=30)

    if scene == "write_failure":
        scheduler = scheduler_for(config)

        def cannot_write_gap(*_args):
            raise sqlite3.OperationalError("replay write failed")

        with monkeypatch.context() as failure:
            failure.setattr(premarket, "record_missed_slot", cannot_write_gap)
            with pytest.raises(sqlite3.OperationalError, match="replay write failed"):
                scheduler._tick()
        assert scheduler.run_store.recent_runs(job_id="premarket") == []
        assert "premarket" not in scheduler_for(config)._last_fired

    schedulers = [scheduler_for(config), scheduler_for(config)]
    with ThreadPoolExecutor(2) as workers:
        list(workers.map(lambda scheduler: scheduler._tick(), schedulers))

    client = TestClient(create_app())
    response = client.get("/api/jobs/runs", params={"job_id": "premarket"})
    assert response.status_code == 200, response.text
    runs = response.json()
    if scene in {"restart", "no_bot", "delivery_off", "write_failure"}:
        (run,) = runs
        assert run["status"] == "skipped" and run["execution_started_at"] is None
        assert run["finished_at"] == market_now.isoformat()
        assert run["artifact"] is None and run["message"] == (
            "自动盘前简报错过启动窗口。计划 08:50，15:30 发现未启动（上海时间）。"
        )
        detail = client.get(f"/api/jobs/runs/{run['id']}").json()
        assert detail["message"] == run["message"] and detail["step_runs"] == []
        workspace = client.get("/api/jobs/premarket/workspace", params={"run_id": run["id"]}).json()
        assert workspace["run"]["started_at"] is None and workspace["run"]["message"] == run["message"]
        assert workspace["definition_source"] == "current" and not workspace["record_incomplete"]
        assert workspace["events"] == []
    else:
        assert runs == []
    if scene == "no_bot":
        assert BotService(config.data_dir, config.memory_dir).primary_bot_id() is None
        return

    reopened = BotService(config.data_dir, config.memory_dir)
    monkeypatch.setattr(bots_api, "service", lambda: reopened)
    response = client.get(f"/api/bots/{bot_id}/why", params={"date": day.isoformat()})
    assert response.status_code == 200, response.text
    gaps = [event for event in response.json()["events"] if event.get("reason") == "premarket_window_missed"]
    if scene in {"restart", "write_failure"}:
        (gap,) = gaps
        assert gap["summary"] == run["message"] and gap["market_phase"] == "post_close"
        assert gap["scheduled_for"] == "2026-12-07T08:50:00+08:00"
        assert gap["actual_wake_at"] == "2026-12-07T15:30:00+08:00" and gap["state"] == "consumed"
        trace = client.get(f"/api/bots/{bot_id}/why", params={"event": gap["id"]})
        assert trace.status_code == 200 and trace.json()["trace"]["events"] == gaps
    else:
        assert gaps == []
    reopened.flush_outbox()
    assert _read(reopened, bot_id) == []
    assert not (config.data_dir / "workflows" / "premarket_briefing").exists()


@pytest.mark.parametrize("scene", ["within_window", "after_window", "admission_write_failure", "already_started"])
def test_premarket_restart_between_schedule_and_execution(tmp_path, monkeypatch, scene):
    config, service, bot_id, first, job = _setup(tmp_path)
    at = _clock()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz) if tz else at.replace(tzinfo=None)

    monkeypatch.setattr(tick_scheduler, "datetime", Clock)
    monkeypatch.setattr("trade_compass_agent.ops.run_store.datetime", Clock)
    monkeypatch.setattr(api, "load_app_config", lambda: config)
    monkeypatch.setattr(bots_api, "service", lambda: service)
    _reports(monkeypatch, clock=lambda: at)
    generate = engine.run_workflow_asset_by_id
    model_calls = []

    def run_brief(workflow_id, inputs, **kwargs):
        model_calls.append(inputs["run_id"])
        return generate(workflow_id, inputs, **kwargs)

    monkeypatch.setattr(engine, "run_workflow_asset_by_id", run_brief)

    def capture(scheduler):
        actions = []
        monkeypatch.setattr(scheduler, "list_jobs", lambda: [job])
        monkeypatch.setattr(scheduler, "_dispatch", lambda _, execute: actions.append(execute))
        scheduler._tick()
        return actions

    (waiting_worker,) = capture(first)
    client = TestClient(create_app())

    def history():
        response = client.get("/api/jobs/runs", params={"job_id": "premarket"})
        assert response.status_code == 200, response.text
        return response.json()

    assert history() == []
    if scene == "admission_write_failure":
        with service.connect(write=True) as conn:
            conn.execute("CREATE TRIGGER abort_premarket_run BEFORE INSERT ON job_runs "
                         "WHEN NEW.job_id = 'premarket' BEGIN SELECT RAISE(ABORT, 'admission failed'); END")
        with pytest.raises(sqlite3.IntegrityError, match="admission failed"):
            waiting_worker()
        assert history() == []
        with service.connect(write=True) as conn:
            conn.execute("DROP TRIGGER abort_premarket_run")
    elif scene == "after_window":
        at = at.replace(hour=15, minute=30)
        waiting_worker()
        assert history() == []
    elif scene == "already_started":
        async def lose_process(*_args, **_kwargs):
            # The first worker crossed the durable start boundary but left no report.
            raise SystemExit

        monkeypatch.setattr(first.executor, "execute_admitted", lose_process)
        with pytest.raises(SystemExit):
            waiting_worker()
        (started,) = history()
        assert started["status"] == "running" and started["execution_started_at"] is not None
        at = at.replace(hour=15, minute=30)

    if scene in {"within_window", "admission_write_failure"}:
        at = at.replace(minute=52)
        (recovered_worker,) = capture(TickScheduler(config))
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda execute: execute(), (waiting_worker, recovered_worker)))
    else:
        assert capture(TickScheduler(config)) == []

    (result,) = history()
    response = client.get(f"/api/bots/{bot_id}/why", params={"date": at.date().isoformat()})
    assert response.status_code == 200, response.text
    gaps = [event for event in response.json()["events"] if event.get("reason") == "premarket_window_missed"]
    service.flush_outbox()
    if scene == "after_window":
        (gap,) = gaps
        assert result["status"] == "skipped" and result["execution_started_at"] is None
        assert gap["summary"] == result["message"] and gap["market_phase"] == "post_close"
        assert not model_calls and not _read(service, bot_id)
    elif scene == "already_started":
        assert result["id"] == started["id"] and result["status"] == "failed"
        assert not gaps and not model_calls and not _read(service, bot_id)
    else:
        assert result["status"] == "completed" and result["execution_started_at"] is not None
        (message,) = _read(service, bot_id)
        assert model_calls == [result["id"]] and message["metadata"]["premarket_run_id"] == result["id"]
        assert not gaps


@pytest.mark.parametrize("degraded", [False, True])
def test_task_settlement_restarts_into_single_primary_bot_message(tmp_path, monkeypatch, degraded):
    _reports(monkeypatch, degraded=degraded)
    config, service, bot_id, scheduler, job = _setup(tmp_path)
    run = _run(scheduler, job)
    assert run.status == ("degraded" if degraded else "completed")
    duplicate = _run(scheduler, job)
    assert duplicate.id != run.id
    assert _read(service, bot_id) == []
    reopened = BotService(config.data_dir, config.memory_dir)
    reopened.flush_outbox()
    reopened.flush_outbox()
    message, = _read(reopened, bot_id)
    assert "2026-12-02 盘前简报" in message["content"]
    assert "开盘前核对自己的计划。" in message["content"]
    assert ("盘前分析部分完成。" in message["content"]) == degraded
    assert message["metadata"]["premarket_run_id"] == run.id
    assert f"?run={run.id}" in message["content"]
    assert "发布时待确认" not in message["content"]
    assert not (config.data_dir / "notifications.jsonl").exists()


@pytest.mark.parametrize("state", ["read", "permission_denied", "partial", "sample"])
def test_scheduled_calendar_gap_can_be_traced_from_the_original_task(tmp_path, monkeypatch, pwa, state):
    class RunClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return _clock().astimezone(tz) if tz else _clock().replace(tzinfo=None)

    monkeypatch.setattr("trade_compass_agent.ops.run_store.datetime", RunClock)
    sample = state == "sample"
    row = {"category": "分红股权登记", "scope": "Tushare Pro 按日查询",
           "source_url": "https://tushare.pro/document/2?doc_id=103", "state": state, "period": ""}
    other = {**row, "category": "除权除息", "state": "read"}
    _reports(monkeypatch, degraded=state != "read", calendar_state="sample" if sample else "observed",
             coverage=() if sample else (row, other, row))
    config, _, bot, scheduler, job = _setup(tmp_path)
    _, _, _, phone, web = pwa
    pair_browser(pwa)
    manual = _run(scheduler, job, trigger="api")
    run = _run(scheduler, job)
    assert run.status == ("completed" if state == "read" else "degraded")

    reopened = BotService(config.data_dir, config.memory_dir)
    for _ in range(2):
        reopened.flush_outbox()
        job_run_events.synchronize(config)
    day = _clock().date().isoformat()
    web_route = f"/api/bots/{bot}/why"
    mobile_route = f"/mobile/v1/bots/{bot}/why"
    index = web.get(web_route, params={"date": day})
    assert index.status_code == 200
    assert phone.get(mobile_route, headers=HEADERS, params={"date": day}).json() == index.json()
    events = index.json()["events"]
    gaps = [event for event in events if event.get("reason") == "premarket_calendar_coverage"]
    if state == "read":
        assert not gaps
    else:
        gap, = gaps
        assert gap["kind"] == "observation_gap" and gap["job_run_id"] == run.id != manual.id
        coverage, = gap["calendar_gaps"]
        assert coverage["state"] == state
        if sample:
            assert "样本模式" in gap["summary"] and coverage["scope"] == ""
        else:
            assert coverage["category"] == row["category"] and coverage["scope"] == row["scope"]
            expected = "接口权限未开通" if state == "permission_denied" else "返回记录不完整"
            assert expected in gap["summary"]
        task, = [event for event in events if event.get("job_run", {}).get("id") == run.id]
        for target in (task, gap):
            query = {"event": target["id"]}
            trace = web.get(web_route, params=query).json()
            assert phone.get(mobile_route, headers=HEADERS, params=query).json() == trace
            assert {gap["id"], task["id"]} <= {event["id"] for event in trace["trace"]["events"]}
    assert len(_read(reopened, bot)) == (0 if sample else 1)
    assert not (config.data_dir / "notifications.jsonl").exists()


@pytest.mark.parametrize("degraded,late", [(False, False), (True, False), (False, True)])
def test_paired_phone_can_read_only_the_delivered_run_for_its_seat(tmp_path, monkeypatch, pwa, degraded, late):
    _reports(monkeypatch, degraded=degraded, late=late)
    config, service, bot_id, scheduler, job = _setup(tmp_path)
    _, _, _, phone, _ = pwa
    other = service.create(CreateBot(request_id="create-other-bot", name="研究专员", instructions="读取资料"))["id"]
    manual = _run(scheduler, job, trigger="api")
    run = _run(scheduler, job)

    def read(seat, run_id):
        return phone.get(f"/mobile/v1/bots/{seat}/premarket-briefings/{run_id}", headers=HEADERS)

    assert read(bot_id, run.id).status_code in {401, 403}
    pair_browser(pwa)
    assert read(bot_id, run.id).status_code == 404
    assert read(bot_id, manual.id).status_code == 404

    reopened = BotService(config.data_dir, config.memory_dir)
    reopened.flush_outbox()
    message, = _read(reopened, bot_id)
    response = read(bot_id, run.id)
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["status"] == ("degraded" if degraded else "completed")
    assert report["started_at"] == run.started_at.isoformat()
    assert report["finished_at"] == run.finished_at.isoformat()
    assert report["report"] + "\n\n" + premarket._report_link(run.id) == message["content"]
    assert ("开盘前核对自己的计划。" in report["report"]) is not late
    assert ("盘前简报补验" in report["report"]) is late
    assert read(other, run.id).status_code == 404
    assert _read(reopened, bot_id) == [message]


@pytest.mark.parametrize("confirmed", [False, True])
def test_issuer_page_permission_is_bound_to_the_persisted_brief(tmp_path, monkeypatch, confirmed):
    url = "https://static.cninfo.com.cn/finalpage/2026-11-25/1225687058.PDF"
    source = {"state": "confirmed" if confirmed else "unreadable", "security": "002653.SZ",
              "day": "2026-12-02", "kind": "dividend_ex", "notice_id": "1225687058", "published_on": "2026-11-25",
              "url": url, "sha256": "a" * 64, "header": "证券代码：002653\n权益分派实施公告",
              "date_evidence": {"page": 2, "quote": "除权除息日为：2026年12月2日"}}
    _reports(monkeypatch, late=True, issuer=source)
    config, _, bot, scheduler, job = _setup(tmp_path)
    _run(scheduler, job)
    service = BotService(config.data_dir, config.memory_dir)
    service.flush_outbox()
    (brief,) = _read(service, bot)
    link = url + "#page=2"
    assert brief["metadata"].get("premarket_issuer_links") == ([link] if confirmed else None)
    assert (link in brief["content"]) == confirmed


def test_premarket_lists_only_actionable_approvals_at_publication(tmp_path, monkeypatch):
    _reports(monkeypatch, degraded=True)
    config, service, bot_id, scheduler, job = _setup(tmp_path)
    other = service.create(CreateBot(request_id="create-other-bot", name="研究专员", instructions="读取资料"))["id"]
    excluded = [
        _card(service, other, "专员待办"),
        _card(service, bot_id, "已解决", state="resolved"),
        _card(service, bot_id, "已批准并等待报价", state="waiting_price", kind="order_card"),
        _card(service, bot_id, "只需知悉", kind="health_diagnostic"),
        _card(service, bot_id, "发布时正好到期", expiry=_clock(8, 55)),
    ]
    later = _card(service, bot_id, "需要核对的研究判断")
    run = _run(scheduler, job)
    soon = _card(service, bot_id, "先核对 [分红计划]\n（修订）", expiry=_clock(9, 15))
    monkeypatch.setattr(premarket, "market_now", lambda: _clock(8, 55))
    reopened = BotService(config.data_dir, config.memory_dir)
    before = reopened.snapshot(bot_id)["attentions"]
    reopened.flush_outbox()
    message, = _read(reopened, bot_id)
    content = message["content"]
    assert "发布时待确认（2 项）" in content
    assert f"[先核对 \\[分红计划\\] （修订）](#bot-attention-{soon}) · 12-02 09:15 截止（北京时间）" in content
    assert content.index(f"#bot-attention-{soon}") < content.index(f"#bot-attention-{later}")
    assert all(card_id not in content for card_id in excluded)
    assert "盘前分析部分完成" in content
    assert message["metadata"]["premarket_run_id"] == run.id
    assert reopened.snapshot(bot_id)["attentions"] == before
    assert not (config.data_dir / "notifications.jsonl").exists()


@pytest.mark.parametrize("variant", ["after_open", "late_collection", "next_day", "changed_primary", "paused", "permission_removed", "channel_removed"])
def test_queued_briefing_checks_time_and_authorization_before_transcript(tmp_path, monkeypatch, variant):
    _reports(monkeypatch, late=variant == "late_collection")
    config, service, bot_id, scheduler, job = _setup(tmp_path)
    waiting = _card(service, bot_id, "仍在等待批红的研究")
    run = _run(scheduler, job)
    replacement = None
    if variant == "after_open":
        monkeypatch.setattr(premarket, "market_now", lambda: _clock(15, 30))
    elif variant == "next_day":
        monkeypatch.setattr(premarket, "market_now", lambda: _clock(date=3))
    elif variant == "changed_primary":
        replacement = service.create(CreateBot(request_id="create-other-bot", name="研究专员", instructions="读取资料",
                                               capabilities=primary_capabilities()))["id"]
        service.control(replacement, ControlInput(action="set_primary", request_id="switch-primary-bot", expected_revision=1))
    elif variant == "paused":
        service.control(bot_id, ControlInput(action="pause_autonomy", request_id="pause-primary-bot", expected_revision=1))
    elif variant == "permission_removed":
        spec = service.get(bot_id)["spec"]
        spec["capabilities"]["portfolio_readonly"] = False
        with service.connect(write=True) as db:
            db.execute("UPDATE bots SET spec=? WHERE id=?", (json.dumps(spec), bot_id))
    elif variant == "channel_removed":
        BuiltinJobDeliveryStore(config.data_dir / "scheduler.db").set("premarket", ("feishu",))
    service.flush_outbox()
    assert scheduler.run_store.get_run(run.id).status == "completed"
    if variant in {"after_open", "late_collection"}:
        message, = _read(service, bot_id)
        assert "盘前简报补验" in message["content"]
        assert "002653.SZ · 除权除息" in message["content"]
        assert "开盘前核对自己的计划。" not in message["content"]
        assert waiting not in message["content"]
    else:
        assert _read(service, bot_id) == []
        if replacement:
            assert _read(service, replacement) == []
        with service.connect() as db:
            event, = db.execute("SELECT payload FROM bot_events WHERE kind='premarket_delivery'").fetchall()
            assert json.loads(event[0])["run_id"] == run.id


@pytest.mark.parametrize("variant", ["api", "cli", "holiday", "disabled", "first_use"])
def test_no_bot_message_for_non_scheduled_or_disabled_delivery(tmp_path, monkeypatch, variant):
    _reports(monkeypatch)
    _, service, bot_id, scheduler, job = _setup(tmp_path, primary=variant != "first_use")
    if variant == "holiday":
        monkeypatch.setattr("trade_compass_agent.ops.job_executor._is_trading_day", lambda _day: False)
    if variant == "disabled":
        job = replace(job, delivery=DeliveryConfig(channels=("feishu",)))
    run = _run(scheduler, job, trigger=variant if variant in {"api", "cli"} else "scheduler")
    assert run.status == ("skipped" if variant == "holiday" else "completed")
    service.flush_outbox()
    if bot_id:
        assert _read(service, bot_id) == []
    else:
        assert service.primary_bot_id() is None


def test_restart_after_transcript_write_does_not_replace_delivered_content(tmp_path, monkeypatch):
    _reports(monkeypatch)
    config, service, bot_id, scheduler, job = _setup(tmp_path)
    card_id = _card(service, bot_id, "待复核建议", expiry=_clock(9))
    _run(scheduler, job)
    publish = service._materialize_publication

    def lost_ack(*args, **kwargs):
        publish(*args, **kwargs)
        raise OSError("lost log acknowledgement")

    monkeypatch.setattr(service, "_materialize_publication", lost_ack)
    service.flush_outbox()
    old, = _read(service, bot_id)
    assert "开盘前核对自己的计划。" in old["content"]
    assert f"#bot-attention-{card_id}" in old["content"]
    with service.connect(write=True) as db:
        db.execute("UPDATE bot_attentions SET state='resolved' WHERE id=?", (card_id,))
        db.execute("UPDATE bot_outbox SET next_retry_at=NULL WHERE state='retrying'")
    monkeypatch.setattr(premarket, "market_now", lambda: _clock(date=3))
    reopened = BotService(config.data_dir, config.memory_dir)
    reopened.flush_outbox()
    assert _read(reopened, bot_id) == [old]
    with reopened.connect() as db:
        assert db.execute("SELECT state FROM bot_outbox").fetchone()[0] == "delivered"
