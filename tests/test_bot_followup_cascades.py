import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from bot_contract_helpers import report_reply
from trade_compass_agent import cli
from trade_compass_agent.bots import runtime, store
from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.models import Action, CreateBot, MessageInput, ResolveAttentionInput
from trade_compass_agent.bots.runtime import build_prompt
from trade_compass_agent.bots.store import BotError, BotService


@pytest.fixture
def scene(tmp_path, monkeypatch):
    clock = SimpleNamespace(at=datetime(2026, 12, 3, 6, tzinfo=timezone.utc))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.at.astimezone(tz)

    monkeypatch.setattr(store, "datetime", Clock)
    return BotService(tmp_path / "data", tmp_path / "memory"), clock


def start(service, bot, content, *, responsibility=False):
    if not responsibility:
        service.send(bot, MessageInput(request_id=uuid4().hex, content=content))
    claim = service.claim("coordinate")
    assert claim
    service.finish(claim, Action(kind="start_work", title=content, objective=content))
    return next(work["id"] for work in service.snapshot(bot)["work"] if work["origin_event_id"] == claim["event"]["id"])


def schedule(service, work, when):
    claim = service.claim("work", work_id=work)
    assert claim
    service.finish(claim, Action(kind="schedule_wakeup", text="未经核实的提议正文", wake_at=when))
    return claim


def test_replay_distinguishes_queueing_from_after_close_execution_and_retry(scene, client):
    service, clock = scene
    bot = client.get("/api/bots").json()["primary_bot_id"]
    work = start(service, bot, "下午核对原报告")
    route = f"/api/bots/{bot}/why?work={work}"
    due = clock.at + timedelta(minutes=20)
    original_run = schedule(service, work, due)["run_id"]
    clock.at = due
    service.maintain()

    def release():
        events = client.get(route).json()["causal_chain"]
        return next(event for event in events if event["kind"] == "work_wakeup_released")

    queued = release()
    assert queued["scheduled_for"] == queued["actual_wake_at"] == due.isoformat()
    assert queued["market_phase"] == "trading" and not queued.get("executions")

    clock.at = due + timedelta(minutes=70)
    claim = service.claim("work", work_id=work)
    first_start = clock.at.isoformat()
    assert claim["delayed_followup"]["actual_wake_at"] == first_start
    assert claim["delayed_followup"]["market_phase"] == "post_close"
    service.finish(claim, Action(kind="continue_work"))
    clock.at += timedelta(minutes=1)
    reopened = BotService(service.data_dir, service.memory_dir)
    retry = reopened.claim("work", work_id=work)
    reopened.finish(retry, Action(kind="finish_work", text="核对已结束。"))

    executions = [
        {"run_id": claim["run_id"], "started_at": first_start, "market_phase": "post_close"},
        {"run_id": retry["run_id"], "started_at": clock.at.isoformat(), "market_phase": "post_close"},
    ]
    assert release() == {**queued, "executions": executions}
    assert all(run["run_id"] != original_run for run in release()["executions"])
    assert reopened.why(bot, work_id=work) == client.get(route).json()
    with reopened.connect(write=True) as db:
        db.execute("UPDATE job_runs SET started_at=NULL WHERE id=?", (retry["run_id"],))
    assert release()["executions"] == executions[:1]


