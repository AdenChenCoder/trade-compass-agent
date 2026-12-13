from __future__ import annotations

import json
import hashlib
import uuid
import time
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from trade_compass_agent.config import (
    PACKAGE_ROOT,
    PROJECT_ROOT,
    AppConfig,
    load_app_config,
    resolve_schema_path,
)
from trade_compass_agent.runtime.market_stack import MarketStack
from trade_compass_agent.runtime.run_trace import TurnTraceWriter
from trade_compass_agent.runtime.schema_validator import validate_schema
from trade_compass_agent.runtime.specialists.asset_runner import structure_specialist_output
from trade_compass_agent.runtime.specialists.assets import load_specialist_profiles
from trade_compass_agent.runtime.specialists.run import run_specialist
from trade_compass_agent.runtime.tools.policy import default_tool_policy
from trade_compass_agent.runtime.tools.readers import run_reader_tool
from trade_compass_agent.runtime.tools.registry import ToolRegistry
from trade_compass_agent.runtime.types import TurnEvent
from trade_compass_agent.llm.providers import LLMExecutionCancelled, check_execution_active, llm_request_deadline

BUILTIN_WORKFLOW_DIR = PACKAGE_ROOT / "workflows"


class WorkflowError(ValueError):
    pass


@dataclass(frozen=True)
class WorkflowStep:
    id: str
    type: str
    uses: str
    depends_on: tuple[str, ...] = ()
    with_inputs: dict[str, Any] = field(default_factory=dict)
    timeout_seconds: int | None = None
    persist_artifact: bool = False
    primary_output: bool = False
    when: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WorkflowManifest:
    id: str
    version: int
    name: str
    description: str
    owner: str
    inputs: dict[str, Any]
    steps: tuple[WorkflowStep, ...]
    output_schema: str
    risk_policy: dict[str, Any]
    persistence: dict[str, Any] = field(default_factory=dict)
    timeout_seconds: int | None = None
    retry_policy: dict[str, Any] = field(default_factory=dict)
    degradation_policy: dict[str, Any] = field(default_factory=dict)
    evaluation_hooks: tuple[str, ...] = ()
    path: Path | None = None

    def resolve_output_schema(self) -> Path:
        """Locate the declared schema in the workflow, installation, or checkout."""
        raw_path = self.output_schema
        if self.path is None:
            return PROJECT_ROOT / raw_path
        candidate = self.path.parent / raw_path
        if candidate.is_file():
            return candidate
        package_prefix = "src/trade_compass_agent/"
        if raw_path.startswith(package_prefix):
            packaged = PACKAGE_ROOT / raw_path.removeprefix(package_prefix)
            if packaged.is_file():
                return packaged
        if raw_path.startswith("schemas/"):
            return resolve_schema_path(raw_path)
        return PROJECT_ROOT / raw_path


@dataclass(frozen=True)
class WorkflowStepResult:
    step_id: str
    type: str
    uses: str
    output: Any
    warnings: tuple[str, ...] = ()

    def model_dump(self) -> dict[str, Any]:
        return json.loads(json.dumps(asdict(self), ensure_ascii=False, default=str))


@dataclass(frozen=True)
class WorkflowRunContext:
    run_id: str
    trigger: str
    data_dir: Path
    trace_writer: TurnTraceWriter
    started_at: str
    inputs_hash: str
    bot_assignments: dict = field(default_factory=dict, compare=False, repr=False)
    parent_cancelled: Callable[[], bool] | None = field(default=None, compare=False, repr=False)
    cancelled: threading.Event = field(default_factory=threading.Event, compare=False, repr=False)
    external_cancelled: threading.Event | None = field(default=None, compare=False, repr=False)
    active_steps: dict[str, dict] = field(default_factory=dict, compare=False, repr=False)
    state_lock: threading.Lock = field(default_factory=threading.Lock, compare=False, repr=False)

    def is_cancelled(self) -> bool:
        return (self.cancelled.is_set() or bool(self.external_cancelled and self.external_cancelled.is_set())
                or bool(self.parent_cancelled and self.parent_cancelled()))

    @property
    def trace_path(self) -> Path:
        return self.trace_writer.trace_path

    def record(self, event: str, data: dict[str, Any] | None = None) -> None:
        payload = data or {}
        with self.state_lock:
            if event in {"builtin.step_started", "builtin.step_finished"}:
                if self.cancelled.is_set():
                    return
                if event == "builtin.step_started":
                    self.active_steps[payload["step_id"]] = payload
                else:
                    self.active_steps.pop(payload["step_id"], None)
            self.trace_writer.record(TurnEvent(event=event, data=payload))

    def finish_active_steps(self, error: str) -> None:
        with self.state_lock:
            self.cancelled.set()
            for step_id in self.active_steps:
                self.trace_writer.record(TurnEvent(event="builtin.step_finished", data={
                    "step_id": step_id, "status": "failed", "error": error,
                }))
            self.active_steps.clear()


REQUIRED_V2_WORKFLOW_FIELDS = (
    "id",
    "version",
    "name",
    "description",
    "owner",
    "inputs",
    "steps",
    "output_schema",
    "persistence",
    "risk_policy",
    "retry_policy",
    "degradation_policy",
    "evaluation_hooks",
)

