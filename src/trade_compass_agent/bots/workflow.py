"""Scoped Bot participation in pure specialist stages of scheduled workflows."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
import hashlib
import json
import sqlite3
import time

from trade_compass_agent.bots.models import SourceInput, TaskContext, WorkflowAssignment
from trade_compass_agent.bots.store import BotError, BotService, now
from trade_compass_agent.llm.providers import _remaining_request_time, check_execution_active


@dataclass(frozen=True)
class BotStageResult:
    text: str
    verification: dict
    degraded: bool = False


def research_payload(output):
    """Keep business fields; workflow registration metadata stays in run history."""
    if (
        not isinstance(output, dict)
        or output.get("schema_version") != 2
        or not output.get("workflow_id")
    ):
        return output
    envelope = {
        "workflow_id",
        "workflow_version",
        "primary_step_id",
        "run_id",
        "artifact_id",
        "created_at",
        "schema_version",
        "inputs_hash",
        "evaluation_status",
    }
    return {key: value for key, value in output.items() if key not in envelope}


def research_receipts(evidence):
    """A server-generated task instruction is context, never a user quotation."""
    result = []
    for name, raw in evidence:
        if name == "bot_read_source":
            try:
                source = json.loads(raw)
            except (ValueError, TypeError):
                source = {}
            if isinstance(source, dict) and source.get("collection") == "task_context":
                result.append(("task_research_context", raw))
                continue
        result.append((name, raw))
    return result


def specialist_target(step, directory):
    """Only pure specialist stages have a compatible Bot execution contract."""
    if step.type == "specialist":
        from trade_compass_agent.runtime.specialists.assets import load_specialist_profiles

        specialist_id = step.uses.removeprefix("specialist:")
        profile = load_specialist_profiles().get(specialist_id)
        if (
            profile
            and profile.output.mode == "structured_markdown"
            and profile.risk_policy.get("produces_broker_order") is False
            and not profile.risk_policy.get("executes_paper_trades")
        ):
            return step.id, specialist_id
        return None
    if step.type == "workflow":
        from trade_compass_agent.runtime.workflows.engine import load_workflow_asset

        path = directory / step.uses.removeprefix("workflow:") / "workflow.yaml"
        if path.is_file():
            child = load_workflow_asset(path)
            if len(child.steps) == 1 and child.steps[0].type == "specialist":
                return specialist_target(child.steps[0], directory)
    return None


def bindings_for_job(data_dir, job_id):
    path = data_dir / "scheduler.db"
    if not path.is_file():
        return {}
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='task_bot_assignments'"
        ).fetchone():
            return {}
        rows = db.execute(
            "SELECT a.step_id,a.bot_id,a.revision,b.revision AS bot_revision,b.spec,b.lifecycle "
            "FROM task_bot_assignments a JOIN bots b ON b.id=a.bot_id "
            "WHERE a.owner_id='local' AND a.job_id=?",
            (job_id,),
        ).fetchall()
    return {
        row["step_id"]: {
            "bot_id": row["bot_id"],
            "name": json.loads(row["spec"])["name"],
            "revision": row["revision"],
            "bot_revision": row["bot_revision"],
            "job_id": job_id,
            "root_step_id": row["step_id"],
            "lifecycle": row["lifecycle"],
        }
        for row in rows
    }


def save_assignment(config, job, step_id, request: WorkflowAssignment):
    from trade_compass_agent.runtime.workflows.engine import load_workflow_assets

    manifest = load_workflow_assets().get(job.workflow_id)
    step = next((item for item in manifest.steps if item.id == step_id), None) if manifest else None
    if step is None or specialist_target(step, manifest.path.parent.parent) is None:
        raise BotError("stage_not_assignable", "这个环节暂不支持交给 Bot 执行。", 422)
    service = BotService(config.data_dir, config.memory_dir)
    payload = {
        "op": "workflow_assignment",
        "job_id": job.id,
        "step_id": step_id,
        **request.model_dump(),
    }
    with service.connect(write=True) as db:
        previous = service._command(db, request.request_id, payload)
        if previous is not None:
            return previous
        row = db.execute(
            "SELECT * FROM task_bot_assignments WHERE owner_id=? AND job_id=? AND step_id=?",
            (service.owner_id, job.id, step_id),
        ).fetchone()
        revision = row["revision"] if row else 0
        if revision != request.expected_revision:
            raise BotError("revision_conflict", "分工已在其他地方更新，请读取最新分工后再保存。")
        bot = service._bot(db, request.bot_id) if request.bot_id else None
        if bot and (bot["lifecycle"] != "active" or not bot["spec"]["autonomy_enabled"]):
            raise BotError("bot_unavailable", "请先恢复这位 Bot，再分配工作。")
        db.execute(
            "INSERT INTO task_bot_assignments VALUES(?,?,?,?,?,?) ON CONFLICT(owner_id,job_id,step_id) "
            "DO UPDATE SET bot_id=excluded.bot_id,revision=excluded.revision,updated_at=excluded.updated_at",
            (service.owner_id, job.id, step_id, request.bot_id, revision + 1, now()),
        )
        return service._remember(
            db, request.request_id, payload, {"revision": revision + 1, "bot_id": request.bot_id}
        )


def assignment_revisions(data_dir, job_id):
    path = data_dir / "scheduler.db"
    if not path.is_file():
        return {}
    with sqlite3.connect(path) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='task_bot_assignments'"
        ).fetchone():
            return {}
        return {
            row[0]: row[1]
            for row in db.execute(
                "SELECT step_id,revision FROM task_bot_assignments WHERE owner_id='local' AND job_id=?",
                (job_id,),
            )
        }


def execute_bot_stage(
    config, assignment, *, workflow_run_id, step_id, task, profile, cancelled, on_link=None
):
    """Use normal Bot claims, verification and publication, bounded by the parent."""
    from trade_compass_agent.bots.runtime import BotExecutor
    from trade_compass_agent.runtime.workflows.inspection import STEP_NAMES

    service = BotService(config.data_dir, config.memory_dir)
    remaining = _remaining_request_time()
    if remaining is None:
        # Jobs on main may have no parent deadline. The delegated stage
        # still has its own configured execution budget.
        remaining = service.get(assignment["bot_id"])["spec"]["budget"]["run_seconds"]
    deadline = (datetime.now(timezone.utc) + timedelta(seconds=remaining)).isoformat()
    parent_id = assignment["parent_run_id"]
    context = TaskContext(
        job_id=assignment["job_id"], run_id=parent_id, step_id=assignment["root_step_id"]
    )
    sources = service._prepare_sources(
        [
            SourceInput(
                name="本次任务输入",
                content=str(task),
                collection="task_context",
                logical_id=f"{parent_id}:{context.step_id}",
            )
        ]
    )
    with service.connect(write=True) as db:
        bot = service._bot(db, assignment["bot_id"])
        existing = db.execute(
            "SELECT * FROM bot_workflow_links WHERE parent_run_id=? AND root_step_id=?",
            (parent_id, context.step_id),
        ).fetchone()
        if existing:
            work_id = existing["work_id"]
            if existing["bot_id"] != bot["id"]:
                raise BotError("assignment_conflict", "这次运行已经分配给另一位 Bot。")
            previous_source = db.execute(
                "SELECT s.sha256 FROM bot_work_items w JOIN bot_events e ON e.id=w.origin_event_id JOIN bot_sources s ON s.id=json_extract(e.payload,'$.source_ids[0]') WHERE w.id=? AND s.bot_id=?",
                (work_id, bot["id"]),
            ).fetchone()
            if (
                not previous_source
                or previous_source["sha256"] != hashlib.sha256(str(task).encode()).hexdigest()
            ):
                raise BotError(
                    "upstream_changed", "本次上游资料已改变，旧复核结果不能复用，请发起新的运行。"
                )
        else:
            parent = db.execute(
                "SELECT status FROM job_runs WHERE id=? AND job_id=?", (parent_id, context.job_id)
            ).fetchone()
            if not parent or parent["status"] != "running" or cancelled():
                raise BotError("parent_stopped", "上游任务已经停止。")
            if bot["lifecycle"] != "active" or not bot["spec"]["autonomy_enabled"]:
                raise BotError("bot_unavailable", "这位 Bot 已暂停任务跟进，研究环节未执行。")
            if bot["revision"] != assignment["bot_revision"]:
                raise BotError("bot_changed", "Bot 设置已改变，请在新的任务运行中使用最新设置。")
            source_ids = service._store_sources(db, bot["id"], sources)
            role_name = STEP_NAMES.get(context.step_id, profile.name)
            from trade_compass_agent.runtime.bot_report_contract import SECTION_LABELS

            sections = [
                SECTION_LABELS.get(section, section) for section in profile.output.required_sections
            ]
            objective = f"根据本次任务输入完成{role_name}，区分事实、风险与待确认事项。"
            instructions = (
                objective + f"输出包含这些部分：{'、'.join(sections)}。"
                "研究完成后提交 finish_work；资料不足时保留缺口，需要用户决定时提出具体问题。"
            )
            event_id = service._event(
                db,
                bot["id"],
                "workflow_assignment",
                f"workflow:{parent_id}:{context.step_id}",
                {
                    "content": instructions,
                    "source_ids": source_ids,
                    "task_context": context.model_dump(),
                },
                state="consumed",
            )
            work_id = service._new_work(
                db, bot["id"], f"日常任务 · {role_name}", objective, event_id=event_id
            )
            db.execute(
                "INSERT INTO bot_workflow_links VALUES(?,?,?,?,?,?,1)",
                (work_id, bot["id"], parent_id, workflow_run_id, step_id, context.step_id),
            )
            service._publish(
                db,
                bot,
                f"assignment:{parent_id}:{context.step_id}",
                "assistant",
                "已接到日常任务中的研究工作，可在工作页查看进展。",
                work_id=work_id,
                task_context=context.model_dump(),
            )
    if on_link:
        on_link(
            {
                "bot_id": bot["id"],
                "name": bot["spec"]["name"],
                "work_id": work_id,
                "parent_run_id": parent_id,
                "root_step_id": context.step_id,
            }
        )
    service.flush_outbox()
    completed = False
    try:
        while datetime.now(timezone.utc).isoformat() < deadline:
            check_execution_active()
            if cancelled():
                raise BotError("parent_stopped", "上游任务已经停止。")
            with service.connect() as db:
                work = service._owned(db, "bot_work_items", bot["id"], work_id)
                parent = db.execute(
                    "SELECT status FROM job_runs WHERE id=?", (parent_id,)
                ).fetchone()
                latest = db.execute(
                    "SELECT j.id AS run_id,j.status,j.message,j.error,r.retry_after FROM bot_runs r JOIN job_runs j ON j.id=r.run_id WHERE r.work_id=? ORDER BY j.created_at DESC LIMIT 1",
                    (work_id,),
                ).fetchone()
                report = (
                    db.execute(
                        "SELECT verification FROM bot_workflow_reports WHERE run_id=? AND work_id=?",
                        (latest["run_id"], work_id),
                    ).fetchone()
                    if latest
                    else None
                )
            if not parent or parent["status"] != "running":
                raise BotError("parent_stopped", "上游任务已经停止。")
            if report:
                completed = True
                return BotStageResult(
                    work["outcome"],
                    json.loads(report["verification"]),
                    latest["status"] != "completed",
                )
            if work["state"] not in {"queued", "active"}:
                raise BotError(
                    "work_incomplete", work["outcome"] or "Bot 需要补充信息或已暂停，研究尚未完成。"
                )
            if latest and latest["status"] in {"failed", "timed_out", "degraded", "skipped"}:
                raise BotError(
                    "work_incomplete", latest["message"] or latest["error"] or "Bot 研究未完成。"
                )
            claim = service.claim("work", work_id=work_id, parent_deadline=deadline, config=config)
            if claim:
                claim["parent_cancelled"] = cancelled
                BotExecutor(config, service).execute(claim, stopped=cancelled)
                continue
            current = service.snapshot(bot["id"], config=config)
            if current["execution"]["limited_until"]:
                raise BotError("model_limited", "模型额度暂时受限，本次任务的 Bot 研究尚未完成。")
            if current["execution"]["budget_exhausted"]:
                raise BotError("bot_budget", "这位 Bot 今天的处理预算已用完，研究未执行。")
            if current["bot"]["lifecycle"] != "active":
                raise BotError("bot_unavailable", "这位 Bot 已暂停，研究尚未完成。")
            time.sleep(
                min(
                    0.2,
                    max(
                        0,
                        (
                            datetime.fromisoformat(deadline) - datetime.now(timezone.utc)
                        ).total_seconds(),
                    ),
                )
            )
        raise BotError("parent_timeout", "任务执行期限已到，Bot 研究尚未完成。")
    finally:
        if not completed:
            with service.connect(write=True) as db:
                db.execute(
                    "UPDATE bot_work_items SET state='paused',updated_at=? WHERE id=? AND state IN ('queued','active')",
                    (now(), work_id),
                )
                db.execute(
                    "UPDATE job_runs SET status='skipped',finished_at=?,error='上游研究环节已停止' WHERE status='running' AND id IN (SELECT run_id FROM bot_runs WHERE work_id=?)",
                    (now(), work_id),
                )


def recover_workflow_work(db):
    """Orphaned parent executions cannot leave a privately owned worker running."""
    orphaned = [
        row[0]
        for row in db.execute(
            "SELECT l.work_id FROM bot_workflow_links l LEFT JOIN job_runs j ON j.id=l.parent_run_id WHERE l.managed=1 AND (j.status IS NULL OR j.status NOT IN ('queued','running'))"
        )
    ]
    for work_id in orphaned:
        db.execute(
            "UPDATE bot_work_items SET state='paused',updated_at=? WHERE id=? AND state IN ('queued','active')",
            (now(), work_id),
        )
        db.execute(
            "UPDATE job_runs SET status='skipped',finished_at=?,error='上游任务已结束' WHERE status='running' AND id IN (SELECT run_id FROM bot_runs WHERE work_id=?)",
            (now(), work_id),
        )


def workflow_evidence(data_dir, claim):
    """Read only receipts owned by this run and declared as this role's inputs."""
    from trade_compass_agent.runtime.workflows.inspection import receipt_path

    link = claim["workflow_link"]
    directory = data_dir / "workflow_runs" / link["parent_run_id"]
    definition_path = directory / "definition.json"
    if not definition_path.is_file():
        return []
    definition = json.loads(definition_path.read_text(encoding="utf-8"))
    steps = {step["id"]: step for step in definition["steps"]}
    step = steps.get(link["root_step_id"])
    if not step or step.get("participant", {}).get("bot_id") != claim["bot"]["id"]:
        raise BotError("evidence_scope", "研究分工与本次任务记录不一致。")
    evidence = []
    for step_id in step["depends_on"]:
        producer = steps[step_id]
        path = receipt_path(directory, step_id)
        if not path.is_file():
            continue
        receipt = json.loads(path.read_text(encoding="utf-8"))
        if receipt.get("step_id") != step_id:
            raise BotError("evidence_scope", "上游回执与任务环节不一致。")
        output = receipt["output"]
        if producer["type"] == "workflow":
            from trade_compass_agent.runtime.workflows.observations import (
                research_output_observation,
            )

            child_run_id = f"{link['parent_run_id']}-{step_id}"
            execution_path = directory.parent / child_run_id / "run.json"
            if not execution_path.resolve().is_relative_to(directory.parent.resolve()):
                raise BotError("evidence_scope", "上游执行记录路径无效。")
            execution_record = None
            if execution_path.is_file():
                execution_record = json.loads(execution_path.read_text(encoding="utf-8"))
            observation = research_output_observation(
                producer["uses"],
                output,
                run_id=child_run_id,
                step_id=step_id,
                execution_record=execution_record,
            )
            if observation is not None:
                evidence.append(("workflow_research_output", observation.model_dump_json()))
            continue
        if producer["type"] != "tool":
            continue
        raw = (
            output
            if isinstance(output, str)
            else json.dumps(output, ensure_ascii=False, default=str)
        )
        evidence.append((producer["uses"].removeprefix("tool:"), raw))
    return evidence
