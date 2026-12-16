from dataclasses import replace
from datetime import datetime, timezone
import json
import time
import asyncio
from uuid import uuid4

import pytest

from trade_compass_agent.bots.models import (
    Action,
    CreateBot,
    MessageInput,
    TaskContext,
    WorkflowAssignment,
)
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.bots.workflow import bindings_for_job, execute_bot_stage, save_assignment
from trade_compass_agent.config import AppConfig
from trade_compass_agent.llm.providers import llm_request_deadline
from trade_compass_agent.ops.job_definition import JobRegistry
from trade_compass_agent.ops.run_store import SqliteRunStore
from trade_compass_agent.ops.job_executor import JobExecutor
from trade_compass_agent.ops.task_workspace import task_workspace
from trade_compass_agent.runtime.specialists.assets import load_specialist_profiles
from trade_compass_agent.runtime.workflows.engine import run_workflow_asset_by_id


@pytest.fixture
def setup(tmp_path):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    service = BotService(config.data_dir, config.memory_dir)
    bot = service.create(
        CreateBot(
            name="风险研究员", instructions="关注组合集中度与证据缺口。", request_id=uuid4().hex
        )
    )
    registry = JobRegistry()
    registry.from_config(config)
    job = registry.get("morning_plan")
    return config, service, bot, job


def assignment(setup):
    config, _, bot, job = setup
    request = WorkflowAssignment(request_id=uuid4().hex, expected_revision=0, bot_id=bot["id"])
    return request, save_assignment(config, job, "risk_review", request)


def test_assignment_is_explicit_versioned_idempotent_and_scope_checked(setup):
    config, service, bot, job = setup
    assert not bindings_for_job(config.data_dir, job.id)
    request, receipt = assignment(setup)
    assert save_assignment(config, job, "risk_review", request) == receipt
    assert bindings_for_job(config.data_dir, job.id)["risk_review"]["bot_id"] == bot["id"]
    with pytest.raises(BotError, match="不支持"):
        save_assignment(
            config, job, "portfolio_check", request.model_copy(update={"request_id": uuid4().hex})
        )
    with pytest.raises(BotError, match="其他地方"):
        save_assignment(
            config,
            job,
            "risk_review",
            request.model_copy(update={"request_id": uuid4().hex, "bot_id": None}),
        )
    view = task_workspace(config, job)
    risk = next(node for node in view["nodes"] if node["id"] == "risk_review")
    assert risk["participant"]["kind"] == "bot"
    assert risk["participant"]["name"] == bot["spec"]["name"]


