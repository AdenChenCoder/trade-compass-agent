"""Integration boundaries for lease ownership, scheduling and durable delivery."""
import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from trade_compass_agent.bots.models import MessageInput
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.config import AppConfig, LLMConfig
from trade_compass_agent.llm.providers import ChatCompletion
from trade_compass_agent.ops.research_tasks import (
    ControlResearchTask, CreateResearchTask, ResearchTaskService,
)
from trade_compass_agent.ops.tick_scheduler import TickScheduler
from trade_compass_agent.runtime.tools.research_tasks import research_task_receipts, tool_research_tasks


@pytest.fixture
def research(tmp_path, monkeypatch):
    cfg = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory",
                    data_provider="sample", llm=LLMConfig(provider="fixture"))
    service = ResearchTaskService(cfg.data_dir / "scheduler.db", config=cfg)
    task = service.create(CreateResearchTask(
        request_key="create", title="检查需求", original_request="跟踪研究假设",
        spec=dict(symbols=["SZ000001"], hypotheses=[dict(id="a", statement="需求变化", evidence_requirements=["公告"])],
                  schedule=dict(time="13:00", timezone="Asia/Shanghai"),
                  ends_at=datetime.now(timezone.utc) + timedelta(days=7),
                  budget=dict(max_checks=3, max_check_seconds=30))))["task"]
    monkeypatch.setattr(TickScheduler, "list_jobs", lambda self: [])
    return service, task["id"]


def control(service, task, action):
    return service.control(task, ControlResearchTask(
        request_key=uuid4().hex, expected_revision=service.get(task)["revision"], action=action))


def test_tick_respects_live_leases_and_restart(research, monkeypatch):
    s, task = research
    bot = BotService(s.config.data_dir, s.config.memory_dir)
    bid = bot.ensure_primary_bot()
    bot.send(bid, MessageInput(request_id=uuid4().hex, content="演练"))
    owner = bot.claim("coordinate")
    entered, release = threading.Event(), threading.Event()
    calls = []

    def answer(*args, **kwargs):
        calls.append(1)
        entered.set()
        assert release.wait(10)
        return ChatCompletion(json.dumps({"assessments": [
            dict(symbol="SZ000001", hypothesis_id="a", status="unresolved", explanation="资料不足")]}))

    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client",
                        lambda *_: SimpleNamespace(stream_complete=answer))
    first = TickScheduler(s.config)
    try:
        first._tick()
        assert entered.wait(5)
        other = TickScheduler(s.config, reap_on_init=True)
        other._tick()
        assert bot.heartbeat(owner)
        assert s.get(task)["execution"]["state"] == "running"
        assert s.list_checks(task)["total"] == 1
        other.shutdown()
    finally:
        release.set()
        assert first._join_workers()
        first.shutdown()
    assert len(calls) == 1
    assert not s.get(task)["execution"]["available"]
    row = s.list_checks(task)["checks"][0]
    assert row["status"] == "degraded"
    assert s.get_check(task, row["run_id"])["notification"]["state"] == "published"


def test_stale_bot_event_is_settled_without_replay(research):
    s, _ = research
    bot = BotService(s.config.data_dir, s.config.memory_dir)
    bid = bot.ensure_primary_bot()
    bot.send(bid, MessageInput(request_id=uuid4().hex, content="演练"))
    owner = bot.claim("coordinate")
    with bot.connect(write=True) as db:
        db.execute("UPDATE job_runs SET status='failed',error='stale run reaped: orphan' WHERE id=?", (owner["run_id"],))
        db.execute("UPDATE bot_runs SET lease_until='' WHERE run_id=?", (owner["run_id"],))
    for _ in range(2):
        bot.maintain(automatic=False, config=s.config)
    with bot.connect() as db:
        assert db.execute("SELECT state FROM bot_events WHERE id=?", (owner["event"]["id"],)).fetchone()[0] == "failed"
    assert not bot.claim("coordinate")


@pytest.mark.parametrize("action,expected", [("check_now", "published"), ("pause", "suppressed")])
def test_pending_notice_and_check_link(research, action, expected):
    s, task = research
    s.checks.maintain()
    claim = s.checks.claim()
    s.checks.finish(claim, error="unavailable", reason="execution_error")
    control(s, task, action)
    s.checks.deliver_pending()
    run = claim["run_id"]
    assert s.get_check(task, run)["notification"]["state"] == expected
    payload = json.loads(tool_research_tasks(s.config, "read_research_tasks",
                         dict(action="check", task_id=task, run_id=run),
                         actor="agent", user_message="查看这次检查", request_id="read"))
    assert payload["url"] == f"/research-tasks?task={task}&check={run}"
    assert payload["url"] in research_task_receipts("read_research_tasks", payload)[0][0]["message"]


def test_legacy_authorization_and_cancel_fence(research, monkeypatch):
    s, task = research
    with s._conn() as db:
        db.execute("UPDATE research_tasks SET record_json=json_remove(record_json,'$.execution_authorized')")
    scheduler = TickScheduler(s.config)
    queued = []
    monkeypatch.setattr(scheduler, "_dispatch", lambda name, execute: queued.append(execute))
    scheduler._tick()
    assert not queued and s.get(task)["execution"]["state"] == "activation_required"
    control(s, task, "activate")
    scheduler._tick()
    assert len(queued) == 1
    control(s, task, "cancel")
    queued[0]()
    scheduler._tick()
    assert len(queued) == 1
    assert s.list_checks(task)["checks"][0]["publication_state"] == "superseded"
    scheduler.shutdown()