@pytest.mark.parametrize("starts_late", [False, True])
def test_followup_report_uses_persisted_first_execution_not_review_time(scene, client, monkeypatch, starts_late):
    service, clock = scene
    from trade_compass_agent.config import AppConfig

    monkeypatch.setattr(runtime, "datetime", store.datetime)
    clock.at = datetime(2026, 12, 3, 1, 40, tzinfo=timezone.utc)
    config = AppConfig(data_dir=service.data_dir, memory_dir=service.memory_dir)
    bot = client.get("/api/bots").json()["primary_bot_id"]
    work = start(service, bot, "核对 000001 收盘资料及本次复查的计划和实际时点。")
    planned = datetime(2026, 12, 3, 2, 0, tzinfo=timezone.utc)
    schedule(service, work, planned)
    first_start = clock.at = planned + timedelta(hours=5, minutes=30) if starts_late else planned
    service.maintain()
    first = service.claim("work", work_id=work)
    completed_day = "2026-12-03" if starts_late else "2026-12-02"
    service.checkpoint(first, [("get_bars", json.dumps({"symbol": "000001", "bars": [
        {"timestamp": f"{completed_day}T15:00:00+08:00", "close": 10.63},
    ]}))], Action(kind="finish_work", text="本次核对取得日线资料。"))

    clock.at += timedelta(minutes=20)
    reopened = BotService(service.data_dir, service.memory_dir)
    review = reopened.claim("work", work_id=work)
    assert review["delayed_followup"]["actual_wake_at"] == clock.at.isoformat()
    coverage = []

    def complete(messages, **_kwargs):
        request = json.loads(messages[-1].content)
        if "coverage_schema" in request:
            coverage.append(request["report"])
        return report_reply(messages, metrics={"close"})

    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client",
                        lambda _config: SimpleNamespace(stream_complete=complete))
    runtime.BotExecutor(config, reopened).execute(review)
    view = client.get(f"/api/bots/{bot}").json()
    result, = view["work"]
    assert result["state"] == "completed" and "10.63" in result["outcome"]
    assert view["messages"][-1]["content"] == result["outcome"]
    saved, = (config.data_dir / "report_artifacts").glob("*.json")
    artifact = json.loads(saved.read_text())
    if starts_late:
        assert "原定 2026-12-03 10:00:00" in result["outcome"]
        assert "实际于 2026-12-03 15:30:00" in result["outcome"]
        assert "本次复查未覆盖该时段" in coverage[0]
        assert "15:50" not in result["outcome"]
        assert datetime.fromisoformat(artifact["followup_timing"]["started_at"]) == first_start
        assert artifact["followup_timing"]["market_phase"] == "post_close"
    else:
        assert "本次复查未覆盖该时段" not in result["outcome"]
        assert "followup_timing" not in artifact


@pytest.mark.parametrize(("goal", "submitted"), [("current", False), ("history", False), ("current", True),
                                               ("history", True), ("available", True), ("analysis", True)])
