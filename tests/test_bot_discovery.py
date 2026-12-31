from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest

from trade_compass_agent.bots.models import Action, ControlInput, CreateBot, MessageInput
from trade_compass_agent.bots.runtime import BotExecutor, BotSupervisor
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.config import AppConfig, LLMConfig
from trade_compass_agent.evaluation.discovery_bot import BotDiscovery
from trade_compass_agent.evaluation.discovery_schedule import Frame, Plan
from trade_compass_agent.llm.providers import ChatCompletion
from trade_compass_agent.runtime.exceptions import ModelRateLimited


def setup_lane(tmp_path, *, budget=8, authorized=True, effect=None):
    config = AppConfig(data_dir=tmp_path/"data", memory_dir=tmp_path/"memory",
                       llm=LLMConfig(provider="codex", model="test"))
    service = BotService(config.data_dir, config.memory_dir)
    bot = service.create(CreateBot(name="研究", instructions="独立核查", request_id=uuid4().hex,
                                   budget={"runs_per_day": budget}, autonomy_enabled=authorized))
    plan = Plan(sessions=["2022-01-04", "2022-01-05"], topics={}, total=2, daily=1, exploration=1)
    seen = []

    def complete(messages, *, tools):
        assert not tools
        seen.append(json.loads(messages[1].content))
        if effect:
            effect()
        return ChatCompletion(provider="codex", model="test", content=json.dumps(
            dict(question="重点", reason="依据", risk="风险", follow_up="new_filing", evidence=[seen[-1]["latest"]])))

    lane = BotDiscovery(service, bot["id"], plan, factory=lambda _: SimpleNamespace(complete=complete))
    if authorized:
        lane.advance(Frame(day=plan.sessions[0], closes={}, filings=[
            dict(subject="C", available=plan.sessions[0], id="d1", text="公开数据")]))
    return config, service, lane, seen


def claim(config, svc, lane):
    return svc.claim("work", config=config, discovery=lane)


def runs(svc):
    with svc.connect() as db:
        return [tuple(r) for r in db.execute(
            "SELECT purpose,status FROM bot_runs JOIN job_runs ON run_id=id ORDER BY bot_runs.rowid")]


def send(svc, lane):
    svc.send(lane.bot_id, MessageInput(request_id=uuid4().hex, content="现有委托"))


def control(svc, lane, action, rev=1):
    svc.control(lane.bot_id, ControlInput(action=action, request_id=uuid4().hex, expected_revision=rev))


def test_real_supervisor_work_slot_no_delivery_and_restart(tmp_path):
    cfg, svc, lane, seen = setup_lane(tmp_path)
    assert svc.claim("work", config=cfg) is None
    before = svc.snapshot(lane.bot_id, config=cfg)["messages"]
    for i in range(2):
        sup = BotSupervisor(cfg, automatic=False, research_automatic=True, discovery=lane)
        try:
            sup.tick()
            future, c = next(iter(sup.active.values()))
            assert c["purpose"] == "work" and c["event"] is None
            future.result(timeout=10)
            sup.tick()
            assert not sup.active
        finally:
            sup.stop()
        assert runs(svc) == [("work", "completed")]*(i+1)
        assert len(seen) == i+1 and svc.snapshot(lane.bot_id, config=cfg)["messages"] == before
        svc = BotService(cfg.data_dir, cfg.memory_dir)
        lane = BotDiscovery(svc, lane.bot_id, lane.plan, factory=lane.factory)
        if not i:
            day = lane.plan.sessions[1]
            lane.advance(Frame(day=day, closes={}, filings=[dict(subject="C", available=day, id="d2", text="新数据")]))
    assert seen[-1]["previous"]["question"] == "重点"
    assert lane.snapshot()["used"] == 2


