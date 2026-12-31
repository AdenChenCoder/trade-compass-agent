"""The application scheduler owns acquisition, the normal work slot owns the turn."""
from datetime import date, datetime
import json
from types import SimpleNamespace

import pytest

from test_discovery_worker import public_feed, setup
from trade_compass_agent.bots import discovery as worker
from trade_compass_agent.bots.runtime import BotSupervisor
from trade_compass_agent.llm.providers import ChatCompletion


def binding(args, **options):
    return json.dumps(dict(bot_id=args.bot_id, start=str(args.start), end=str(args.end),
                           period=str(args.period), **options))


def at(monkeypatch, day, hour=20):
    monkeypatch.setattr(worker, "datetime", SimpleNamespace(now=lambda zone: datetime(
        day.year, day.month, day.day, hour, tzinfo=zone)))


def prepare(sup):
    sup.tick()
    future = sup.resident.future
    assert future
    future.result(timeout=10)
    sup.tick()


def start(cfg, args):
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    sup.enable_native(binding(args))
    return sup


def test_resident_without_request_recovers_and_extends(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    calls = []
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    monkeypatch.setattr(worker.shadow, "_report", lambda *a: {})
    def run(messages, *, execute_tool, timeout, max_calls, **kw):
        assert timeout is max_calls is None
        execute_tool(SimpleNamespace(name="read_snapshot", arguments='{"key":"*"}'))
        calls.append(1)
        return ChatCompletion(provider="codex", model="test", content="复查")
    class Lane(worker.BotDiscovery):
        def __init__(self, *params):
            super().__init__(*params, factory=lambda _: SimpleNamespace(run_agent=run))
    monkeypatch.setattr(worker, "BotDiscovery", Lane)
    for i, day in enumerate([args.start, args.end, date(2026, 1, 8), date(2026, 1, 8)]):
        at(monkeypatch, day)
        sup = start(cfg, args)
        try:
            prepare(sup)
            if i < 3:
                (future, claim), = sup.active.values()
                assert claim["purpose"] == "work" and claim["deadline"] is None
                future.result(timeout=10)
                prepare(sup)
            assert not sup.active
            assert sup.status()["discovery"]["stage"] == "waiting"
            assert len(calls) == min(i+1, 3)
        finally:
            sup.stop()
    assert len(worker.history(svc, args.bot_id)["native_reviews"]) == 3
    assert not svc.snapshot(args.bot_id, config=cfg)["messages"]


@pytest.mark.parametrize("case", ["early", "missed", "cooldown", "shutdown"])
def test_no_implicit_replay(tmp_path, monkeypatch, case):
    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.end if case == "missed" else args.start, 18 if case == "early" else 20)
    calls = []
    def capture(*a, **kw):
        calls.append(1)
        if case == "shutdown":
            sup.stop_event.set()
            return public_feed(*a, **kw)
        raise TimeoutError()
    monkeypatch.setattr(worker.shadow, "capture", capture)
    sup = start(cfg, args)
    try:
        if case == "shutdown":
            sup.tick()
            assert sup.resident.future.result(timeout=10)["stage"] == "stopping"
            assert len(calls) == 1
        else:
            prepare(sup)
            assert sup.status()["discovery"]["stage"] == ("waiting" if case == "early" else case)
        assert sup.resident.lane.snapshot()["index"] == -1 and not sup.active
    finally:
        sup.stop()
    if case == "cooldown":
        sup = start(cfg, args)
        try:
            prepare(sup)
            assert sup.status()["discovery"]["stage"] == "cooldown" and len(calls) == 1
        finally:
            sup.stop()
    if case in ("early", "missed"):
        assert not calls


def test_disabled_and_invalid_binding_do_not_enable_research(tmp_path):
    svc, cfg, args = setup(tmp_path)
    sup = BotSupervisor(cfg, automatic=False)
    try:
        with pytest.raises(ValueError):
            sup.enable_native(binding(args))
        assert "discovery" not in sup.status()
    finally:
        sup.stop()
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        sup.enable_native(binding(args, research_account="private"))
        sup.tick()
        assert sup.status()["discovery"]["stage"] == "blocked"
        assert worker.history(svc, args.bot_id)["status"] == "not_started"
    finally:
        sup.stop()


def test_service_handles_chat_and_explicit_work_during_observation(tmp_path, monkeypatch):
    from threading import Event
    from trade_compass_agent.bots.models import Action, MessageInput

    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    entered, release = Event(), Event()
    sup = start(cfg, args)
    executed = []

    def slow(*a, **kw):
        entered.set()
        assert release.wait(10)
        return public_feed(*a, **kw)

    def execute(claim, **kwargs):
        executed.append(claim["purpose"])
        if claim["purpose"] == "coordinate":
            svc.finish(claim, Action(kind="start_work", title="明确委托", objective="复核笔记"))
        else:
            assert claim["work"]["title"] == "明确委托"
            svc.finish(claim, Action(kind="finish_work", text="完成笔记复核。"))

    monkeypatch.setattr(worker.shadow, "capture", slow)
    monkeypatch.setattr(sup.executor, "execute", execute)
    try:
        sup.tick()
        assert entered.wait(5)
        svc.send(args.bot_id, MessageInput(request_id="direct-request", content="复核笔记"))
        sup.tick()
        for future, _ in sup.active.values():
            future.result(timeout=5)
        sup.tick()
        for future, _ in sup.active.values():
            future.result(timeout=5)
        assert executed == ["coordinate", "work"] and not sup.resident.future.done()
        assert svc.snapshot(args.bot_id, config=cfg)["messages"][-1]["content"] == "完成笔记复核。"
    finally:
        sup.stop_event.set()
        release.set()
        sup.stop()
        assert sup.resident.future.result(timeout=5)["stage"] == "stopping"


def test_native_service_cannot_adopt_legacy_book(tmp_path):
    from test_bot_discovery import setup_lane
    cfg, svc, old, seen = setup_lane(tmp_path)
    before = old.snapshot()
    _, _, args = setup(tmp_path / "other")
    args.bot_id = old.bot_id
    sup = start(cfg, args)
    try:
        sup.tick()
        with pytest.raises(ValueError, match="不能切换"):
            sup.resident.future.result(timeout=5)
        sup.tick()
        assert sup.status()["discovery"]["stage"] == "blocked"
        assert not seen and before == old.snapshot()
    finally:
        sup.stop()