def test_followup_reviews_saved_daily_data_and_checks_what_user_requested(scene, client, monkeypatch, goal, submitted):
    from trade_compass_agent.config import AppConfig
    from trade_compass_agent.llm.providers import ChatCompletion

    service, clock = scene
    monkeypatch.setattr(runtime, "datetime", store.datetime)
    clock.at = datetime(2026, 12, 3, 1, 40, tzinfo=timezone.utc)
    config = AppConfig(data_dir=service.data_dir, memory_dir=service.memory_dir)
    bot = client.get("/api/bots").json()["primary_bot_id"]
    missing_current_close = goal == "current"
    current_requirement = "若启动时已经收盘，核对 000001 的 12 月 3 日收盘价。"
    request = "按计划复查。" + current_requirement + "请说明实际观察时段。" if goal in {"current", "available"} else "核对 000001 的 12 月 1 日收盘价。"
    if goal == "analysis":
        request = "核对 000001 的 12 月 1 日与 2 日之间收盘价变化，并说明方向。"
    work = start(service, bot, request)
    planned = datetime(2026, 12, 3, 2, 0, tzinfo=timezone.utc)
    schedule(service, work, planned)
    clock.at = datetime(2026, 12, 3, 7, 30, tzinfo=timezone.utc)
    service.maintain()
    bars = [
        {"timestamp": "2026-12-01T15:00:00+08:00", "close": 9.50, "volume": 1000, "source": "baostock"},
        {"timestamp": "2026-12-02T15:00:00+08:00", "close": 9.87, "volume": 1000, "source": "baostock"},
    ]
    if goal == "available":
        bars.append({"timestamp": "2026-12-03T15:00:00+08:00", "close": 10.63, "volume": 1000, "source": "baostock"})
    evidence = [("get_bars", json.dumps({"symbol": "000001", "timeframe": "1d", "provider": "baostock",
        "_meta": {"is_sample": False, "is_cached": False}, "bars": bars}))]
    limit = service.snapshot(bot)["bot"]["spec"]["budget"]["continuation_limit"]
    finish = Action(kind="finish_work", text="根据取得的资料说明原委托。") if submitted else None
    for _ in range(1 if submitted else limit):
        service.checkpoint(service.claim("work", work_id=work), evidence, finish)
        clock.at += timedelta(seconds=1)

    composed = []
    reasoning = "这两次观察显示收盘价上升。"

    def complete(messages, **_kwargs):
        payload = json.loads(messages[-1].content)
        if "schema" in payload:
            assert goal == "analysis"
            composed.append(payload["draft"])
        if "audit_items" in payload or "extraction_items" in payload:
            assert composed  # Only the original model-written analysis requires factual review here.
        if "coverage_schema" in payload:
            assert "实际于 2026-12-03 15:30:00" in payload["report"]
            assert "9.87" in payload["report"] and "2026-12-02" in payload["report"]
            assert "9.5" in payload["report"] and "2026-12-01" in payload["report"]
            if goal == "analysis":
                missing = [] if composed else [{"kind": "content", "requirement": request, "reason": "仍需比较收盘方向"}]
                return ChatCompletion(content=json.dumps({"missing": missing}))
            if goal == "available":
                assert "10.63" in payload["report"] and not payload["gaps"]
                return ChatCompletion(content='{"missing":[]}')
            gap, = payload["gaps"]
            assert "未取得 000001 在 2026-12-03" in gap["text"]
            if missing_current_close:
                assert payload["request_spans"]["request-2"] == current_requirement
            missing = [{"kind": "requested_data", "requirement": current_requirement, "reason": "仅取得前日数据",
                        "request_ref": "request-2"}] if missing_current_close else []
            return ChatCompletion(content=json.dumps({"missing": missing}))
        return report_reply(messages, metrics={"close"}, inference=reasoning if composed else None)

    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client",
                        lambda _config: SimpleNamespace(stream_complete=complete))
    monkeypatch.setattr(runtime.AgentLoop, "from_config", lambda *_a, **_kw: pytest.fail("unexpected acquisition"))
    reopened = BotService(service.data_dir, service.memory_dir)
    runtime.BotExecutor(config, reopened).execute(reopened.claim("work", work_id=work))
    route = f"/api/bots/{bot}"
    view = client.get(route).json()
    outcome, = view["work"]
    assert outcome["state"] == "completed" and view["messages"][-1]["content"] == outcome["outcome"]
    assert (outcome.get("evidence_state") == "partial") is missing_current_close
    assert len(view["attentions"]) == 0
    final, = (config.data_dir / "report_artifacts").glob("*.json")
    artifact = json.loads(final.read_text())
    verification = artifact["verification"]
    assert verification["status"] == ("incomplete" if missing_current_close else "complete")
    assert verification["data"] == ("insufficient" if missing_current_close else "available")
    assert {item["code"] for item in verification["findings"]} == ({"declared_gap"} if missing_current_close else set())
    if missing_current_close:
        requirement, = artifact["review"]["missing"]
        assert requirement["request_quote"] == current_requirement
        assert requirement["gap_ids"] == ["daily-close-coverage"]
    if goal == "analysis":
        assert composed == [finish.text] and reasoning in outcome["outcome"]
        assert artifact["saved_daily_coverage_review"]["findings"][0]["code"] == "required_content_missing"
    assert reopened.claim("work", work_id=work) is None
    assert reopened.snapshot(bot)["messages"] == view["messages"]