@pytest.mark.parametrize("seconds", [10, None])
def test_real_workflow_boundary_uses_bot_claims_and_preserves_history(setup, monkeypatch, seconds):
    config, service, bot, job = setup
    assignment(setup)
    store = SqliteRunStore(config.data_dir / "scheduler.db")
    parent = store.create_run(job.id)
    store.start_run(parent)
    binding = {
        **bindings_for_job(config.data_dir, job.id)["risk_review"],
        "parent_run_id": parent.id,
    }
    calls = []

    def simulated_execute(executor, claim, stopped):
        calls.append(claim)
        assert claim["bot"]["id"] == bot["id"]
        assert service.claim("work") is None  # Supervisor cannot steal the stage.
        assert service.work_input(bot["id"], claim["work"]["id"])["instructions"]
        if seconds is None:
            assert claim["deadline"] is None
        else:
            remaining = datetime.fromisoformat(claim["deadline"]) - datetime.now(timezone.utc)
            assert 0 < remaining.total_seconds() <= seconds
        executor.service.finish(
            claim,
            Action(
                kind="finish_work",
                text="## exposure\n集中度需关注。\n## constraints\n资料不完整。\n## vetoes\n保留待核实事项。\n## risk_actions\n继续观察。",
            ),
        )

    monkeypatch.setattr("trade_compass_agent.bots.runtime.BotExecutor.execute", simulated_execute)
    monkeypatch.setattr(
        "trade_compass_agent.runtime.workflows.engine.run_specialist",
        lambda *a, **k: pytest.fail("assigned role called builtin specialist"),
    )
    with llm_request_deadline(time.monotonic() + seconds if seconds else None):
        result = run_workflow_asset_by_id(
            "risk_advisor",
            {"as_of": "2026-11-13", "task": "基于候选研究复核风险，当前持仓资料缺失。"},
            config=config,
            run_id=f"{parent.id}-risk_review",
            _bot_assignments={"risk": binding},
        )
    assert not result.get("degraded")
    assert len(calls) == 1
    assert "集中度需关注" in result["report_markdown"]
    view = BotService(config.data_dir, config.memory_dir).snapshot(bot["id"])
    assert view["work"][0]["state"] == "completed"
    assert "finish_work" not in view["work"][0]["objective"]
    assert view["work"][0]["task_context"]["run_id"] == parent.id
    assert view["runs"][0]["status"] == "completed"
    assert view["messages"]
    input_ids = service.work_input(bot["id"], view["work"][0]["id"])["source_ids"]
    original_task = service.read_source(bot["id"], input_ids[0])["content"]
    with llm_request_deadline(time.monotonic() + 10):
        text = execute_bot_stage(
            config,
            binding,
            workflow_run_id=f"{parent.id}-risk_review",
            step_id="risk",
            task=original_task,
            profile=load_specialist_profiles()["risk_advisor"],
            cancelled=lambda: False,
        )
    assert "集中度需关注" in text.text
    assert len(calls) == 1  # Same parent/role never bills a second execution.
    with (
        llm_request_deadline(time.monotonic() + 10),
        pytest.raises(BotError, match="上游资料已改变"),
    ):
        execute_bot_stage(
            config,
            binding,
            workflow_run_id=parent.id + "-risk_review",
            step_id="risk",
            task="已改变的输入",
            profile=load_specialist_profiles()["risk_advisor"],
            cancelled=lambda: False,
        )
    assert len(calls) == 1


def test_partial_report_retains_verified_content_and_artifact(setup, monkeypatch):
    config, service, bot, job = setup
    assignment(setup)
    store = SqliteRunStore(config.data_dir / "scheduler.db")
    parent = store.create_run(job.id)
    store.start_run(parent)
    binding = {
        **bindings_for_job(config.data_dir, job.id)["risk_review"],
        "parent_run_id": parent.id,
    }
    from trade_compass_agent.runtime.bot_report_contract import Finding, verification_result

    verification = verification_result(
        [Finding("data", "source_missing", "账户额度尚未提供")],
        execution="completed",
        report="partial",
        data="insufficient",
    )

    def partial(executor, claim, stopped):
        executor.service.finish(
            claim,
            Action(kind="finish_work", text="持仓记录已核对，账户额度缺失，集中度仍待确认。"),
            degraded=True,
            verification=verification,
        )

    monkeypatch.setattr("trade_compass_agent.bots.runtime.BotExecutor.execute", partial)
    with llm_request_deadline(time.monotonic() + 10):
        result = run_workflow_asset_by_id(
            "risk_advisor",
            {"as_of": "2026-11-13", "task": "复核组合风险"},
            config=config,
            run_id=parent.id + "-risk_review",
            _bot_assignments={"risk": binding},
        )
    assert result["degraded"]
    assert result["verification"]["status"] == "incomplete"
    assert "持仓记录已核对" in result["report_markdown"]
    view = service.snapshot(bot["id"])
    artifact = view["artifacts"][0]
    assert view["work"][0]["state"] == "completed"
    assert artifact["evidence_state"] == "partial"
    assert "持仓记录已核对" in service.read_artifact(bot["id"], artifact["id"])["content"]