SUPPORTED_STEP_TYPES = {"tool", "specialist", "workflow", "compose", "evaluate"}
MAX_SUBWORKFLOW_DEPTH = 3


def load_workflow_assets(directory: Path = BUILTIN_WORKFLOW_DIR) -> dict[str, WorkflowManifest]:
    workflows: dict[str, WorkflowManifest] = {}
    if not directory.is_dir():
        return workflows
    for path in sorted(directory.glob("*/workflow.yaml")):
        manifest = load_workflow_asset(path)
        if manifest.id in workflows:
            raise WorkflowError(f"duplicate workflow id: {manifest.id}")
        workflows[manifest.id] = manifest
    return workflows


def load_workflow_asset(path: Path) -> WorkflowManifest:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise WorkflowError(f"{path}: workflow manifest must be an object")
    missing = [field for field in REQUIRED_V2_WORKFLOW_FIELDS if field not in raw]
    if missing:
        raise WorkflowError(f"{path}: missing required fields: {', '.join(missing)}")
    workflow_id = str(raw["id"])
    if path.parent.name != workflow_id:
        raise WorkflowError(f"{path}: workflow id must match folder name")
    steps = tuple(_load_step(item, path) for item in raw.get("steps") or [])
    _validate_dag(workflow_id, steps)
    return WorkflowManifest(
        id=workflow_id,
        version=int(raw["version"]),
        name=str(raw["name"]),
        description=str(raw["description"]),
        owner=str(raw["owner"]),
        inputs=dict(raw.get("inputs") or {}),
        steps=steps,
        output_schema=str(raw["output_schema"]),
        risk_policy=dict(raw.get("risk_policy") or {}),
        persistence=dict(raw.get("persistence") or {}),
        timeout_seconds=_optional_positive_int(raw.get("timeout_seconds"), path, "timeout_seconds"),
        retry_policy=dict(raw.get("retry_policy") or {}),
        degradation_policy=dict(raw.get("degradation_policy") or {}),
        evaluation_hooks=tuple(str(item) for item in raw.get("evaluation_hooks") or ()),
        path=path,
    )


