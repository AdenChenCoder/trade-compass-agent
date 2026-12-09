import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timezone
import json
import sqlite3
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from report_contract_helpers import report_reply
from test_mobile_pwa import HEADERS, pair_browser, pwa as pwa

from trade_compass_agent.bots import job_run_events, premarket, weekly_review
from trade_compass_agent.bots.models import ControlInput, CreateBot
from trade_compass_agent.bots.runtime import BotSupervisor
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.llm.providers import ChatCompletion, ToolCall
from trade_compass_agent.ops.job_definition import DeliveryConfig, JobRegistry
from trade_compass_agent.ops.job_executor import JobExecutor
from trade_compass_agent.ops.prompt_jobs import PromptJobExecutor, PromptJobStore
from trade_compass_agent.ops.run_store import SqliteRunStore
from trade_compass_agent.ops.tick_scheduler import TickScheduler

MONTH = "2026-11"


def events(service, bot):
    return [event for event in service.events(bot) if event["kind"] == job_run_events.KIND]


def offline(config):
    return replace(config, llm=replace(config.llm, provider="disabled"),
                   notifications=replace(config.notifications, enabled=False))


@pytest.mark.parametrize("require_cash", [False, True])
def test_custom_job_verifies_the_commission_and_exposes_unmet_requirements(pwa, monkeypatch, require_cash):
    config, _, _, _, web = pwa
    config = offline(config)
    config = replace(config, agent=replace(config.agent, learning_enabled=False, max_tool_rounds=2))
    task = "请核对当前模拟账户的持仓数。"
    if require_cash:
        task += "同时给出总可用现金。"
    scopes, execution_prompts = [], []

    def complete(messages, *, tools=None, **_kwargs):
        try:
            payload = json.loads(messages[-1].content)
        except (TypeError, ValueError):
            payload = {}
        if isinstance(payload, dict) and "coverage_schema" in payload:
            scopes.append(payload["task"])
            missing = []
            if "同时给出总可用现金" in payload["task"]:
                assert "总可用现金" not in payload["report"]
                missing.append({"kind": "content", "requirement": "给出总可用现金", "reason": "报告缺少总可用现金"})
            return ChatCompletion(content=json.dumps({"missing": missing}))
        if response := report_reply(messages, metrics={"total_positions"}):
            scopes.append(payload["task"])
            return response
        if not execution_prompts:
            assert tools
            execution_prompts.append(messages[-1].content)
            return ChatCompletion(content=None, tool_calls=[ToolCall("holdings", "analyze_portfolio", "{}")])
        return ChatCompletion(content="当前模拟账户的持仓数为 0 只。")

    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda _: SimpleNamespace(stream_complete=complete))
    db_path = config.data_dir / "scheduler.db"
    store = SqliteRunStore(db_path)
    job = PromptJobStore(db_path).create(name="核对模拟账户", prompt=task, schedule="0 8 * * *", delivery_channels=())
    bot = web.get("/api/bots").json()["primary_bot_id"]
    PromptJobExecutor(config, store).execute(job, trigger="api")
    run, = SqliteRunStore(db_path).recent_runs(2, job_id=f"custom:{job.id}")
    prompt, = execution_prompts
    assert "本次任务日期" in prompt and run.id in prompt and task in prompt
    assert "当前持仓、成交或行情判断，须先以本轮工具核对" in prompt
    assert scopes == [task, task]

    expected = "degraded" if require_cash else "completed"
    details = web.get(f"/api/jobs/runs/{run.id}")
    assert details.status_code == 200 and details.json()["status"] == run.status == expected
    verification = details.json()["step_runs"][0]["data"]["verification"]
    assert [finding["code"] for finding in verification["findings"]] == (["required_content_missing"] if require_cash else [])
    assert "持仓数" in details.json()["analysis"]
    job_run_events.synchronize(config)
    indexed = web.get(f"/api/bots/{bot}/why", params={"date": run.finished_at.date().isoformat()}).json()
    entry, = [event for event in indexed["events"] if event["kind"] == job_run_events.KIND]
    assert entry["job_run"]["id"] == run.id and entry["job_run"]["status"] == expected