def test_budget_and_coordinate_priority(tmp_path):
    cfg, svc, lane, seen = setup_lane(tmp_path, budget=2)
    send(svc, lane)
    front = svc.claim("coordinate", config=cfg)
    assert front and not claim(cfg, svc, lane)
    svc.finish(front, Action(kind="reply", text="收到。"))
    assert not claim(cfg, svc, lane)
    send(svc, lane)
    assert svc.claim("coordinate", config=cfg)
    assert not seen and not lane.snapshot()["used"]


def test_revoke_during_model(tmp_path):
    start, release = Event(), Event()

    def effect():
        start.set()
        assert release.wait(5)
    cfg, svc, lane, seen = setup_lane(tmp_path, effect=effect)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(BotExecutor(cfg, svc).execute, claim(cfg, svc, lane))
        assert start.wait(4)
        control(svc, lane, "pause_autonomy")
        control(svc, lane, "resume_autonomy", 2)
        release.set()
        future.result(timeout=6)
    assert runs(svc) == [("work", "skipped")]
    assert not claim(cfg, svc, lane) and len(seen) == 1
    assert lane.snapshot()["topics"]["new/C"]["status"] == "uncertain"


def test_shared_cooldown_from_discovery(tmp_path):
    until = datetime.now(timezone.utc)+timedelta(minutes=2)

    def effect():
        raise ModelRateLimited(until, provider="codex", model="test")
    cfg, svc, lane, seen = setup_lane(tmp_path, effect=effect)
    BotExecutor(cfg, svc).execute(claim(cfg, svc, lane))
    assert runs(svc) == [("work", "model_limited")]
    assert lane.snapshot()["used"] == 0
    send(svc, lane)
    reopened = BotService(cfg.data_dir, cfg.memory_dir)
    assert not reopened.claim("coordinate", config=cfg)
    assert not claim(cfg, reopened, lane)
    assert len(seen) == 1