@pytest.mark.parametrize("cancel_by_record", [True, False])
def test_parent_cancelled_during_work_fences_publication(setup, monkeypatch, cancel_by_record):
    config, service, bot, job = setup
    assignment(setup)
    store = SqliteRunStore(config.data_dir / "scheduler.db")
    parent = store.create_run(job.id)
    store.start_run(parent)
    binding = {
        **bindings_for_job(config.data_dir, job.id)["risk_review"],
        "parent_run_id": parent.id,
    }
    cancelled = []

    def interrupted(executor, claim, stopped):
        if cancel_by_record:
            store.fail_run(parent, error="用户取消")
        else:
            cancelled.append(True)
        assert not executor.service.valid(claim)
        with pytest.raises(BotError):
            executor.service.finish(claim, Action(kind="finish_work", text="不应发布"))

    monkeypatch.setattr("trade_compass_agent.bots.runtime.BotExecutor.execute", interrupted)
    with llm_request_deadline(time.monotonic() + 10), pytest.raises(BotError, match="停止"):
        execute_bot_stage(
            config,
            binding,
            workflow_run_id=parent.id + "-risk_review",
            step_id="risk",
            task="复核",
            profile=load_specialist_profiles()["risk_advisor"],
            cancelled=lambda: bool(cancelled),
        )
    service.maintain(automatic=False)
    snapshot = service.snapshot(bot["id"])
    assert all(run["status"] != "running" for run in snapshot["runs"])
    assert not any("不应发布" in item["content"] for item in snapshot["messages"])
    assert snapshot["work"][0]["state"] == "paused"


def test_context_message_reads_server_record_once_and_preserves_old_commands(setup, monkeypatch):
    config, service, bot, job = setup
    store = SqliteRunStore(config.data_dir / "scheduler.db")
    parent = store.create_run(job.id)
    store.start_run(parent)
    from trade_compass_agent.runtime.workflows import engine

    original = engine.load_workflow_assets()["morning_plan"]
    manifest = replace(
        original, steps=(engine.WorkflowStep("screening", "compose", "compose:result"),)
    )
    engine.run_workflow_asset(manifest, {"as_of": "2026-11-13"}, config=config, run_id=parent.id)
    store.complete_run(parent)
    reference = TaskContext(job_id=job.id, run_id=parent.id, step_id="screening")
    request = MessageInput(
        request_id=uuid4().hex, content="这个环节完成了吗？", task_context=reference
    )
    result = service.send(bot["id"], request)
    assert service.send(bot["id"], request) == result
    snapshot = service.snapshot(bot["id"])
    sources = [
        service.read_source(bot["id"], source["id"])
        for source in snapshot["sources"]
        if source["collection"] == "task_context"
    ]
    assert len(sources) == 1
    assert json.loads(sources[0]["content"])["stage"]["status"] == "completed"
    assert snapshot["messages"][0]["metadata"]["task_context"] == reference.model_dump()
    service.finish(
        service.claim("coordinate"),
        Action(kind="start_work", title="继续风险研究", objective="研究这个环节", text="收到"),
    )
    independent = service.claim("work")
    assert independent["research_kind"] == "task"
    assert not independent.get("workflow_link")
    assert service.valid(independent)  # Follow-up is independent of the finished parent.
    service.checkpoint(
        independent,
        [("bot_read_source", json.dumps(sources[0]))],
        Action(kind="finish_work", text="已保存、尚待核验的研究正文"),
    )
    reopened = BotService(config.data_dir, config.memory_dir)
    continued = reopened.claim("work")
    checkpoint = reopened.execution_checkpoint(continued)
    assert checkpoint["stage"] == "review"
    assert checkpoint["action"]["text"] == "已保存、尚待核验的研究正文"
    assert not reopened.execution_checkpoint({**continued, "research_kind": "notes"})
    second = service.create(
        CreateBot(name="另一位", instructions="独立研究", request_id=uuid4().hex)
    )
    with pytest.raises(BotError):
        service.read_source(second["id"], sources[0]["id"])
    invalid = request.model_copy(
        update={
            "request_id": uuid4().hex,
            "task_context": reference.model_copy(update={"job_id": "eod_review"}),
        }
    )
    with pytest.raises(BotError, match="找不到"):
        service.send(bot["id"], invalid)


