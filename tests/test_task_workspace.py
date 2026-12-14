from dataclasses import replace
import json

import pytest

from trade_compass_agent.config import load_app_config
from trade_compass_agent.ops.job_definition import JobDefinition
from trade_compass_agent.ops.run_store import SqliteRunStore
from trade_compass_agent.ops.task_workspace import TaskWorkspaceError, task_workspace
from trade_compass_agent.runtime.types import TurnEvent
from trade_compass_agent.runtime.run_trace import TurnTraceWriter
from trade_compass_agent.runtime.workflows import engine
from trade_compass_agent.runtime.workflows.inspection import receipt_path


@pytest.fixture
def scene(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADE_COMPASS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TRADE_COMPASS_MEMORY_DIR", str(tmp_path / "memory"))
    config = load_app_config()
    store = SqliteRunStore(config.data_dir / "scheduler.db")
    job = JobDefinition(
        id="morning_plan",
        name="晨间计划",
        description="晨间研究与风险复核",
        schedule="trading_day 09:15",
        workflow_id="morning_plan",
    )
    return config, store, job


def execute_scene(scene, monkeypatch, *, failure=False, report=None):
    config, store, job = scene
    run = store.create_run(job.id)
    store.start_run(run)
    original = engine.load_workflow_assets()["morning_plan"]
    steps = (
        engine.WorkflowStep("screening", "tool", "tool:read_news"),
        engine.WorkflowStep(
            "agent_plan",
            "tool",
            "tool:read_news",
            depends_on=("screening",),
            with_inputs={"upstream": "{steps.screening.output}"},
            primary_output=True,
        ),
    )
    manifest = replace(original, steps=steps)

    def fake_step(step, *args, **kwargs):
        if failure and step.id == "agent_plan":
            raise RuntimeError("测试资料不可用")
        output = report if report and step.id == "agent_plan" else {"summary": f"{step.id} 的真实回执", "candidates": []}
        return engine.WorkflowStepResult(step.id, step.type, step.uses, output)

    monkeypatch.setattr(engine, "_run_step", fake_step)
    result = engine.run_workflow_asset(
        manifest, {"as_of": "2026-11-13"}, config=config, run_id=run.id
    )
    if result.get("degraded"):
        store.degrade_run(run, error=result["error"])
    else:
        store.complete_run(run, message="任务已结束")
    return run, manifest


def test_first_use_is_plan_not_success_and_preserves_nested_roles(scene):
    view = task_workspace(scene[0], scene[2])
    assert view["run"] is None
    assert view["definition_source"] == "current"
    assert len(view["nodes"]) == 7
    assert {node["status"] for node in view["nodes"]} == {"not_started"}
    assert view["events"] == []


def test_exact_execution_receipts_handoffs_and_restart_through_http(scene, monkeypatch, client):
    run, _ = execute_scene(scene, monkeypatch)
    view = task_workspace(scene[0], scene[2], run.id)
    assert view["definition_source"] == "snapshot"
    assert [node["id"] for node in view["nodes"]] == ["screening", "agent_plan"]
    assert view["nodes"][1]["summary"] == "agent_plan 的真实回执"
    assert view["events"][2]["input_steps"] == ["screening"]
    # The HTTP consumer uses a newly loaded service and persisted records.
    monkeypatch.setattr("trade_compass_agent.web.api.load_app_config", lambda: scene[0])
    response = client.get(f"/api/jobs/morning_plan/workspace?run_id={run.id}")
    assert response.status_code == 200
    assert response.json()["nodes"] == view["nodes"]
    again, _ = execute_scene(scene, monkeypatch)
    assert task_workspace(scene[0], scene[2])["run"]["id"] == again.id
    assert task_workspace(scene[0], scene[2], run.id)["nodes"] == view["nodes"]


def test_historical_snapshot_does_not_inherit_new_manifest(scene, monkeypatch):
    run, manifest = execute_scene(scene, monkeypatch)
    monkeypatch.setattr(
        "trade_compass_agent.ops.task_workspace.load_workflow_assets",
        lambda: {"morning_plan": replace(manifest, steps=(), version=99)},
    )
    result = task_workspace(scene[0], scene[2], run.id)
    assert result["workflow_version"] == 2
    assert len(result["nodes"]) == 2


def test_failure_and_legacy_interruption_never_become_success(scene, monkeypatch):
    run, _ = execute_scene(scene, monkeypatch, failure=True)
    result = task_workspace(scene[0], scene[2], run.id)
    assert result["run"]["status"] == "degraded"
    assert result["nodes"][0]["status"] == "completed"
    assert result["nodes"][1]["status"] == "failed"
    legacy = scene[1].create_run("morning_plan")
    writer = TurnTraceWriter(scene[0].data_dir / "workflow_runs" / legacy.id)
    writer.record(
        TurnEvent(
            event="builtin.step_started",
            data={"step_id": "old_stage", "type": "tool", "uses": "tool:old_tool"},
        )
    )
    scene[1].fail_run(legacy, error="服务重启，任务中断")
    view = task_workspace(scene[0], scene[2], legacy.id)
    assert view["definition_source"] == "trace"
    assert [node["id"] for node in view["nodes"]] == ["old_stage"]
    assert view["nodes"][0]["status"] == "interrupted"
    assert view["nodes"][0]["result"] is None


def test_corrupt_records_are_reported_and_paths_and_identity_are_checked(scene, monkeypatch):
    run, _ = execute_scene(scene, monkeypatch)
    directory = scene[0].data_dir / "workflow_runs" / run.id
    with (directory / "trace.jsonl").open("a") as handle:
        handle.write("invalid-json\n")
    assert task_workspace(scene[0], scene[2], run.id)["record_incomplete"]
    for run_id in ("../outside", "unknown"):
        with pytest.raises(TaskWorkspaceError):
            task_workspace(scene[0], scene[2], run_id)
    wrong_job = replace(scene[2], id="eod_review")
    with pytest.raises(TaskWorkspaceError):
        task_workspace(scene[0], wrong_job, run.id)
    latest = json.loads(receipt_path(directory, "agent_plan").read_text())
    receipt_path(directory, "agent_plan", latest["attempt_id"]).write_text(
        json.dumps({"step_id": "wrong", "output": {}})
    )
    with pytest.raises(TaskWorkspaceError, match="不一致"):
        task_workspace(scene[0], scene[2], run.id)


def test_retry_does_not_present_previous_attempt_as_current_and_keeps_definition(
    scene, monkeypatch
):
    from uuid import uuid4
    from trade_compass_agent.runtime.workflows.inspection import save_definition, save_receipt

    run, manifest = execute_scene(scene, monkeypatch)
    directory = scene[0].data_dir / "workflow_runs" / run.id
    prior = json.loads(receipt_path(directory, "agent_plan").read_text())
    with pytest.raises(ValueError, match="另一份流程"):
        save_definition(directory, replace(manifest, version=99))
    assert json.loads((directory / "definition.json").read_text())["version"] == 2
    scene[1].start_run(run)
    attempt = uuid4().hex
    writer = TurnTraceWriter(directory)
    writer.record(
        TurnEvent(
            event="builtin.step_started", data={"step_id": "agent_plan", "attempt_id": attempt}
        )
    )
    view = task_workspace(scene[0], scene[2], run.id)
    node = next(node for node in view["nodes"] if node["id"] == "agent_plan")
    assert node["status"] == "running" and node["result"] is None
    save_receipt(directory, "agent_plan", {"summary": "本轮结果"}, attempt)
    writer.record(
        TurnEvent(
            event="builtin.step_finished", data={"step_id": "agent_plan", "status": "completed"}
        )
    )
    view = task_workspace(scene[0], scene[2], run.id)
    assert (
        next(node for node in view["nodes"] if node["id"] == "agent_plan")["summary"] == "本轮结果"
    )
    assert (
        json.loads(receipt_path(directory, "agent_plan", prior["attempt_id"]).read_text())[
            "output"
        ]["summary"]
        == "agent_plan 的真实回执"
    )


@pytest.mark.parametrize("complete", [True, False])
def test_workspace_displays_saved_report_and_preserves_status(scene, monkeypatch, client, complete):
    analysis = "## 核对结果\n\n本期实有成交。以下策略指标以保存的回执为准。"
    if not complete:
        analysis += "\n\n实际行业分类待核实。"
    report = json.dumps({"message": "Agent 分析完成" if complete else "部分分析待核实",
        "data": {"analysis": analysis, "verification": {"schema_version": 1,
        "status": "complete" if complete else "incomplete", "execution": "completed"}}},
        ensure_ascii=False)
    run, _ = execute_scene(scene, monkeypatch, report=report)
    monkeypatch.setattr("trade_compass_agent.web.api.load_app_config", lambda: scene[0])
    response = client.get(f"/api/jobs/morning_plan/workspace?run_id={run.id}")
    assert response.status_code == 200
    node = next(node for node in response.json()["nodes"] if node["id"] == "agent_plan")
    assert node["summary"] == analysis
    assert node["status"] == ("completed" if complete else "degraded")
