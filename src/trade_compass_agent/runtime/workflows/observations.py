"""Typed observations about this run's research output, never market coverage."""

from datetime import date, datetime
import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


class ResearchOutputObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    workflow_id: Literal["idea_generation_cn"] = "idea_generation_cn"
    run_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,240}$")
    step_id: str = Field(min_length=1, max_length=200)
    state: Literal["available", "unavailable"]
    as_of: date | None = None
    recorded_at: datetime | None = None
    candidate_count: int | None = Field(default=None, strict=True, ge=0)
    warning_count: int | None = Field(default=None, strict=True, ge=0)
    verification: dict = Field(default_factory=dict)
    error: str | None = None
    degraded: bool = False
    execution_status: Literal["completed", "degraded", "failed", "timed_out", "unknown"] = "unknown"
    execution_finished_at: datetime | None = None

    @model_validator(mode="after")
    def check_availability(self):
        if self.state == "available" and self.candidate_count is None:
            raise ValueError("available research output requires a candidate count")
        if self.state == "available" and (
            self.error
            or self.degraded
            or self.verification.get("status") == "incomplete"
            or self.verification.get("execution") == "failed"
            or self.execution_status not in {"completed", "unknown"}
        ):
            raise ValueError("incomplete output cannot establish a confirmed collection")
        if self.state == "unavailable" and any(
            value is not None for value in (self.candidate_count, self.warning_count)
        ):
            raise ValueError("unavailable output cannot establish an empty collection")
        return self


def research_output_observation(producer, output, *, run_id, step_id, execution_record=None):
    if producer != "workflow:idea_generation_cn":
        return None
    if not isinstance(output, dict):
        return ResearchOutputObservation(run_id=run_id, step_id=step_id, state="unavailable")
    verification = output.get("verification") or {}
    if not isinstance(verification, dict):
        return ResearchOutputObservation(
            run_id=run_id, step_id=step_id, state="unavailable", error="上游核验记录无效"
        )
    identity_matches = output.get("run_id") == run_id
    execution_status = "unknown"
    execution_finished_at = None
    if execution_record is not None:
        if (
            not isinstance(execution_record, dict)
            or execution_record.get("run_id") != run_id
            or execution_record.get("workflow_id") != "idea_generation_cn"
        ):
            return ResearchOutputObservation(
                run_id=run_id,
                step_id=step_id,
                state="unavailable",
                error="上游执行记录与本次任务不一致",
            )
        if execution_record.get("status") in {"completed", "degraded", "failed", "timed_out"}:
            execution_status = execution_record["status"]
            execution_finished_at = execution_record.get("finished_at")
    available = (
        output.get("workflow_id") == "idea_generation_cn"
        and identity_matches
        and not output.get("degraded")
        and not output.get("error")
        and verification.get("status", "complete") == "complete"
        and verification.get("execution", "completed") == "completed"
        and isinstance(output.get("ideas"), list)
        and execution_status in {"completed", "unknown"}
    )
    return ResearchOutputObservation(
        run_id=run_id,
        step_id=step_id,
        state="available" if available else "unavailable",
        as_of=output.get("as_of"),
        recorded_at=output.get("created_at"),
        candidate_count=len(output["ideas"]) if available else None,
        warning_count=len(output["warnings"])
        if available and isinstance(output.get("warnings"), list)
        else None,
        verification=verification,
        error=output.get("error") if identity_matches else "上游运行编号与本次记录不一致",
        degraded=bool(output.get("degraded")),
        execution_status=execution_status,
        execution_finished_at=execution_finished_at,
    )


def research_output_facts(data, receipt_id):
    from trade_compass_agent.runtime.bot_report_contract import Fact, observation_time

    if (
        not isinstance(data, dict)
        or data.get("schema_version") != 1
        or data.get("workflow_id") != "idea_generation_cn"
    ):
        return []
    try:
        observation = ResearchOutputObservation.model_validate(data)
    except ValidationError:
        return []
    scope = json.dumps(
        {
            "workflow_run_id": observation.run_id,
            "step_id": observation.step_id,
            "as_of": observation.as_of.isoformat() if observation.as_of else None,
        },
        ensure_ascii=False,
    )
    observed_at = (
        observation_time(observation.recorded_at.isoformat()) if observation.recorded_at else None
    )
    result = []
    if observation.execution_status != "unknown":
        pointer = "/execution_status"
        labels = {
            "completed": "已完成",
            "degraded": "部分完成",
            "failed": "未完成",
            "timed_out": "已超时",
        }
        result.append(
            Fact(
                id=hashlib.sha256((receipt_id + pointer).encode()).hexdigest()[:24],
                receipt_id=receipt_id,
                pointer=pointer,
                subject="本次机会研究",
                account="",
                metric="execution_status",
                label="生成状态",
                value=labels[observation.execution_status],
                unit="",
                observed_at=observation_time(observation.execution_finished_at.isoformat())
                if observation.execution_finished_at
                else None,
                kind="identity",
                source="机会研究运行记录",
                timeframe=observation.as_of.isoformat() if observation.as_of else "",
                scope=scope,
            )
        )
    if observation.state != "available":
        return result
    for metric, label in (("candidate_count", "本次候选数量"), ("warning_count", "本次预警数量")):
        value = getattr(observation, metric)
        if value is None:
            continue
        pointer = f"/{metric}"
        result.append(
            Fact(
                id=hashlib.sha256((receipt_id + pointer).encode()).hexdigest()[:24],
                receipt_id=receipt_id,
                pointer=pointer,
                subject="本次机会研究",
                account="",
                metric=metric,
                label=label,
                value=str(value),
                unit="条",
                observed_at=observed_at,
                kind="workflow_count",
                source="机会研究运行记录",
                timeframe=observation.as_of.isoformat() if observation.as_of else "",
                scope=scope,
            )
        )
    return result