def test_assigned_bot_continues_saved_review_without_restarting_research(setup, monkeypatch):
    config, service, bot, job = setup
    assignment(setup)
    store = SqliteRunStore(config.data_dir / "scheduler.db")
    parent = store.create_run(job.id)
    store.start_run(parent)
    binding = {
        **bindings_for_job(config.data_dir, job.id)["risk_review"],
        "parent_run_id": parent.id,
    }
    stages = []

    def simulated(executor, claim, stopped):
        checkpoint = executor.service.execution_checkpoint(claim)
        stages.append(checkpoint.get("stage", "research"))
        if not checkpoint:
            executor.service.checkpoint(
                claim, [], Action(kind="finish_work", text="组合风险需结合当前证据核实。")
            )
        else:
            executor.service.finish(claim, Action.model_validate(checkpoint["action"]))

    monkeypatch.setattr("trade_compass_agent.bots.runtime.BotExecutor.execute", simulated)
    with llm_request_deadline(time.monotonic() + 10):
        result = execute_bot_stage(
            config,
            binding,
            workflow_run_id=parent.id + "-risk_review",
            step_id="risk",
            task="复核",
            profile=load_specialist_profiles()["risk_advisor"],
            cancelled=lambda: False,
        )
    assert stages == ["research", "review"]
    assert result.text == "组合风险需结合当前证据核实。"
    assert len(service.snapshot(bot["id"])["artifacts"]) == 1