def run_workflow_asset(
    manifest: WorkflowManifest,
    inputs: dict[str, Any],
    *,
    config: AppConfig | None = None,
    stack: MarketStack | None = None,
    persist: bool = True,
    data_dir: Path | None = None,
    trigger: str = "runtime",
    run_id: str | None = None,
    cancel_event: threading.Event | None = None,
    _depth: int = 0,
    _visited: tuple[str, ...] = (),
    _bot_assignments: dict | None = None,
    _parent_cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    _validate_inputs(manifest, inputs)
    if _depth > MAX_SUBWORKFLOW_DEPTH:
        raise WorkflowError(f"workflow nesting exceeds max depth: {MAX_SUBWORKFLOW_DEPTH}")
    if manifest.id in _visited:
        chain = " -> ".join((*_visited, manifest.id))
        raise WorkflowError(f"workflow cycle detected: {chain}")
    app_config = config or load_app_config()
    market_stack = stack or MarketStack.from_config(app_config)
    root = data_dir or app_config.data_dir
    workflow_run_id = run_id or str(inputs.get("run_id") or uuid.uuid4().hex)
    context = WorkflowRunContext(
        run_id=workflow_run_id,
        trigger=trigger,
        data_dir=root,
        trace_writer=TurnTraceWriter(root / "workflow_runs" / workflow_run_id),
        started_at=_utc_now(),
        inputs_hash=_hash(inputs),
        bot_assignments=_bot_assignments or {},
        parent_cancelled=_parent_cancelled,
        external_cancelled=cancel_event,
    )
    from trade_compass_agent.runtime.workflows.inspection import save_definition
    save_definition(context.trace_writer.run_dir, manifest, context.bot_assignments)
    context.record("builtin.started", {"workflow_id": manifest.id, "trigger": trigger})
    outputs: dict[str, WorkflowStepResult] = {}
    warnings: list[str] = []
    artifact_paths: list[str] = []
    status = "completed"
    error = ""
    deadline = time.monotonic() + manifest.timeout_seconds if manifest.timeout_seconds is not None else None

    def publication_cancelled() -> bool:
        # A failed step closes its trace, while an allowed degraded report may still publish.
        return ((cancel_event is not None and cancel_event.is_set())
                or (deadline is not None and time.monotonic() >= deadline))

    def check_publication_active() -> None:
        with llm_request_deadline(deadline, is_cancelled=publication_cancelled):
            check_execution_active()

    try:
        with llm_request_deadline(deadline, is_cancelled=context.is_cancelled):
            _execute_steps_with_retry(
                manifest,
                inputs,
                outputs,
                warnings,
                artifact_paths,
                market_stack,
                app_config,
                context,
                data_dir=root,
                persist=persist,
                trigger=trigger,
                depth=_depth,
                visited=(*_visited, manifest.id),
            )
            check_execution_active()
        if cancel_event is not None and cancel_event.is_set():
            raise TimeoutError(f"{manifest.id}: scheduler deadline reached")
        output = _with_metadata(manifest, inputs, _compose_workflow_output(manifest, inputs, outputs, warnings), context)
        if output.get("degraded"):
            status = "degraded"
            error = str(output.get("error") or "workflow degraded")
        validate_workflow_asset_output(manifest, output)
        check_publication_active()
        context.record("builtin.schema_validated", {"workflow_id": manifest.id})
        if persist:
            artifact = persist_workflow_asset_output(manifest, output, data_dir=root, check_active=check_publication_active)
            if artifact is not None:
                artifact_paths.append(str(artifact))
                context.record("builtin.artifact_written", {"path": str(artifact)})
        return output
    except (Exception, LLMExecutionCancelled) as exc:
        status = "timed_out" if isinstance(exc, LLMExecutionCancelled) or context.is_cancelled() else "failed"
        error = f"{type(exc).__name__}: {exc}"
        context.finish_active_steps(error)
        context.record("builtin.failed", {"workflow_id": manifest.id, "error": error})
        if status == "timed_out":
            raise TimeoutError(error) from exc
        if not _should_degrade(manifest):
            raise
        output = _degraded_output(manifest, inputs, context, error, warnings)
        validate_workflow_asset_output(manifest, output)
        try:
            check_publication_active()
            if persist:
                artifact = persist_workflow_asset_output(manifest, output, data_dir=root, check_active=check_publication_active)
                if artifact is not None:
                    artifact_paths.append(str(artifact))
                    context.record("builtin.degraded_artifact_written", {"path": str(artifact)})
        except (TimeoutError, LLMExecutionCancelled) as stopped:
            status, error = "timed_out", str(stopped)
            raise TimeoutError(error) from stopped
        return output
    finally:
        _persist_run_record(
            context,
            {
                "run_id": context.run_id,
                "workflow_id": manifest.id,
                "workflow_version": manifest.version,
                "trigger": trigger,
                "status": status,
                "started_at": context.started_at,
                "finished_at": _utc_now(),
                "inputs_hash": context.inputs_hash,
                "artifact_paths": artifact_paths,
                "trace_path": str(context.trace_path),
                "warnings": warnings,
                "error": error,
            },
        )


def _execute_steps_with_retry(
    manifest: WorkflowManifest,
    inputs: dict[str, Any],
    outputs: dict[str, WorkflowStepResult],
    warnings: list[str],
    artifact_paths: list[str],
    stack: MarketStack,
    config: AppConfig,
    context: WorkflowRunContext,
    *,
    data_dir: Path,
    persist: bool,
    trigger: str,
    depth: int,
    visited: tuple[str, ...],
) -> None:
    attempts = 1 + max(0, int(manifest.retry_policy.get("max_retries") or 0))
    backoff = max(0, int(manifest.retry_policy.get("backoff_seconds") or 0))
    last_error: Exception | None = None
    for attempt in range(attempts):
        if context.is_cancelled():
            raise TimeoutError(f"{manifest.id}: workflow cancelled")
        if attempt:
            context.record("builtin.retry", {"attempt": attempt + 1})
            if context.external_cancelled is not None:
                context.external_cancelled.wait(backoff)
            else:
                time.sleep(backoff)
            if context.is_cancelled():
                raise TimeoutError(f"{manifest.id}: workflow cancelled")
        outputs.clear()
        warnings.clear()
        try:
            _execute_steps_with_timeout(
                manifest,
                inputs,
                outputs,
                warnings,
                artifact_paths,
                stack,
                config,
                context,
                data_dir=data_dir,
                persist=persist,
                trigger=trigger,
                depth=depth,
                visited=visited,
            )
        except Exception as exc:
            last_error = exc
            context.record("builtin.attempt_failed", {"attempt": attempt + 1, "error": str(exc)})
            if context.is_cancelled():
                raise
            continue
        return
    assert last_error is not None
    raise last_error


def _execute_steps_with_timeout(
    manifest: WorkflowManifest,
    inputs: dict[str, Any],
    outputs: dict[str, WorkflowStepResult],
    warnings: list[str],
    artifact_paths: list[str],
    stack: MarketStack,
    config: AppConfig,
    context: WorkflowRunContext,
    *,
    data_dir: Path,
    persist: bool,
    trigger: str,
    depth: int,
    visited: tuple[str, ...],
) -> None:
    def execute_steps() -> None:
        _execute_steps_once(
            manifest, inputs, outputs, warnings, artifact_paths, stack, config, context,
            data_dir=data_dir, persist=persist, trigger=trigger, depth=depth, visited=visited,
        )

    if manifest.timeout_seconds is None:
        execute_steps()
        return

    from trade_compass_agent.data.network import drain_timeout_workers, run_with_timeout
    message = f"{manifest.id}: workflow timed out after {manifest.timeout_seconds}s"
    try:
        with drain_timeout_workers():
            run_with_timeout(execute_steps, max(.01, manifest.timeout_seconds), manifest.id,
                             is_cancelled=context.is_cancelled,
                             on_timeout=lambda: context.finish_active_steps(message))
    except TimeoutError as exc:
        context.finish_active_steps(message)
        context.record("builtin.timeout", {"timeout_seconds": manifest.timeout_seconds})
        raise TimeoutError(message) from exc


def _execute_steps_once(
    manifest: WorkflowManifest,
    inputs: dict[str, Any],
    outputs: dict[str, WorkflowStepResult],
    warnings: list[str],
    artifact_paths: list[str],
    stack: MarketStack,
    config: AppConfig,
    context: WorkflowRunContext,
    *,
    data_dir: Path,
    persist: bool,
    trigger: str,
    depth: int,
    visited: tuple[str, ...],
) -> None:
    for step in _topological_steps(manifest.steps):
        if context.is_cancelled():
            context.record("builtin.cancelled", {"before_step": step.id})
            return
        from trade_compass_agent.runtime.workflows.inspection import save_receipt, step_description
        input_steps = set(step_description(step)['input_steps'])
        if step.id in context.bot_assignments:
            input_steps.update(step.depends_on)
        attempt_id = uuid.uuid4().hex
        context.record("builtin.step_started", {"step_id": step.id, "type": step.type, "uses": step.uses,
                                              "input_steps": sorted(input_steps), 'attempt_id': attempt_id})
        if not _step_condition_met(step, inputs):
            result = WorkflowStepResult(
                step_id=step.id,
                type=step.type,
                uses=step.uses,
                output={"skipped": True, "reason": "input condition not met"},
            )
        else:
            result = _run_step(
                step,
                inputs,
                outputs,
                stack,
                config,
                data_dir=data_dir,
                trigger=trigger,
                parent_run_id=context.run_id,
                depth=depth,
                visited=visited,
                workflow_directory=_workflow_asset_directory(manifest),
                manifest=manifest,
                cancel_event=context.cancelled,
                bot_assignment=context.bot_assignments.get(step.id),
                on_event=lambda name, data, step_id=step.id: context.record(name, {**data, "workflow_step_id": step_id}),
                is_cancelled=context.is_cancelled,
            )
        if context.is_cancelled():
            return
        check_execution_active()
        save_receipt(context.trace_writer.run_dir, step.id, result.output, attempt_id)
        outputs[step.id] = result
        warnings.extend(result.warnings)
        if step.persist_artifact and persist:
            artifact = persist_workflow_step_artifact(manifest, step, result, inputs, context, data_dir=data_dir)
            artifact_paths.append(str(artifact))
            context.record("builtin.step_artifact_written", {"step_id": step.id, "path": str(artifact)})
        result_output = _output_as_dict(result.output)
        result_data = result_output.get("data") if isinstance(result_output.get("data"), dict) else {}
        result_error = str(result_output.get("error") or result_data.get("error") or "")
        verification = result_output.get("verification") or result_data.get("verification") or {}
        context.record(
            "builtin.step_finished",
            {
                "step_id": step.id,
                "warning_count": len(result.warnings),
                "status": ("skipped" if result_output.get('skipped') else
                           "failed" if verification.get("execution") == "failed" else
                           "degraded" if verification.get("status") == "incomplete" else
                           "failed" if result_error else "degraded" if result_data.get("degraded") or result_output.get("degraded") else "completed"),
                **({"error": result_error} if result_error else {}),
                **({"verification": verification} if verification else {}),
            },
        )


def run_workflow_asset_by_id(
    workflow_id: str,
    inputs: dict[str, Any],
    *,
    directory: Path = BUILTIN_WORKFLOW_DIR,
    config: AppConfig | None = None,
    stack: MarketStack | None = None,
    persist: bool = True,
    data_dir: Path | None = None,
    trigger: str = "runtime",
    run_id: str | None = None,
    cancel_event: threading.Event | None = None,
    _depth: int = 0,
    _visited: tuple[str, ...] = (),
    _bot_assignments: dict | None = None,
    _parent_cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    workflows = load_workflow_assets(directory)
    manifest = workflows.get(workflow_id)
    if manifest is None:
        raise WorkflowError(f"unknown workflow asset: {workflow_id}")
    return run_workflow_asset(
        manifest,
        inputs,
        config=config,
        stack=stack,
        persist=persist,
        data_dir=data_dir,
        trigger=trigger,
        run_id=run_id,
        cancel_event=cancel_event,
        _depth=_depth,
        _visited=_visited,
        _bot_assignments=_bot_assignments,
        _parent_cancelled=_parent_cancelled,
    )


def validate_workflow_asset_output(manifest: WorkflowManifest, output: dict[str, Any]) -> None:
    schema_path = manifest.resolve_output_schema()
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    validate_schema(output, schema)


def persist_workflow_asset_output(
    manifest: WorkflowManifest,
    output: dict[str, Any],
    *,
    data_dir: Path,
    check_active: Callable[[], None] = check_execution_active,
) -> Path | None:
    persistence = manifest.persistence or {}
    if persistence.get("kind") != "jsonl":
        return None
    template = str(persistence.get("path_template") or "")
    if not template:
        return None
    rendered = template.format(
        date=str(output.get("as_of", "unknown")),
        mode=str(output.get("mode") or inputs_mode_from_output(output)),
        week=_week_key(str(output.get("as_of", "unknown"))),
        workflow_id=manifest.id,
        run_id=str(output.get("run_id", "")),
    )
    path = data_dir / rendered.removeprefix("data/")
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(output, ensure_ascii=False, sort_keys=True) + "\n"
    check_active()
    with path.open("a", encoding="utf-8") as handle:
        check_active()
        handle.write(line)
    return path


def _compose_workflow_output(
    manifest: WorkflowManifest,
    inputs: dict[str, Any],
    outputs: dict[str, WorkflowStepResult],
    warnings: list[str],
) -> dict[str, Any]:
    primary_step_id, primary = _primary_step_payload(manifest, outputs)
    from trade_compass_agent.runtime.report_contract import combine_verifications, incomplete
    verification = combine_verifications({key: _output_as_dict(value.output) for key, value in outputs.items()})
    primary = {key: value for key, value in primary.items() if key != "steps"}
    merged_warnings = [*warnings]
    if isinstance(primary.get("warnings"), list):
        merged_warnings.extend(str(item) for item in primary["warnings"])
    if primary.get("error"):
        merged_warnings.append(f"primary output step failed: {primary_step_id}: {primary['error']}")
    degraded = bool(primary.get("error") or primary.get("degraded") or incomplete(verification))
    degraded_steps = []
    degradation_errors = []
    step_snapshots: dict[str, dict[str, Any]] = {}
    for result in outputs.values():
        step_output = _output_as_dict(result.output)
        data = step_output.get("data") if isinstance(step_output.get("data"), dict) else step_output
        if result.step_id in {"mark_to_market", "pnl_review", "portfolio_scan", "portfolio_check", "exit_check"}:
            snapshot_fields = {
                k: data[k]
                for k in ("positions", "alerts", "alert_records")
                if isinstance(data, dict) and k in data
            }
            if snapshot_fields:
                step_snapshots[result.step_id] = snapshot_fields
        if data.get("degraded") or data.get("error") or step_output.get("degraded") or step_output.get("error"):
            degraded = True
            degraded_steps.append(result.step_id)
            step_warnings = [str(item) for item in data.get("warnings", [])]
            merged_warnings.extend(step_warnings)
            reason = data.get("error") or step_output.get("error") or "; ".join(step_warnings) or "degraded"
            degradation_errors.append(f"{result.step_id}: {reason}")
    return {
        **primary,
        "workflow_id": manifest.id,
        "workflow_version": manifest.version,
        "as_of": str(primary.get("as_of") or inputs.get("as_of") or ""),
        "primary_step_id": primary_step_id,
        "warnings": list(dict.fromkeys(merged_warnings)),
        **({"step_snapshots": step_snapshots} if step_snapshots else {}),
        **({"verification": verification} if verification else {}),
        "no_trade_disclaimer": not manifest.risk_policy.get("executes_paper_trades", False),
        **({"degraded": True, "degraded_steps": degraded_steps,
            "primary_output_failed": bool(primary.get("primary_output_failed", primary.get("error")
                or (isinstance(primary.get("data"), dict) and primary["data"].get("error")))),
            "error": "; ".join(degradation_errors) or str(primary.get("error") or "workflow degraded")} if degraded else {}),
    }


def _primary_step_payload(
    manifest: WorkflowManifest,
    outputs: dict[str, WorkflowStepResult],
) -> tuple[str, dict[str, Any]]:
    primary_step_ids = {step.id for step in manifest.steps if step.primary_output}
    for result in reversed(list(outputs.values())):
        if result.step_id not in primary_step_ids:
            continue
        output = _output_as_dict(result.output)
        if output and not output.get("skipped"):
            return result.step_id, output
    for result in reversed(list(outputs.values())):
        output = _output_as_dict(result.output)
        if output and not output.get("skipped"):
            return result.step_id, output
    return "", {}

def _output_as_dict(output: Any) -> dict[str, Any]:
    if isinstance(output, dict):
        return dict(output)
    if isinstance(output, str):
        try:
            parsed = json.loads(output)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _step_condition_met(step: WorkflowStep, inputs: dict[str, Any]) -> bool:
    condition = step.when or {}
    input_name = str(condition.get("input_present") or "")
    if input_name:
        value = inputs.get(input_name)
        if value is None:
            return False
        if isinstance(value, str) and not value.strip():
            return False
        if isinstance(value, list | tuple | dict) and not value:
            return False
    return True


def inputs_mode_from_output(output: dict[str, Any]) -> str:
    return str(output.get("mode") or "manual")


def _week_key(value: str) -> str:
    try:
        from datetime import date

        day = date.fromisoformat(value)
    except ValueError:
        return value
    iso = day.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def persist_workflow_step_artifact(
    manifest: WorkflowManifest,
    step: WorkflowStep,
    result: WorkflowStepResult,
    inputs: dict[str, Any],
    context: WorkflowRunContext,
    *,
    data_dir: Path,
) -> Path:
    as_of = str(inputs.get("as_of") or "unknown")
    record = {
        "artifact_id": _hash(
            {
                "workflow_id": manifest.id,
                "run_id": context.run_id,
                "step_id": step.id,
                "output": result.output,
            }
        ),
        "workflow_id": manifest.id,
        "workflow_version": manifest.version,
        "run_id": context.run_id,
        "step_id": step.id,
        "step_type": step.type,
        "uses": step.uses,
        "created_at": _utc_now(),
        "as_of": as_of,
        "schema_version": 2,
        "inputs_hash": context.inputs_hash,
        "source_refs": _source_refs(inputs, result.model_dump()),
        "warnings": list(result.warnings),
        "output": result.output,
    }
    path = data_dir / "workflows" / manifest.id / "steps" / step.id / f"{as_of}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
    check_execution_active()
    with path.open("a", encoding="utf-8") as handle:
        check_execution_active()
        handle.write(line)
    return path


def _load_step(raw: Any, path: Path) -> WorkflowStep:
    if not isinstance(raw, dict):
        raise WorkflowError(f"{path}: workflow step must be object")
    step_id = str(raw.get("id") or "")
    step_type = str(raw.get("type") or "")
    uses = str(raw.get("uses") or "")
    if not step_id:
        raise WorkflowError(f"{path}: workflow step missing id")
    if step_type not in SUPPORTED_STEP_TYPES:
        raise WorkflowError(f"{path}: step {step_id} has unsupported type: {step_type}")
    if not uses:
        raise WorkflowError(f"{path}: step {step_id} missing uses")
    depends_on = raw.get("depends_on") or ()
    if not isinstance(depends_on, list | tuple):
        raise WorkflowError(f"{path}: step {step_id} depends_on must be list")
    with_inputs = raw.get("with") or {}
    if not isinstance(with_inputs, dict):
        raise WorkflowError(f"{path}: step {step_id} with must be object")
    return WorkflowStep(
        id=step_id,
        type=step_type,
        uses=uses,
        depends_on=tuple(str(item) for item in depends_on),
        with_inputs=dict(with_inputs),
        timeout_seconds=_optional_positive_int(raw.get("timeout_seconds"), path, f"step {step_id} timeout_seconds"),
        persist_artifact=bool(raw.get("persist_artifact", False)),
        primary_output=bool(raw.get("primary_output", False)),
        when=dict(raw.get("when") or {}),
    )


def _validate_inputs(manifest: WorkflowManifest, inputs: dict[str, Any]) -> None:
    required = [str(item) for item in manifest.inputs.get("required") or []]
    missing = [item for item in required if item not in inputs]
    if missing:
        raise WorkflowError(f"{manifest.id}: missing workflow inputs: {', '.join(missing)}")


def _optional_positive_int(value: Any, path: Path, field_name: str) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise WorkflowError(f"{path}: {field_name} must be a positive integer") from exc
    if parsed <= 0:
        raise WorkflowError(f"{path}: {field_name} must be a positive integer")
    return parsed


def _validate_dag(workflow_id: str, steps: tuple[WorkflowStep, ...]) -> None:
    ids: set[str] = set()
    for step in steps:
        if step.id in ids:
            raise WorkflowError(f"{workflow_id}: duplicate step id: {step.id}")
        ids.add(step.id)
    for step in steps:
        for dependency in step.depends_on:
            if dependency not in ids:
                raise WorkflowError(f"{workflow_id}: step {step.id} depends on unknown step: {dependency}")
    _topological_steps(steps)


def _topological_steps(steps: tuple[WorkflowStep, ...]) -> list[WorkflowStep]:
    by_id = {step.id: step for step in steps}
    pending = set(by_id)
    resolved: set[str] = set()
    ordered: list[WorkflowStep] = []
    while pending:
        ready = sorted(
            step_id for step_id in pending if set(by_id[step_id].depends_on).issubset(resolved)
        )
        if not ready:
            cycle = ", ".join(sorted(pending))
            raise WorkflowError(f"workflow step cycle detected: {cycle}")
        for step_id in ready:
            pending.remove(step_id)
            resolved.add(step_id)
            ordered.append(by_id[step_id])
    return ordered


def _run_step(
    step: WorkflowStep,
    inputs: dict[str, Any],
    outputs: dict[str, WorkflowStepResult],
    stack: MarketStack,
    config: AppConfig,
    *,
    data_dir: Path,
    trigger: str,
    parent_run_id: str,
    depth: int,
    visited: tuple[str, ...],
    workflow_directory: Path,
    manifest: WorkflowManifest,
    cancel_event: threading.Event | None = None,
    bot_assignment: dict | None = None,
    on_event=None,
    is_cancelled: Callable[[], bool] | None = None,
) -> WorkflowStepResult:
    research_outputs = outputs
    if bot_assignment:
        from dataclasses import replace
        from trade_compass_agent.bots.workflow import research_payload
        research_outputs = {key: replace(result, output=research_payload(result.output))
                            for key, result in outputs.items()}
    if step.type == "specialist":
        specialist_id = _prefixed_id(step.uses, "specialist")
        task = _render_value(step.with_inputs.get("task") or "{inputs}", inputs, research_outputs)
        profile = load_specialist_profiles().get(specialist_id)
        linked_work = {}
        if bot_assignment:
            from trade_compass_agent.bots.workflow import execute_bot_stage
            def record_bot_link(data):
                linked_work.update(data)
                if on_event:
                    on_event('bot.assigned', data)
            bot_result = execute_bot_stage(config, bot_assignment, workflow_run_id=parent_run_id, step_id=step.id,
                                          task=json.dumps({'task': task, 'upstream': bot_assignment.get('upstream', {})}, ensure_ascii=False, default=str), profile=profile,
                                          cancelled=is_cancelled or (cancel_event.is_set if cancel_event else lambda: False),
                                          on_link=record_bot_link)
            raw_output = bot_result.text
        else:
            raw_output = run_specialist(stack, specialist_id, task, config=config,
                                        on_event=lambda event: on_event(event.event, event.data) if on_event else None)
        output = structure_specialist_output(profile, raw_output) if profile is not None else raw_output
        if bot_assignment and isinstance(output, dict):
            output.setdefault('metadata', {}).update(execution_model='bot', bot_id=bot_assignment['bot_id'], bot_work_id=linked_work.get('work_id'))
            if bot_result.verification:
                output['verification'] = bot_result.verification
            if bot_result.degraded:
                output['degraded'] = True
        return WorkflowStepResult(step_id=step.id, type=step.type, uses=step.uses, output=output)
    if step.type == "workflow":
        workflow_id = _prefixed_id(step.uses, "workflow")
        child_inputs = {
            key: _render_typed_value(value, inputs, research_outputs)
            for key, value in step.with_inputs.items()
        }
        if "as_of" not in child_inputs and "as_of" in inputs:
            child_inputs["as_of"] = inputs["as_of"]
        child_assignments = None
        if bot_assignment:
            from trade_compass_agent.bots.workflow import specialist_target
            target = specialist_target(step, workflow_directory)
            if target is None:
                raise WorkflowError('Bot assignment is not supported for this stage')
            child_assignments = {target[0]: {**bot_assignment, 'upstream': {key: result.output for key, result in research_outputs.items() if key in step.depends_on}}}
        child_output = run_workflow_asset_by_id(
            workflow_id,
            child_inputs,
            directory=workflow_directory,
            config=config,
            stack=stack,
            data_dir=data_dir,
            trigger=f"{trigger}:subworkflow:{step.id}",
            run_id=f"{parent_run_id}-{step.id}",
            _depth=depth + 1,
            _visited=visited,
            cancel_event=cancel_event,
            _bot_assignments=child_assignments,
            _parent_cancelled=is_cancelled,
        )
        return WorkflowStepResult(
            step_id=step.id,
            type=step.type,
            uses=step.uses,
            output=child_output,
        )
    if step.type == "tool":
        tool_id = _prefixed_id(step.uses, "tool")
        descriptor = default_tool_policy().resolve(tool_id)
        args = {
            key: _render_typed_value(value, inputs, outputs)
            for key, value in step.with_inputs.items()
        }
        if step.timeout_seconds is not None:
            args.setdefault("step_timeout_seconds", step.timeout_seconds)
        if descriptor.category == "reader":
            output = run_reader_tool(tool_id, **args)
            return WorkflowStepResult(step_id=step.id, type=step.type, uses=step.uses, output=output)
        from dataclasses import asdict
        from trade_compass_agent.ops.job_definition import StepOutput
        from trade_compass_agent.runtime.report_publication import upstream_evidence
        from trade_compass_agent.runtime.tools.operations import workflow_report_evidence, workflow_report_findings
        evidence = [(result.uses.removeprefix("tool:"),
                          result.output if isinstance(result.output, str) else json.dumps(result.output, ensure_ascii=False))
                         for key, result in outputs.items() if key in step.depends_on and result.type == "tool"]
        findings = []
        for key, result in outputs.items():
            if key not in step.depends_on or result.type != "workflow":
                continue
            owned, rejected = upstream_evidence(data_dir, {key: StepOutput("", _output_as_dict(result.output))},
                                                f"{parent_run_id}-{key}", trusted_tree=True)
            evidence.extend(owned)
            findings.extend(asdict(f) for f in rejected)
        token = workflow_report_evidence.set(tuple(evidence))
        finding_token = workflow_report_findings.set(tuple(findings))
        try:
            output = ToolRegistry(stack).execute(tool_id, args)
        finally:
            workflow_report_evidence.reset(token)
            workflow_report_findings.reset(finding_token)
        decoded = _output_as_dict(output) or {}
        data = decoded.get("data") if isinstance(decoded.get("data"), dict) else {}
        warnings = tuple(str(w) for w in [*(decoded.get("warnings") or []), *(data.get("warnings") or [])])
        return WorkflowStepResult(step_id=step.id, type=step.type, uses=step.uses, output=output, warnings=warnings)
    if step.type == "compose":
        return WorkflowStepResult(
            step_id=step.id,
            type=step.type,
            uses=step.uses,
            output={
                "inputs": dict(inputs),
                "steps": {step_id: result.output for step_id, result in outputs.items()},
            },
        )
    if step.type == "evaluate":
        return WorkflowStepResult(
            step_id=step.id,
            type=step.type,
            uses=step.uses,
            output={
                "workflow_id": manifest.id,
                "hooks": list(manifest.evaluation_hooks),
                "status": "pending",
                "evaluated_steps": list(outputs),
            },
            warnings=("evaluation step recorded as pending until post-run evaluator executes",),
        )
    raise WorkflowError(f"unsupported step type: {step.type}")


def _with_metadata(
    manifest: WorkflowManifest,
    inputs: dict[str, Any],
    output: dict[str, Any],
    context: WorkflowRunContext,
) -> dict[str, Any]:
    result = dict(output)
    result["run_id"] = str(result.get("run_id") or context.run_id)
    if isinstance(result.get("verification"), dict) and "steps" in result["verification"]:
        result["verification"] = {**result["verification"], "run_id": context.run_id}
    result.setdefault("artifact_id", _hash({"workflow_id": manifest.id, "run_id": context.run_id, "output": output}))
    result.setdefault("created_at", _utc_now())
    result["schema_version"] = 2
    result.setdefault("inputs_hash", context.inputs_hash)
    result["source_refs"] = list(
        dict.fromkeys(
            [
                *[str(item) for item in result.get("source_refs") or [] if str(item).strip()],
                *_source_refs(inputs, result),
            ]
        )
    )
    result.setdefault("evaluation_status", "pending")
    return result


def _degraded_output(
    manifest: WorkflowManifest,
    inputs: dict[str, Any],
    context: WorkflowRunContext,
    error: str,
    warnings: list[str],
) -> dict[str, Any]:
    from trade_compass_agent.runtime.report_contract import Finding, verification_result
    degraded_warning = f"workflow degraded: {error}"
    merged_warnings = [*warnings, degraded_warning]
    return _with_metadata(
        manifest,
        inputs,
        {
            "workflow_id": manifest.id,
            "workflow_version": manifest.version,
            "as_of": str(inputs.get("as_of") or "unknown"),
            "warnings": merged_warnings,
            "no_trade_disclaimer": not manifest.risk_policy.get("executes_paper_trades", False),
            "degraded": True,
            "error": error,
            "verification": verification_result([Finding("execution", "workflow_failed", error)],
                                                report="unavailable", execution="failed"),
        },
        context,
    )


def _should_degrade(manifest: WorkflowManifest) -> bool:
    policy = manifest.degradation_policy or {}
    return str(policy.get("on_failure") or policy.get("on_partial_data") or "") in {
        "emit_degraded_artifact",
        "emit_with_warnings",
    }


def _source_refs(inputs: dict[str, Any], output: dict[str, Any]) -> list[str]:
    refs: list[str] = []
    refs.extend(_collect_source_refs(inputs))
    refs.extend(_collect_source_refs(output))
    return list(dict.fromkeys(refs))


def _collect_source_refs(value: Any, *, limit: int = 200) -> list[str]:
    refs: list[str] = []

    def visit(item: Any) -> None:
        if len(refs) >= limit:
            return
        if isinstance(item, dict):
            raw = item.get("source_refs")
            if isinstance(raw, str) and raw.strip():
                refs.append(raw)
            elif isinstance(raw, list | tuple):
                refs.extend(str(x) for x in raw if str(x).strip())
            source = item.get("source")
            if isinstance(source, str) and source.strip():
                refs.append(source)
            for nested in item.values():
                visit(nested)
        elif isinstance(item, str):
            try:
                parsed = json.loads(item)
            except json.JSONDecodeError:
                return
            visit(parsed)
        elif isinstance(item, list | tuple):
            for nested in item:
                visit(nested)

    visit(value)
    return refs[:limit]


def _workflow_asset_directory(manifest: WorkflowManifest) -> Path:
    if manifest.path is None:
        return BUILTIN_WORKFLOW_DIR
    return manifest.path.parent.parent


def _persist_run_record(context: WorkflowRunContext, record: dict[str, Any]) -> Path:
    run_dir = context.data_dir / "workflow_runs" / context.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / "run.json"
    path.write_text(
        json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return path


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:24]


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _prefixed_id(value: str, prefix: str) -> str:
    expected = f"{prefix}:"
    if not value.startswith(expected):
        raise WorkflowError(f"expected {expected} reference, got {value!r}")
    return value.removeprefix(expected)


def _render_value(template: Any, inputs: dict[str, Any], outputs: dict[str, WorkflowStepResult]) -> str:
    if not isinstance(template, str):
        return json.dumps(template, ensure_ascii=False, default=str)
    if template == "{inputs}":
        return json.dumps(inputs, ensure_ascii=False, default=str)
    rendered = template
    for key, value in inputs.items():
        rendered = rendered.replace("{" + f"inputs.{key}" + "}", str(value))
    for key, value in outputs.items():
        rendered = rendered.replace("{" + f"steps.{key}.output" + "}", str(value.output))
    return rendered


def _render_typed_value(template: Any, inputs: dict[str, Any], outputs: dict[str, WorkflowStepResult]) -> Any:
    if isinstance(template, dict):
        return {key: _render_typed_value(value, inputs, outputs) for key, value in template.items()}
    if isinstance(template, list):
        return [_render_typed_value(value, inputs, outputs) for value in template]
    if template == "{inputs}":
        return inputs
    if isinstance(template, str) and template.startswith("{inputs.") and template.endswith("}"):
        path = template.removeprefix("{inputs.").removesuffix("}")
        return _resolve_path(inputs, path)
    if isinstance(template, str) and template.startswith("{steps.") and template.endswith(".output}"):
        key = template.removeprefix("{steps.").removesuffix(".output}")
        if key in outputs:
            return outputs[key].output
        return ""
    if isinstance(template, str) and template.startswith("{steps.") and template.endswith("}"):
        path = template.removeprefix("{steps.").removesuffix("}")
        step_id, _, nested = path.partition(".output.")
        if step_id in outputs and nested:
            value = outputs[step_id].output
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    return ""
            return _resolve_path(value, nested)
        return ""
    rendered = _render_value(template, inputs, outputs)
    if isinstance(template, str) and template.startswith("{") and template.endswith("}"):
        try:
            return json.loads(rendered)
        except json.JSONDecodeError:
            return rendered
    return rendered


def _resolve_path(value: Any, path: str) -> Any:
    current = value
    for part in path.split("."):
        if isinstance(current, dict):
            current = current.get(part, "")
        elif isinstance(current, list):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return ""
        else:
            return ""
    return current
