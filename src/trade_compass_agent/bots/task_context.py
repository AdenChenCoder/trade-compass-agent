"""Explicit sharing of one recorded task stage into one Bot conversation."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from types import SimpleNamespace

from trade_compass_agent.ops.run_store import SqliteRunStore
from trade_compass_agent.ops.task_workspace import TaskWorkspaceError, task_workspace


def task_source(data_dir, reference):
    store = SqliteRunStore(data_dir / "scheduler.db")
    run = store.get_run(reference.run_id)
    if run is None or run.job_id != reference.job_id or run.job_id.startswith("bot:"):
        raise TaskWorkspaceError("找不到关联的日常任务运行。")
    from trade_compass_agent.ops.job_definition import JobRegistry
    from trade_compass_agent.config import AppConfig

    registry = JobRegistry()
    # Definitions are read-only package configuration. Runtime roots remain the
    # service's roots, including in installed-package and isolated tests.
    config = AppConfig(data_dir=data_dir, memory_dir=data_dir / "unused-memory")
    registry.from_config(config)
    job = registry.get(reference.job_id)
    if job is None:
        raise TaskWorkspaceError("找不到这项日常任务。")
    view = task_workspace(SimpleNamespace(data_dir=data_dir), job, reference.run_id)
    node = next((item for item in view["nodes"] if item["id"] == reference.step_id), None)
    if node is None:
        raise TaskWorkspaceError("找不到本次运行中的这个环节。")
    content = {
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "task": {"name": job.name, **reference.model_dump()},
        "run": view["run"],
        "stage": {
            key: node.get(key)
            for key in (
                "id",
                "name",
                "status",
                "started_at",
                "finished_at",
                "summary",
                "result",
                "error",
            )
        },
        "upstream": [
            {key: item.get(key) for key in ("id", "name", "status", "summary", "result", "error")}
            for item in view["nodes"]
            if item["id"] in node["input_steps"]
        ],
    }
    serialized = json.dumps(content, ensure_ascii=False, default=str)
    if len(serialized) > 200_000:
        raise TaskWorkspaceError("这个环节的资料超过单次可分享范围，请选择更具体的环节。")
    return {
        "name": f"{job.name} · {node['name']}",
        "content": serialized,
        "collection": "task_context",
        "logical_id": f"{reference.run_id}:{reference.step_id}",
    }