@pytest.mark.parametrize("change_during_run", [False, True])
def test_scheduled_entry_passes_current_assignment_and_real_upstream(
    setup, monkeypatch, change_during_run
):
    config, service, bot, job = setup
    assignment(setup)
    from trade_compass_agent.runtime.workflows import engine

    original = engine._run_step
    received = []
    reviewed_rules = []
    next_bot = (
        service.create(
            CreateBot(name="后续风险研究员", instructions="关注证据缺口。", request_id=uuid4().hex)
        )
        if change_during_run
        else None
    )
    changed = False

    def controlled_step(step, inputs, outputs, *args, **kwargs):
        nonlocal changed
        if next_bot and not changed:
            save_assignment(
                config,
                job,
                "risk_review",
                WorkflowAssignment(
                    request_id=uuid4().hex, expected_revision=1, bot_id=next_bot["id"]
                ),
            )
            changed = True
        if step.type != "tool":
            return original(step, inputs, outputs, *args, **kwargs)
        if step.id == "ideas":
            output = {"ideas": [], "warnings": [], "source_refs": [], "mode": "morning"}
        elif step.id == "agent_plan":
            output = {"data": {"analysis": outputs["risk_review"].output["report_markdown"]}}
        else:
            output = {"data": {"total_assets": 100000, "positions": [{"market_value": 40000}]}}
        return engine.WorkflowStepResult(step.id, step.type, step.uses, output)

    def simulated_execute(executor, claim, stopped):
        from trade_compass_agent.bots.context import BotRuntimeContext

        context = BotRuntimeContext(executor.service, claim)
        decision = next(
            item["function"] for item in context.schemas if item["function"]["name"] == "bot_decide"
        )
        assert "study" not in decision["parameters"]["properties"]
        from trade_compass_agent.bots.models import WorkflowResearchAction
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            WorkflowResearchAction.model_validate(
                {"kind": "finish_work", "text": "报告", "study": {}}
            )
        assert WorkflowResearchAction(kind="finish_work", text="报告").kind == "finish_work"
        from trade_compass_agent.bots.workflow import workflow_evidence
        from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog

        catalog = EvidenceCatalog.build(
            workflow_evidence(config.data_dir, claim), run_scope=claim["session_id"]
        )
        assert any(str(fact.value) == "40000" for fact in catalog.facts.values())
        assert not any(fact.metric == "total_assets" for fact in catalog.facts.values())
        assert any(
            fact.metric == "candidate_count" and fact.value == "0"
            for fact in catalog.facts.values()
        )
        assert any(
            fact.metric == "execution_status" and fact.value == "已完成"
            for fact in catalog.facts.values()
        )
        with pytest.raises(BotError, match="未获授权"):
            context.guard("place_paper_trade", {})
        requirements = service.work_input(claim["bot"]["id"], claim["work"]["id"])
        source = service.read_source(claim["bot"]["id"], requirements["source_ids"][0])
        payload = json.loads(source["content"])
        assert "artifact_id" not in payload["task"]
        assert "evaluation_status" not in payload["task"]
        assert "as_of" in payload["task"]
        assert "no_trade_disclaimer" in payload["upstream"]["idea_generation"]
        received.append(payload)
        reviewed_rules.append(claim["bot"]["spec"]["instructions"])
        executor._review(
            config,
            context,
            {
                "action": Action(kind="finish_work", text="待核验正文").model_dump(),
                "evidence": [("bot_read_source", json.dumps(source))],
            },
            lambda: False,
        )

    def simulated_publication(**kwargs):
        from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog
        from trade_compass_agent.runtime.bot_report_publication import Publication

        catalog = EvidenceCatalog.build(kwargs["tool_results"], run_scope="review-regression")
        assert any(str(fact.value) == "40000" for fact in catalog.facts.values())
        assert not any('"task"' in str(fact.value) for fact in catalog.facts.values())
        assert any(
            fact.value == reviewed_rules[-1] and fact.kind == "quotation"
            for fact in catalog.facts.values()
        )
        assert any(
            fact.metric == "candidate_count" and fact.value == "0"
            for fact in catalog.facts.values()
        )
        return Publication("组合风险复核已完成，保留资料缺口。", {}, {})

    monkeypatch.setattr(
        "trade_compass_agent.runtime.bot_report_publication.publish_report", simulated_publication
    )
    monkeypatch.setattr(
        "trade_compass_agent.runtime.bot_report_publication.persist_publication", lambda *a, **k: None
    )
    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client", lambda _: object())
    monkeypatch.setattr(engine, "_run_step", controlled_step)
    monkeypatch.setattr("trade_compass_agent.bots.runtime.BotExecutor.execute", simulated_execute)
    run = asyncio.run(
        JobExecutor(config, SqliteRunStore(config.data_dir / "scheduler.db")).execute(
            replace(job, agent_session=None), trigger="api"
        )
    )
    assert run.status == "completed", run.error
    assert received[0]["upstream"]["portfolio_check"]["data"]["total_assets"] == 100000
    view = task_workspace(config, job, run.id)
    risk = next(node for node in view["nodes"] if node["id"] == "risk_review")
    assert risk["participant"]["bot_id"] == bot["id"]
    assert risk["participant"]["work_id"]
    assert "组合风险复核已完成" in view["run"]["message"]
    original_ideas = next(node for node in view["nodes"] if node["id"] == "idea_generation")
    assert original_ideas["result"]["artifact_id"]
    if next_bot:
        assert view["assignments"]["risk_review"]["bot_id"] == next_bot["id"]
        assert service.snapshot(next_bot["id"])["work"] == []
        next_run = asyncio.run(
            JobExecutor(config, SqliteRunStore(config.data_dir / "scheduler.db")).execute(
                replace(job, agent_session=None), trigger="api"
            )
        )
        assert next_run.status == "completed"
        next_view = task_workspace(config, job, next_run.id)
        assert (
            next(node for node in next_view["nodes"] if node["id"] == "risk_review")["participant"][
                "bot_id"
            ]
            == next_bot["id"]
        )
        historical = task_workspace(config, job, run.id)
        assert (
            next(node for node in historical["nodes"] if node["id"] == "risk_review")[
                "participant"
            ]["bot_id"]
            == bot["id"]
        )