def test_saved_daily_review_requires_an_eligible_close_and_never_ignores_another_instrument(tmp_path):
    from trade_compass_agent.bots.followup_report import saved_daily_report

    def bars(symbol, timestamp):
        return "get_bars", json.dumps({"symbol": symbol, "timeframe": "1d", "provider": "baostock",
            "bars": [{"timestamp": timestamp, "close": 9.87}]})

    day = datetime(2026, 12, 3, 7, 30, tzinfo=timezone.utc).date()
    prior = bars("000001", "2026-12-02T15:00:00+08:00")
    target = bars("000001", "2026-12-03T15:00:00+08:00")
    another = bars("000002", "2026-12-02T15:00:00+08:00")
    assert saved_daily_report([prior], "scope", day) is not None
    assert saved_daily_report([prior, target], "scope", day) is None
    assert saved_daily_report([prior, target], "scope", day, data_dir=tmp_path) is None  # Today's row has no proof of volume.
    assert saved_daily_report([prior, another], "scope", day) is None


def test_runtime_daily_gap_must_match_the_original_receipt():
    from trade_compass_agent.bots.followup_report import saved_daily_report
    from trade_compass_agent.runtime.report_coverage import FollowupDestination
    from trade_compass_agent.runtime.bot_report_publication import publish_report

    started = datetime(2026, 12, 3, 7, 30, tzinfo=timezone.utc)
    prior = ("get_bars", json.dumps({"symbol": "000001", "timeframe": "1d", "provider": "baostock",
        "bars": [{"timestamp": "2026-12-02T15:00:00+08:00", "close": 9.87}]}))
    current = ("get_bars", json.dumps({"symbol": "000001", "timeframe": "1d", "provider": "baostock",
        "bars": [{"timestamp": "2026-12-03T15:00:00+08:00", "close": 10.63}]}))
    document = saved_daily_report([prior], "scope", started.date())
    _, gap = document.items
    destination = FollowupDestination(bot_id="bot", work_id="work", scheduled_for=started - timedelta(hours=4),
                                      started_at=started, market_phase="post_close", daily_close_gap=gap)
    with pytest.raises(ValueError, match="original daily receipts"):
        publish_report(task="核对收盘", draft="", tool_results=[prior, current], run_scope="scope",
                       publication_destination=destination, prepared_document=document,
                       call=lambda *_: pytest.fail("unproven scope reached review"))


def test_daily_coverage_rejects_an_instruction_reference_it_was_not_given():
    from trade_compass_agent.runtime.bot_report_contract import Gap
    from trade_compass_agent.runtime.report_coverage import DailyCoverageReview, daily_request_spans

    spans = daily_request_spans(json.dumps({"instructions": [{"content": "核对 12 月 2 日。请说明资料时点。"}]}))
    gap = Gap(id="daily-close-coverage", type="gap", section="gaps", text="未取得 12 月 3 日收盘资料。")
    review = DailyCoverageReview.model_validate({"missing": [{"kind": "requested_data", "requirement": "12 月 3 日收盘资料",
        "reason": "未取得该日数据", "request_ref": "request-9"}]})
    with pytest.raises(ValueError, match="submitted instruction span"):
        review.bind(spans, gap)