def test_concurrent_claim_and_stale_lease(tmp_path):
    cfg, svc, lane, seen = setup_lane(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        requests = list(pool.map(lambda _: claim(cfg, BotService(cfg.data_dir, cfg.memory_dir), lane), range(4)))
    [old] = [item for item in requests if item]
    with svc.connect(write=True) as db:
        db.execute("UPDATE bot_runs SET lease_until='2000-01-01' WHERE run_id=?", (old["run_id"],))
    svc.maintain(automatic=False, research_automatic=True, config=cfg)
    current = claim(cfg, svc, lane)
    assert current and not svc.valid(old)
    assert svc.valid(current)
    BotExecutor(cfg, svc).execute(current)
    assert runs(svc) == [("work", "timed_out"), ("work", "completed")]
    assert len(seen) == 1 and not svc.snapshot(lane.bot_id, config=cfg)["messages"]


def test_permission_and_scope_guards(tmp_path):
    cfg, svc, lane, seen = setup_lane(tmp_path, authorized=False)
    assert not claim(cfg, svc, lane)
    with pytest.raises(PermissionError):
        lane.advance(Frame(day=lane.plan.sessions[0], closes={}))
    with pytest.raises(ValueError):
        claim(cfg, BotService(tmp_path/"other", cfg.memory_dir), lane)
    assert not seen


def test_saved_capabilities_and_grant_revocation(tmp_path):
    cfg, svc, lane, seen = setup_lane(tmp_path)
    with svc.connect(write=True) as db:
        bot = svc._bot(db, lane.bot_id)
        bot["spec"]["capabilities"]["pdf_filing_evidence"] = False
        svc._save_bot(db, bot)
    assert not claim(cfg, svc, lane)
    with svc.connect(write=True) as db:
        bot["spec"]["capabilities"]["pdf_filing_evidence"] = True
        svc._save_bot(db, bot)
    c = claim(cfg, svc, lane)
    assert svc.valid(c)
    lane.revoke()
    assert not svc.valid(c)
    BotExecutor(cfg, svc).execute(c)
    assert not seen and not claim(cfg, svc, lane)
    assert runs(svc) == [("work", "skipped")]


def test_explicit_work_still_has_a_slot(tmp_path):
    cfg, svc, lane, _ = setup_lane(tmp_path)
    review = claim(cfg, svc, lane)
    send(svc, lane)
    front = svc.claim("coordinate", config=cfg)
    svc.finish(front, Action(kind="start_work", title="委托", objective="用户指派"))
    work = svc.claim("work", config=cfg)
    assert work["work"]["title"] == "委托" and "discovery" not in work
    assert not claim(cfg, svc, lane)
    assert svc.valid(review)


def test_cooldown_ends_then_resumes_only_once(tmp_path):
    attempts = []

    def effect():
        attempts.append(1)
        if len(attempts) == 1:
            raise ModelRateLimited(datetime.now(timezone.utc)+timedelta(seconds=60), provider="codex")

    cfg, svc, lane, _ = setup_lane(tmp_path, effect=effect)
    executor = BotExecutor(cfg, svc)
    executor.execute(claim(cfg, svc, lane))
    assert not claim(cfg, svc, lane)
    with svc.connect(write=True) as db:
        db.execute("UPDATE bot_model_cooldowns SET limited_until='2000-01-01'")
    reopened = BotDiscovery(svc, lane.bot_id, lane.plan, factory=lane.factory)
    executor.execute(claim(cfg, svc, reopened))
    assert runs(svc) == [("work", "model_limited"), ("work", "completed")]
    assert not claim(cfg, svc, reopened) and reopened.snapshot()["used"] == 1


def test_usage_scope_is_the_claim_not_a_temporary_replay(tmp_path):
    from trade_compass_agent.llm.usage import current_llm_usage_context

    cfg, svc, lane, seen = setup_lane(tmp_path)
    factory = lane.factory
    usage = []

    def capture(config):
        usage.append((config.data_dir, current_llm_usage_context().run_id))
        return factory(config)
    lane.factory = capture
    c = claim(cfg, svc, lane)
    BotExecutor(cfg, svc).execute(c)
    assert usage == [(cfg.data_dir, c["run_id"])]
    assert len(seen) == 1 and runs(svc) == [("work", "completed")]


def test_amended_source_cancels_stale_claim(tmp_path):
    from trade_compass_agent.evaluation.discovery_schedule import Disclosure

    cfg, svc, lane, seen = setup_lane(tmp_path)
    old = claim(cfg, svc, lane)
    lane.publish(Disclosure(id="d2", subject="C", text="更正数据", available=lane.plan.sessions[0], supersedes="d1"))
    assert not svc.valid(old)
    BotExecutor(cfg, svc).execute(old)
    current = claim(cfg, svc, lane)
    BotExecutor(cfg, svc).execute(current)
    assert runs(svc) == [("work", "skipped"), ("work", "completed")]
    assert len(seen) == 1 and list(seen[0]["disclosures"]) == ["d2"]


@pytest.mark.parametrize("budget,reason", [(1, "reserved_for_user"), (2, "daily_limit"), (3, None)])
def test_discovery_admission_status_matches_work_slot_across_restart(tmp_path, budget, reason):
    from trade_compass_agent.bots.discovery import history
    from trade_compass_agent.bots.discovery_review import inbox

    cfg, svc, lane, seen = setup_lane(tmp_path, budget=budget)
    send(svc, lane)
    front = svc.claim("coordinate", config=cfg)
    svc.finish(front, Action(kind="reply", text="收到。"))
    restored = BotService(cfg.data_dir, cfg.memory_dir)
    actual = history(restored, lane.bot_id)
    assert actual["status"] == "pending" and not seen
    assert inbox(restored, lane.bot_id)["waiting"] == actual["waiting"]
    if reason:
        assert not claim(cfg, svc, lane) and actual["waiting"]["reason"] == reason
        assert ("reset_at" in actual["waiting"]) == (budget > 1)
    else:
        assert actual["waiting"] is None and claim(cfg, svc, lane)