def test_terminal_runtime_receipts_round_trip_and_recover_after_interruption(pwa, monkeypatch):
    config, _, _, phone, web = pwa
    config = offline(config)
    store = SqliteRunStore(config.data_dir / "scheduler.db")
    registry = JobRegistry()
    registry.from_config(config)
    job = replace(registry.get("morning_plan"), agent_session=None, delivery=DeliveryConfig(channels=()))
    executor = JobExecutor(config, store)
    called = []

    def workflow(workflow_id, _inputs, **options):
        called.append(options["run_id"])
        if len(called) == 3:
            raise ValueError("sensitive private failure")
        return {"run_id": options["run_id"], "workflow_id": workflow_id, "degraded": len(called) == 2,
                "error": "sensitive partial reason", "data": {"analysis": "private report body"}}

    monkeypatch.setattr("trade_compass_agent.runtime.workflows.engine.run_workflow_asset_by_id", workflow)
    runs = [asyncio.run(executor.execute(job, trigger=trigger, as_of=date(2026, 12, 2)))
            for trigger in ("scheduler", "api", "cli")]
    statuses = {run.id: store.get_run(run.id).status for run in runs}
    assert list(statuses.values()) == ["completed", "degraded", "failed"]
    assert called == [run.id for run in runs]
    running = store.create_run("morning_plan", trigger="api")
    assert store.start_run_if_idle(running)
    skipped = asyncio.run(executor.execute(job, trigger="cli", as_of=date(2026, 12, 2)))
    assert store.get_run(skipped.id).status == "skipped"
    statuses[skipped.id] = "skipped"
    internal = store.create_run("background-review", trigger="scheduler")
    store.complete_run(internal)
    research = store.create_run("research:private", trigger="api")
    store.complete_run(research)
    job_run_events.synchronize(config)  # First use leaves provisioning to the portal.
    bot = web.get("/api/bots").json()["primary_bot_id"]
    pair_browser(pwa)
    supervisor = BotSupervisor(config, automatic=False)
    try:
        record = job_run_events.record_event

        def interrupt(db, bot, kind, key, payload, **kwargs):
            record(db, bot, kind, key, payload, **kwargs)
            raise sqlite3.OperationalError("interrupted after receipt write")

        with monkeypatch.context() as temporary:
            temporary.setattr(job_run_events, "record_event", interrupt)
            supervisor.tick()
        assert events(supervisor.service, bot) == []
        supervisor.tick()
    finally:
        supervisor.stop()

    route = f"/bots/{bot}/why"
    days = {run.finished_at.date().isoformat() for run in [*runs, skipped]}
    indexed = {}
    for day in days:
        page = web.get(f"/api{route}", params={"date": day}).json()
        assert page == phone.get(f"/mobile/v1{route}", headers=HEADERS, params={"date": day}).json()
        indexed.update({item["job_run"]["id"]: item for item in page["events"] if item["kind"] == job_run_events.KIND})
    assert {run_id: event["job_run"]["status"] for run_id, event in indexed.items()} == statuses
    for run_id, item in indexed.items():
        receipt = item["job_run"]
        assert receipt["name"] == "晨间计划" and receipt["builtin"]
        assert receipt["recorded_at"] == store.get_run(run_id).finished_at.isoformat()
        assert receipt["trigger"] == store.get_run(run_id).trigger
        params = {"event": item["id"]}
        result = web.get(f"/api{route}", params=params).json()
        assert result == phone.get(f"/mobile/v1{route}", headers=HEADERS, params=params).json()
        trace = result["trace"]
        assert trace["events"][0]["job_run"] == receipt
        assert not trace["runs"] and not trace["dispositions"] and not trace["attentions"]
        assert "private" not in json.dumps(result)
    assert called == [run.id for run in runs]
    store.timeout_run(running)
    restarted = TickScheduler(config)
    monkeypatch.setattr(restarted, "list_jobs", lambda: [])
    restarted._tick()
    service = BotService(config.data_dir, config.memory_dir)
    assert {item["payload"]["job_run"]["id"]: item["payload"]["job_run"]["status"] for item in events(service, bot)} == {
        **statuses, running.id: "timed_out",
    }
    assert service.claim("coordinate", config=config) is None


