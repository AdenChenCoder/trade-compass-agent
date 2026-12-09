"""Read one task's current plan or exact recorded execution without replaying it."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from trade_compass_agent.ops.run_content import extract_analysis_from_workflow_output
from trade_compass_agent.ops.run_store import SqliteRunStore
from trade_compass_agent.runtime.workflows.engine import load_workflow_assets
from trade_compass_agent.runtime.workflows.inspection import (
    describe_workflow,
    receipt_path,
    STEP_NAMES,
)


class TaskWorkspaceError(ValueError):
    pass


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise TaskWorkspaceError("运行资料读取失败，请重试。") from exc


def _validate_definition(definition, depth=0):
    if (
        not isinstance(definition, dict)
        or not isinstance(definition.get("steps"), list)
        or depth > 3
    ):
        raise TaskWorkspaceError("保存的流程资料不完整，无法还原这次运行。")
    dependencies = {}
    for step in definition["steps"]:
        if (
            not isinstance(step, dict)
            or not isinstance(step.get("id"), str)
            or not isinstance(step.get("depends_on"), list)
            or not isinstance(step.get("participant"), dict)
            or step["id"] in dependencies
        ):
            raise TaskWorkspaceError("保存的步骤资料不完整，无法还原这次运行。")
        dependencies[step["id"]] = set(step["depends_on"])
        if step.get("workflow"):
            _validate_definition(step["workflow"], depth + 1)
    resolved = set()
    while dependencies:
        ready = {key for key, parents in dependencies.items() if parents <= resolved}
        if not ready:
            raise TaskWorkspaceError("保存的步骤依赖不完整，无法还原这次运行。")
        resolved.update(ready)
        for key in ready:
            del dependencies[key]


def _trace(path: Path) -> tuple[list[dict], bool]:
    if not path.is_file():
        return [], False
    rows = []
    incomplete = False
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TaskWorkspaceError("运行记录读取失败，请重试。") from exc
    lines = content.splitlines()
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("data", {}), dict):
                raise ValueError("invalid trace event")
            rows.append(row)
        except ValueError:
            incomplete = True
    return rows, incomplete


def _legacy_definition(workflow_id, events):
    steps = {}
    for event in events:
        data = event.get("data") or {}
        key = data.get("step_id")
        if event.get("event") == "builtin.step_started" and key:
            kind = data.get("type", "tool")
            steps[key] = {
                "id": key,
                "name": STEP_NAMES.get(key, key.replace("_", " ")),
                "type": kind,
                "uses": data.get("uses", ""),
                "depends_on": [],
                "input_steps": [],
                "participant": {
                    "kind": "agent"
                    if kind == "specialist"
                    else "workflow"
                    if kind == "workflow"
                    else "tool",
                    "name": STEP_NAMES.get(key, key),
                },
            }
    return {"workflow_id": workflow_id, "version": None, "steps": list(steps.values())}


def _output_text(output):
    if isinstance(output, str):
        try:
            decoded = json.loads(output)
        except ValueError:
            return output
        return _output_text(decoded)
    if not isinstance(output, dict):
        return ""
    data = output.get("data")
    verification = data.get("verification") if isinstance(data, dict) else None
    if isinstance(verification, dict) and verification.get("schema_version") == 1:
        if analysis := extract_analysis_from_workflow_output(output):
            return analysis
    for key in ("analysis", "summary", "message", "report", "report_markdown"):
        if isinstance(output.get(key), str) and output[key]:
            return output[key]
    return _output_text(output.get("data"))


def _execution(
    data_dir: Path, definition: dict, run_id: str, run_status: str
) -> tuple[list[dict], list[dict], bool]:
    directory = data_dir / "workflow_runs" / run_id
    if not directory.resolve().is_relative_to((data_dir / "workflow_runs").resolve()):
        raise TaskWorkspaceError("运行资料路径无效。")
    events, incomplete = _trace(directory / "trace.jsonl")
    nodes = {
        step["id"]: {
            **step,
            "status": "not_started",
            "started_at": None,
            "finished_at": None,
            "error": None,
            "result": None,
            "summary": "",
        }
        for step in definition["steps"]
    }
    timeline = []
    for event in events:
        data = event.get("data") or {}
        key = data.get("step_id")
        if key not in nodes or event.get("event") not in {
            "builtin.step_started",
            "builtin.step_finished",
        }:
            continue
        node = nodes[key]
        stamp = event.get("recorded_at")
        started = event["event"] == "builtin.step_started"
        if started:
            node.update(
                status="running",
                started_at=stamp,
                finished_at=None,
                error=None,
                attempt_id=data.get("attempt_id"),
            )
        else:
            node.update(
                status=data.get("status", "unknown"), finished_at=stamp, error=data.get("error")
            )
        timeline.append(
            {
                "id": event.get("id"),
                "step_id": key,
                "at": stamp,
                "kind": "started" if started else "finished",
                "status": node["status"],
                "input_steps": data.get("input_steps", []) if started else [],
            }
        )
    for key, node in nodes.items():
        path = receipt_path(directory, key, node.get("attempt_id"))
        if path.is_file():
            receipt = _read_json(path)
            if (
                not isinstance(receipt, dict)
                or receipt.get("step_id") != key
                or "output" not in receipt
            ):
                raise TaskWorkspaceError("步骤结果与运行记录不一致。")
            node["result"] = receipt["output"]
            node["summary"] = _output_text(receipt["output"])
            raw = receipt["output"]
            if isinstance(raw, dict) and raw.get("skipped"):
                node["status"] = "skipped"
        if node["status"] == "running" and run_status not in {"running", "queued"}:
            node["status"] = "interrupted"
        elif node["status"] == "not_started":
            node["status"] = "waiting" if run_status in {"running", "queued"} else "not_started"
        if node.get("workflow"):
            child_id = f"{run_id}-{key}"
            children, child_events, child_incomplete = _execution(
                data_dir, node["workflow"], child_id, node["status"]
            )
            node["children"] = children
            node["child_events"] = child_events
            incomplete |= child_incomplete
    return list(nodes.values()), timeline, incomplete


def _planned_nodes(definition):
    nodes = []
    for step in definition["steps"]:
        node = {
            **step,
            "status": "not_started",
            "result": None,
            "summary": "",
            "error": None,
            "started_at": None,
            "finished_at": None,
        }
        if step.get("workflow"):
            node["children"] = _planned_nodes(step["workflow"])
        nodes.append(node)
    return nodes


def task_workspace(config, job, run_id: str | None = None):
    from trade_compass_agent.bots.workflow import assignment_revisions, bindings_for_job

    store = SqliteRunStore(config.data_dir / "scheduler.db")
    bindings = bindings_for_job(config.data_dir, job.id)
    if run_id is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", run_id):
        raise TaskWorkspaceError("运行编号无效。")
    if run_id is None:
        recent = store.recent_runs(1, job_id=job.id)
        run = recent[0] if recent else None
    else:
        run = store.get_run(run_id)
        if run is None or run.job_id != job.id:
            raise TaskWorkspaceError("找不到这次任务运行。")
    source = "current"
    if run and not (run.status == "skipped" and run.started_at is None):
        directory = config.data_dir / "workflow_runs" / run.id
        if (directory / "definition.json").is_file():
            definition = _read_json(directory / "definition.json")
            _validate_definition(definition)
            source = "snapshot"
        else:
            events, _ = _trace(directory / "trace.jsonl")
            definition = _legacy_definition(job.workflow_id, events)
            source = "trace"
        nodes, timeline, incomplete = _execution(config.data_dir, definition, run.id, run.status)
    else:
        manifest = load_workflow_assets().get(job.workflow_id)
        if manifest is None:
            raise TaskWorkspaceError("这项任务没有可用的工作流程。")
        definition = describe_workflow(manifest, assignments=bindings)
        nodes = _planned_nodes(definition)
        timeline, incomplete = [], False
    if run:
        with sqlite3.connect(store.db_path) as db:
            db.row_factory = sqlite3.Row
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='bot_workflow_links'").fetchone():
                for link in db.execute(
                    "SELECT * FROM bot_workflow_links WHERE parent_run_id=?", (run.id,)
                ):
                    node = next(
                        (item for item in nodes if item["id"] == link["root_step_id"]), None
                    )
                    if node and node["participant"].get("bot_id") == link["bot_id"]:
                        node["participant"]["work_id"] = link["work_id"]
    revisions = assignment_revisions(config.data_dir, job.id)
    return {
        "job_id": job.id,
        "enabled": job.enabled,
        "name": job.name,
        "workflow_id": definition["workflow_id"],
        "workflow_version": definition["version"],
        "definition_source": source,
        "record_incomplete": incomplete,
        "run": {
            "id": run.id,
            "status": run.status,
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            "message": run.message,
            "error": run.error,
        }
        if run
        else None,
        "nodes": nodes,
        "events": timeline,
        "assignments": {
            key: {"bot_id": value.get("bot_id"), "revision": revisions.get(key, 0)}
            for key, value in bindings.items()
        },
        "assignment_revisions": revisions,
    }