def test_cascade_limit_preserves_followups_before_and_after_human_reply_and_restart(scene, client, monkeypatch, capsys):
    service, clock = scene
    bot = client.get("/api/bots").json()["primary_bot_id"]
    route = f"/api/bots/{bot}"
    work = start(service, bot, "复查原委托")
    plan = service.why(bot, work_id=work)
    root, first = plan["causal_chain"]
    assert (root["hop_count"], first["hop_count"], first["parent_event_id"]) == (0, 1, root["id"])
    for hop in range(2, 7):
        due = clock.at + timedelta(minutes=10)
        claim = schedule(service, work, due)
        if hop == 3:
            followup = claim["delayed_followup"]
            assert followup["market_phase"] == "post_close"
            assert "收盘后或休市时禁止给出盘中实时操作建议" in build_prompt(BotRuntimeContext(service, claim))
        assert client.get(f"{route}/why?work={work}").json()["causal_chain"][-1]["state"] == "scheduled"
        service.maintain()
        assert service.claim("work") is None
        service = BotService(service.data_dir, service.memory_dir)
        # The first timer was due during a session, but release only happened after close.
        clock.at = due + (timedelta(hours=2) if hop == 2 else timedelta(seconds=10))
        service.maintain()
        service.maintain()
        replay = client.get(f"{route}/why?work={work}").json()["causal_chain"]
        previous, appointment = [event for event in replay if event["kind"] != "work_wakeup_released"][-2:]
        released = replay[-1]
        assert (appointment["hop_count"], appointment["parent_event_id"], appointment["root_event_id"]) == (hop, previous["id"], root["id"])
        assert appointment["scheduled_for"] == due.isoformat()
        assert released["parent_event_id"] == appointment["id"]
        assert (released["actual_wake_at"], released["market_phase"]) == (clock.at.isoformat(), "post_close")
        assert len([event for event in replay if event["kind"] == "work_wakeup_released"]) == hop - 1
        if hop == 3:
            service.finish(service.claim("work", work_id=work), Action(kind="ask_user", question="仍按原口径吗？"))
            question, = [card for card in service.snapshot(bot)["attentions"] if card["state"] == "open"]
            response = client.post(f"{route}/attentions/{question['id']}/resolve", json={
                "request_id": uuid4().hex, "expected_revision": question["revision"], "decision": "answer", "answer": "沿用原口径。",
            })
            assert response.status_code == 200
            service.finish(service.claim("coordinate"), Action(kind="revise_work", work_id=work, text="收到"))

    schedule(service, work, clock.at + timedelta(minutes=10))
    service = BotService(service.data_dir, service.memory_dir)
    view = client.get(route).json()
    paused, = view["work"]
    card, = [item for item in view["attentions"] if item["state"] == "open"]
    assert paused["state"] == "paused" and paused["cascade_stopped"]
    assert card["kind"] == "cascade_limit" and card["work_id"] == work
    assert len([m for m in view["messages"] if m.get("metadata", {}).get("attention_id") == card["id"]]) == 1
    assert not any("未经核实的提议正文" in m["content"] for m in view["messages"])
    why = client.get(f"{route}/why?work={work}").json()
    assert (why["hop_limit"], why["causal_chain"][-1]["kind"], why["causal_chain"][-1]["hop_count"]) == (6, "cascade_stopped", 7)
    assert why["causal_chain"][-1]["parent_event_id"] == appointment["id"]
    assert client.get(f"{route}/why").json()["records"] == []
    assert client.get(f"{route}/why?work={work}&before=1").status_code == 422
    monkeypatch.setattr(sys, "argv", ["trade-compass", "bot", "why", bot, "--work", work])
    cli.main()
    assert json.loads(capsys.readouterr().out) == why

    approval = {"request_id": uuid4().hex, "expected_revision": card["revision"], "decision": "approve"}
    resolve = f"{route}/attentions/{card['id']}/resolve"
    assert client.post(resolve, json={**approval, "decision": "answer", "answer": "请继续原工作"}).status_code == 422
    receipt = client.post(resolve, json=approval)
    assert receipt.status_code == 200 and receipt.json()["state"] == "recorded"
    assert client.post(resolve, json=approval).json() == receipt.json()
    for action in ("resume_work", "pause_all", "resume_all", "archive", "restore"):
        result = client.post(f"{route}/control", json={
            "request_id": uuid4().hex, "expected_revision": service.snapshot(bot)["bot"]["revision"],
            "action": action, **({"target_id": work} if action == "resume_work" else {}),
        })
        assert result.status_code == (409 if action == "resume_work" else 200)
    blocked = client.post(f"{route}/messages", json={"request_id": uuid4().hex, "content": "继续原工作",
                                                     "work_id": work, "expected_work_revision": paused["revision"]})
    assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "cascade_stopped"
    clock.at += timedelta(days=1)
    service.maintain()
    assert service.claim("work") is None and service.claim("coordinate") is None
    reopened = service.why(bot, work_id=work)
    assert reopened["causal_chain"] == why["causal_chain"]
    assert reopened["trace"]["attentions"][-1]["state"] == "resolved"
    independent = start(service, bot, "新委托")
    schedule(service, independent, clock.at + timedelta(minutes=15))
    assert service.why(bot, work_id=independent)["causal_chain"][-1]["hop_count"] == 2


