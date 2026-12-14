"""Durable, execution-owned workflow descriptions and step receipts."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING

from trade_compass_agent.concurrency import atomic_write, file_transaction

if TYPE_CHECKING:
    from trade_compass_agent.runtime.workflows.engine import WorkflowManifest, WorkflowStep


STEP_NAMES = {
    "screening": "市场筛选",
    "screener_ai": "候选分析",
    "portfolio_check": "持仓检查",
    "sector_flow": "板块资金",
    "idea_generation": "机会研究",
    "risk_review": "风险复核",
    "agent_plan": "计划汇总",
    "portfolio_scan": "持仓出场检查",
    "portfolio_reconcile": "持仓记录核对",
    "overnight_news": "隔夜新闻",
    "catalyst_calendar": "催化日历",
    "global_market": "全球市场",
    "agent_briefing": "盘前分析",
    "mark_to_market": "持仓估值",
    "exit_check": "出场信号",
    "agent_close_analysis": "收盘分析",
    "pnl_review": "盈亏复盘",
    "signal_tracking": "信号追踪",
    "instrument_pages": "标的资料更新",
    "research_artifacts": "研究资料整理",
    "decision_reflection": "决策复盘",
    "stock_profiles": "标的档案",
    "agent_reflection": "复盘汇总",
    "audit_summary": "审计摘要",
    "memory_compact": "记忆整理",
    "reflection": "反思核对",
    "knowledge_curator": "知识整理",
    "agent_daily_journal": "交易日记",
    "dreaming": "经验整理",
    "weekly_summary": "周度摘要",
    "weekly_research_artifacts": "研究资料整理",
    "catalysts": "催化因素",
    "ideas": "机会研究",
    "agent_strategy_review": "策略回顾",
    "weekly_curator": "知识整理",
    "weekly_dreaming": "周度经验整理",
    "risk": "风险评估",
    "research": "研究分析",
    "technical": "技术分析",
    "read_news": "新闻读取",
    "execution": "交易分析与执行",
}


def step_description(step: WorkflowStep) -> dict:
    name = STEP_NAMES.get(step.id, step.id.replace("_", " "))
    is_agent = (
        step.type == "specialist"
        or step.uses.startswith("tool:builtin.agent_")
        or step.id == "screener_ai"
    )
    return {
        "id": step.id,
        "name": name,
        "type": step.type,
        "uses": step.uses,
        "depends_on": list(step.depends_on),
        "input_steps": sorted(set(re.findall(r"\{steps\.([^.}]+)", json.dumps(step.with_inputs)))),
        "participant": {
            "kind": "agent" if is_agent else "workflow" if step.type == "workflow" else "tool",
            "name": name + (" Agent" if is_agent else ""),
        },
    }


def describe_workflow(
    manifest: WorkflowManifest, *, depth: int = 0, assignments: dict | None = None
) -> dict:
    from trade_compass_agent.runtime.workflows.engine import load_workflow_asset

    steps = []
    for step in manifest.steps:
        item = step_description(step)
        from trade_compass_agent.bots.workflow import specialist_target

        target = specialist_target(step, manifest.path.parent.parent) if manifest.path else None
        item["assignable"] = target is not None
        assignment = (assignments or {}).get(step.id)
        if assignment:
            item["participant"] = {
                "kind": "bot",
                "name": assignment["name"],
                "bot_id": assignment["bot_id"],
            }
            item["input_steps"] = sorted(set(item["input_steps"]) | set(step.depends_on))
        if step.type == "workflow" and depth < 3 and manifest.path:
            child_path = (
                manifest.path.parent.parent / step.uses.removeprefix("workflow:") / "workflow.yaml"
            )
            if child_path.is_file():
                child_assignments = {target[0]: assignment} if target and assignment else None
                item["workflow"] = describe_workflow(
                    load_workflow_asset(child_path), depth=depth + 1, assignments=child_assignments
                )
        steps.append(item)
    return {
        "workflow_id": manifest.id,
        "version": manifest.version,
        "name": manifest.name,
        "steps": steps,
    }


def save_definition(
    run_dir: Path, manifest: WorkflowManifest, assignments: dict | None = None
) -> None:
    definition = describe_workflow(manifest, assignments=assignments)
    path = run_dir / "definition.json"
    with file_transaction(run_dir / ".definition.lock"):
        if path.is_file():
            if json.loads(path.read_text(encoding="utf-8")) != definition:
                raise ValueError("这个运行编号已保存另一份流程或分工，请发起新的运行。")
            return
        atomic_write(path, json.dumps(definition, ensure_ascii=False))


def receipt_path(run_dir: Path, step_id: str, attempt_id: str | None = None) -> Path:
    # Custom workflow step IDs never become path components.
    key = hashlib.sha256(step_id.encode()).hexdigest()
    if attempt_id:
        if not re.fullmatch(r"[a-f0-9]{32}", attempt_id):
            raise ValueError("步骤尝试编号无效")
        return run_dir / "steps" / key / f"{attempt_id}.json"
    return run_dir / "steps" / f"{key}.json"


def save_receipt(run_dir: Path, step_id: str, output, attempt_id: str | None = None) -> None:
    content = json.dumps(
        {"step_id": step_id, "attempt_id": attempt_id, "output": output},
        ensure_ascii=False,
        default=str,
    )
    if attempt_id:
        atomic_write(receipt_path(run_dir, step_id, attempt_id), content)
    atomic_write(receipt_path(run_dir, step_id), content)