def test_job_history_keeps_names_and_publication_recipient_through_seat_switch(pwa, monkeypatch):
    config = offline(pwa[0])
    service = BotService(config.data_dir, config.memory_dir)
    original = service.ensure_primary_bot()
    replacement = service.create(CreateBot(name="接任席位", instructions="日常任务验收", request_id=uuid4().hex))["id"]
    store = SqliteRunStore(config.data_dir / "scheduler.db")
    prompts = PromptJobStore(store.db_path)
    live = prompts.create(name="检查自选股", prompt="private prompt", schedule="0 12 * * *", delivery_channels=())
    deleted = prompts.create(name="曾经的名字", prompt="private prompt", schedule="0 12 * * *", delivery_channels=())

    class Session:
        session_id = "fixture"
        verification = {}
        degraded = False

        def __init__(self, *_args, **_kwargs):
            pass

        def run(self, prompt):
            assert prompt == "private prompt"
            return "private report"

    monkeypatch.setattr("trade_compass_agent.ops.prompt_jobs.ScheduledAgentSession", Session)
    for job in (live, deleted):
        PromptJobExecutor(config, store).execute(job)
    prompts.delete(deleted.id)
    job_run_events.synchronize(config)
    prompts.delete(live.id)

    day = f"{MONTH}-28"
    market = ZoneInfo("Asia/Shanghai")
    cutoff = datetime.fromisoformat(f"{day}T10:00").replace(tzinfo=market)
    legacy = config.data_dir / "legacy-job-runs.jsonl"
    legacy.write_text(json.dumps({"id": "older-run", "job_id": "close", "started_at": "2026-11-25T16:01:00", "ok": True}) + "\n")
    assert store.import_from_jsonl(legacy) == 1
    job_run_events.synchronize(config)
    legacy_events = service.why(original, day="2026-11-25")["events"]
    legacy_event, = legacy_events
    assert legacy_event["job_run"]["finish_missing"] and legacy_event["job_run"]["recorded_at"] == "2026-11-25T16:01:00"
    report = store.create_run("weekly", trigger="scheduler")
    store.complete_run(report, on_finished=lambda db: weekly_review.enqueue(db, run_id=report.id, cutoff=cutoff))
    with service.connect(write=True) as db:
        db.execute("UPDATE job_runs SET finished_at=? WHERE id=?", (cutoff.astimezone(timezone.utc).isoformat(), report.id))
        wake = cutoff.replace(hour=9, minute=9)
        missed_id = store.record_unstarted_skip(db, "premarket", "错过盘前时段", wake)
        premarket.record_missed_slot(db, missed_id, "错过盘前时段", cutoff.replace(hour=8, minute=50), wake, "pre_open")
    service.control(replacement, ControlInput(action="set_primary", expected_revision=1, request_id=uuid4().hex))

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(job_run_events.synchronize, [config] * 3))
    reopened = BotService(config.data_dir, config.memory_dir)
    assert events(reopened, replacement) == []
    assert reopened.why(original, day="2026-11-25")["events"] == legacy_events
    archived = {item["payload"]["job_run"]["job_id"]: item["payload"]["job_run"] for item in events(reopened, original)}
    assert archived[f"custom:{live.id}"]["name"] == "检查自选股"
    assert archived[f"custom:{deleted.id}"]["name"] == "自定义定时任务"
    assert "private" not in json.dumps(archived)
    assert archived["weekly"]["id"] == report.id and archived["premarket"]["status"] == "skipped"
    same_day = reopened.why(original, day=day)["events"]
    assert not any(event["kind"] == "weekly_publication" for event in same_day)
    assert any(event.get("reason") == "premarket_window_missed" for event in same_day)
    for job_id, expected in (("weekly", "weekly_publication"), ("premarket", "observation_gap")):
        entry, = [event for event in same_day if event.get("job_run", {}).get("job_id") == job_id]
        trace = reopened.why(original, event_id=entry["id"])["trace"]
        assert {event["kind"] for event in trace["events"]} == {job_run_events.KIND, expected}