def test_superseded_timer_and_independent_recurring_occurrences(scene):
    service, clock = scene
    bot = service.ensure_primary_bot()
    work = start(service, bot, "计划变更")
    due = clock.at + timedelta(minutes=5)
    schedule(service, work, due)
    service.send(bot, MessageInput(request_id=uuid4().hex, content="改用新口径", work_id=work, expected_work_revision=1))
    service.finish(service.claim("coordinate"), Action(kind="revise_work", work_id=work))
    service.finish(service.claim("work"), Action(kind="wait", text="等资料"))
    clock.at = due
    service.maintain()
    assert service.claim("work") is None
    last = service.why(bot, work_id=work)["causal_chain"][-1]
    assert (last["kind"], last["state"]) == ("work_wakeup", "withdrawn")

    service.send(bot, MessageInput(request_id=uuid4().hex, content="每天 15:00 核对"))
    service.finish(service.claim("coordinate"), Action(kind="create_responsibility", responsibility={
        "objective": "每天检查", "trigger": {"kind": "daily", "time": "15:00"},
    }))
    card, = service.snapshot(bot)["attentions"]
    service.resolve(bot, card["id"], ResolveAttentionInput(request_id=uuid4().hex, expected_revision=card["revision"], decision="approve"))
    roots = []
    for increment in (timedelta(hours=1), timedelta(days=1)):
        clock.at += increment
        service.maintain()
        occurrence = start(service, bot, "每日核对", responsibility=True)
        schedule(service, occurrence, clock.at + timedelta(minutes=5))
        appointment = service.why(bot, work_id=occurrence)["causal_chain"][-1]
        assert appointment["hop_count"] == 2
        roots.append(appointment["root_event_id"])
    assert roots[0] != roots[1]
    with pytest.raises(BotError) as error:
        service.why(service.create(CreateBot(request_id=uuid4().hex, name="另一个 Bot", instructions="记录工作"))["id"], work_id=work)
    assert error.value.status == 404


def test_old_timers_count_towards_limit_without_inventing_release_history(scene):
    service, clock = scene
    bot = service.ensure_primary_bot()
    work = start(service, bot, "继续旧工作")
    with service.connect(write=True) as db:
        db.execute("UPDATE bot_events SET payload=json_remove(payload,'$.hop_count','$.root_event_id','$.parent_event_id') WHERE kind='work_plan'")
        for _ in range(5):
            db.execute("INSERT INTO bot_triggers VALUES(?, ?, NULL, ?, '{}', NULL, 0, NULL, ?)",
                       (uuid4().hex, bot, work, clock.at.isoformat()))
    schedule(service, work, clock.at + timedelta(minutes=10))
    root, plan, stopped = service.why(bot, work_id=work)["causal_chain"]
    assert (stopped["kind"], stopped["hop_count"]) == ("cascade_stopped", 7)
    assert stopped["root_event_id"] == root["id"] and stopped["parent_event_id"] == plan["id"]


def test_wakeup_rejection_leaves_worker_available_for_correction(scene):
    service, clock = scene
    bot = service.ensure_primary_bot()
    work = start(service, bot, "复查原报告")
    claim = service.claim("work", work_id=work)
    context = BotRuntimeContext(service, claim)
    proposal = {"kind": "schedule_wakeup", "wake_at": clock.at.isoformat()}
    rejected = json.loads(context.execute("bot_decide", proposal, None))
    assert rejected["code"] == "invalid_wakeup" and rejected["execution"] == "not_applied"
    assert context.action is None
    proposal["wake_at"] = (clock.at + timedelta(minutes=20)).isoformat()
    assert json.loads(context.execute("bot_decide", proposal, None))["state"] == "proposed"
    service.finish(claim, context.action)
    persisted, = BotService(service.data_dir, service.memory_dir).snapshot(bot)["work"]
    assert persisted["state"] == "waiting_source"