def test_restart_retry_and_budget(research, monkeypatch):
    s, task = research
    now = [s._now()]
    s._clock = lambda: now[0]
    s.checks.maintain()
    lost = s.checks.claim()
    now[0] += timedelta(seconds=31)
    s.checks.maintain()
    assert not s.checks.valid(lost)
    assert not s.checks.claim()
    now[0] += timedelta(seconds=61)
    scheduler = TickScheduler(s.config)
    scheduler._research = s
    monkeypatch.setattr(scheduler, "_dispatch", lambda name, execute: None)
    scheduler._tick()
    second = s.list_checks(task)["checks"][-1]
    assert second["trigger_kind"] == "retry" and second["retry_of"] == lost["run_id"]
    now[0] += timedelta(seconds=31)
    scheduler._tick()
    assert s.list_checks(task)["total"] == 2
    control(s, task, "check_now")
    scheduler._tick()
    now[0] += timedelta(seconds=100)
    scheduler._tick()
    assert s.get(task)["execution"]["state"] == "budget_exhausted"
    scheduler.shutdown()


def test_research_key_is_scoped_to_conversation_and_turn(research, monkeypatch):
    from trade_compass_agent.runtime.loop import AgentLoop
    from trade_compass_agent.runtime.market_stack import MarketStack
    from trade_compass_agent.runtime.session import SessionStore
    from trade_compass_agent.runtime.tools.registry import ToolRegistry

    s, task = research
    args = dict(title="检查需求", spec=s.get(task)["spec"])
    writes = []
    original = ToolRegistry.set_trade_context

    def capture(registry, *a, **kw):
        original(registry, *a, **kw)
        writes.append(json.loads(registry.execute("create_research_task", dict(args)))["data"])

    monkeypatch.setattr(ToolRegistry, "set_trade_context", capture)
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client",
                        lambda *_: SimpleNamespace(stream_complete=lambda *a, **kw: ChatCompletion("已处理")))
    for session, turn in [("one", "a"), ("one", "a"), ("one", "b"), ("two", "a")]:
        loop = AgentLoop(config=s.config, stack=MarketStack.from_config(s.config),
                         session_store=SessionStore(s.config.data_dir / "agent_sessions"))
        loop.run_turn("创建研究任务", session_id=session, turn_id=turn)
    assert [r["replayed"] for r in writes] == [False, True, False, False]


def test_late_completion_cannot_publish_after_deadline(research):
    s, task = research
    s.checks.maintain()
    check = s.checks.claim()
    late = s._now() + timedelta(seconds=31)
    s._clock = lambda: late
    assert not s.checks.finish(check, result={"outcome": "baseline"})
    row = s.get_check(task, check["run_id"])
    assert row["status"] == "timed_out" and row["result"] is None
    assert row["notification"]["state"] == "pending"


@pytest.mark.parametrize("already_queued", [False, True])
def test_merged_research_checks_wait_for_trading_day_after_downtime(tmp_path, already_queued):
    now = [datetime(2026, 12, 30, 8, tzinfo=timezone.utc)]
    config = AppConfig(data_dir=tmp_path/"data", memory_dir=tmp_path/"memory", llm=LLMConfig(provider="fixture"))
    service = ResearchTaskService(config.data_dir/"scheduler.db", clock=lambda: now[0], config=config)
    task = service.create(CreateResearchTask(
        request_key="calendar", title="检查需求", original_request="持续复查",
        spec=dict(symbols=["SZ000001"], hypotheses=[dict(id="a", statement="需求变化", evidence_requirements=["公告"])],
                  schedule=dict(time="13:00", timezone="Asia/Shanghai"),
                  ends_at=now[0] + timedelta(days=10), budget=dict(max_checks=5, max_check_seconds=30))))["task"]
    service.checks.maintain()
    check = service.checks.claim()
    assert check["trigger_kind"] == "baseline"
    assert service.checks.finish(check, result=dict(outcome="inconclusive", summary="未取得公告。", changes=[], gaps=[], assessments=[]))
    if already_queued:
        now[0] = datetime(2026, 12, 31, 5, tzinfo=timezone.utc)
        service.checks.maintain()
        assert service.list_checks(task["id"])["total"] == 2
    service = ResearchTaskService(config.data_dir/"scheduler.db", clock=lambda: now[0], config=config)
    for day in (1, 2, 3):
        now[0] = datetime(2027, 1, day, 7, tzinfo=timezone.utc)
        service.checks.maintain()
        assert service.checks.claim() is None
    now[0] = datetime(2027, 1, 4, 5, tzinfo=timezone.utc)
    service.checks.maintain()
    service.checks.maintain()
    assert service.list_checks(task["id"])["total"] == 2
    assert service.checks.claim()["trigger_kind"] == "scheduled"
