"""Controlled, read-only comparisons on a fixed, time-bounded evidence packet.

This measures research outputs, not trading returns. It cannot certify that an
imported source really was available historically or remove model training leakage.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, replace
from datetime import datetime, time as day_time
import hashlib
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import threading
import time
from typing import Callable
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from trade_compass_agent.config import AppConfig, load_app_config
from trade_compass_agent.llm.native import NativeAgentClient
from trade_compass_agent.llm.providers import check_execution_active, create_chat_client, llm_request_deadline
from trade_compass_agent.runtime.specialists.multi_agent.assets import load_multi_agent_plan_asset
from trade_compass_agent.runtime.specialists.multi_agent import decision
from trade_compass_agent.runtime.specialists.multi_agent import evidence as research_evidence
from trade_compass_agent.runtime import report_metrics
from trade_compass_agent.runtime import pdf_evidence, pdf_metrics
from trade_compass_agent.runtime import report_audit, report_contract, report_coverage, report_publication
from trade_compass_agent.runtime.specialists.multi_agent import assessment
from trade_compass_agent.runtime.specialists.multi_agent.strategies import debate_team
from trade_compass_agent.runtime.specialists.multi_agent.strategies.debate_team import DebateTeamStrategy
from trade_compass_agent.runtime.specialists.multi_agent.types import ResearchInputs, RunState, TeamSpec


VARIANTS = ("single", "analysts", "debate", "challenge")


class FrozenReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1)
    tool: str = Field(min_length=1)
    source: str = Field(min_length=1)
    observed_at: AwareDatetime
    available_at: AwareDatetime
    payload: dict


class ResearchCase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(pattern=r"^\d{6}$")
    as_of: AwareDatetime
    receipts: list[FrozenReceipt] = Field(min_length=1)
    # These are also frozen by the caller, never loaded from today's account.
    portfolio_context: str = ""
    human_rules: str = ""

    @model_validator(mode="after")
    def check_cutoff(self) -> ResearchCase:
        ids = [receipt.id for receipt in self.receipts]
        if len(set(ids)) != len(ids):
            raise ValueError("receipt IDs must be unique")
        for receipt in self.receipts:
            if receipt.observed_at > receipt.available_at or receipt.available_at > self.as_of:
                raise ValueError(f"{receipt.id}: observation/publication exceeds cutoff or is inconsistent")
            _check_payload_dates(receipt.payload, self.as_of)
        return self


def _check_payload_dates(value, cutoff: datetime) -> None:
    """Reject recognizable future observations; unknown prose needs source review."""
    if isinstance(value, list):
        for item in value:
            _check_payload_dates(item, cutoff)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key in {"timestamp", "date", "as_of", "data_as_of", "published_at", "available_at", "observed_at"} and item:
                if not isinstance(item, str):
                    raise ValueError(f"{key}: evidence time must be an ISO string")
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", item):
                    # A date alone cannot certify intraday availability.
                    observed = datetime.combine(datetime.fromisoformat(item).date(), day_time.max,
                                                tzinfo=ZoneInfo("Asia/Shanghai"))
                else:
                    observed = datetime.fromisoformat(item)
                    if observed.tzinfo is None:
                        raise ValueError(f"{key}: evidence timestamps must include a timezone")
                if observed > cutoff:
                    raise ValueError(f"{key}: future evidence is not allowed")
            _check_payload_dates(item, cutoff)


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()


def comparison_plan(variant: str):
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant: {variant}")
    plan = load_multi_agent_plan_asset("equity_research", "debate_v2")
    stages = {key: replace(stage, enabled=(
        key == "synthesis" or key == "research" and variant != "single"
        or key == "debate" and variant in {"debate", "challenge"}
    )) for key, stage in plan.stages.items()}
    return replace(plan, stages=stages,
        agents={key: replace(agent, tools=()) for key, agent in plan.agents.items()},
        defaults={**plan.defaults, "debate_mode": "challenge" if variant == "challenge" else "independent"})


class _NoLiveTools:
    schemas = []

    def execute(self, name, args):
        raise ValueError("Frozen comparisons cannot read live data or mutate state")


class _Meter:
    def __init__(self, client, max_calls: int):
        self.client, self.max_calls = client, max_calls
        self.records: list[dict] = []
        self.lock = threading.Lock()

    def invoke(self, messages, **kwargs):
        check_execution_active()
        with self.lock:
            if len(self.records) >= self.max_calls:
                raise ValueError("comparison model-call budget exhausted")
            record = {"messages": [{"role": m.role, "content": m.content} for m in messages]}
            self.records.append(record)
        started = time.monotonic()
        try:
            method = self.client.run_agent if isinstance(self.client, NativeAgentClient) else self.client.complete
            response = method(messages, **kwargs)
            record.update(output=response.content, model=response.model, provider=response.provider,
                          incomplete_reason=response.incomplete_reason)
            return response
        except Exception as exc:
            record["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            record["elapsed_seconds"] = time.monotonic() - started


class _ApiClient:
    def __init__(self, meter):
        self.meter = meter

    def complete(self, messages, **kwargs):
        return self.meter.invoke(messages, **kwargs)


class _NativeClient(NativeAgentClient):
    def __init__(self, meter):
        self.meter = meter

    def run_agent(self, messages, **kwargs):
        return self.meter.invoke(messages, **kwargs)


def compare_research(
    case: ResearchCase,
    config: AppConfig,
    *,
    client_factory: Callable = create_chat_client,
    variants: tuple[str, ...] = VARIANTS,
    repeats: int = 1,
    max_calls: int = 13,
    timeout_seconds: float = 120,
) -> dict:
    if not 1 <= repeats <= 20 or not 1 <= max_calls <= 100 or not 0 < timeout_seconds <= 3600:
        raise ValueError("comparison limits are out of range")
    plans = {variant: comparison_plan(variant) for variant in variants}
    if not plans:
        raise ValueError("at least one comparison variant is required")
    # Revalidate even when the caller constructed a Pydantic object unchecked.
    case = ResearchCase.model_validate(case.model_dump(mode="json"))
    snapshot = case.model_dump(mode="json")
    evidence = json.dumps({"symbol": case.symbol, "as_of": snapshot["as_of"],
                           "receipts": snapshot["receipts"]}, ensure_ascii=False, sort_keys=True)
    inputs = ResearchInputs(
        research_context=evidence,
        decision_context=evidence + "\n\n## 截止时点的账户情境\n" + (case.portfolio_context or "未提供"),
        policy_context=("仅使用下列封存工具回执，保留来源、观测时间及样本/缺失限制；不补查实时资料。"
                        "这些回执由调用方提供，未经本次运行独立复核。缺失证据不能视为零或中性。"
                        "每项关键事实注明回执 ID。以下人工规则优先于角色意见：\n" + case.human_rules),
        registry=_NoLiveTools(),
        frozen_receipts=tuple({"id": receipt.id, "symbol": case.symbol, "agent": "frozen_input",
                               "origin": "caller_supplied_frozen", "tool": receipt.tool, "arguments": {},
                               "result": json.dumps(receipt.payload, ensure_ascii=False),
                               "observed_at": receipt.observed_at.isoformat(), "available_at": receipt.available_at.isoformat()}
                              for receipt in case.receipts),
    )
    runs = []
    # Never let adapters use production data/memory roots, even when the caller
    # deliberately selects the same model configuration as the live service.
    with TemporaryDirectory(prefix="trade-compass-research-") as isolated:
        for repeat in range(repeats):
            for variant, plan in plans.items():
                root = Path(isolated) / f"{variant}-{repeat}"
                run_config = replace(config, data_dir=root / "data", memory_dir=root / "memory")
                meter = _Meter(None, max_calls)
                started = time.monotonic()
                try:
                    with llm_request_deadline(started + timeout_seconds):
                        meter.client = client_factory(run_config)
                        client = _NativeClient(meter) if isinstance(meter.client, NativeAgentClient) else _ApiClient(meter)
                        state = RunState(team=TeamSpec(id="equity_research", strategy="debate_team", plan=plan.id),
                            task=f"研究 {case.symbol}，只使用截止 {case.as_of.isoformat()} 的封存证据。",
                            stack=None, config=run_config, client=client)
                        result = DebateTeamStrategy().run(state, plan_asset=plan, inputs=inputs)
                    output = json.loads(result.output)
                except Exception as exc:
                    output = {"status": "needs_review", "error": f"{type(exc).__name__}: {exc}", "decisions": []}
                plan_data = asdict(plan)
                plan_data.pop("path")
                runs.append({"variant": variant, "repeat": repeat + 1,
                    "plan_hash": _hash(plan_data), "plan": plan_data, "result": output,
                    "elapsed_seconds": time.monotonic() - started, "model_calls": len(meter.records),
                    "token_usage": None, "factual_accuracy": None, "transcript": meter.records})
    implementation = {Path(module_file).name: Path(module_file).read_text(encoding="utf-8")
                      for module_file in (__file__, debate_team.__file__, decision.__file__,
                                          research_evidence.__file__, report_metrics.__file__,
                                          pdf_evidence.__file__, pdf_metrics.__file__, assessment.__file__,
                                          report_audit.__file__, report_contract.__file__, report_coverage.__file__, report_publication.__file__)}
    return {"schema_version": 1, "evaluation_kind": "frozen_research_comparison",
        "evaluator_version": "frozen-agent-research-v4", "implementation_hash": _hash(implementation),
        "case_hash": _hash(snapshot), "case": snapshot,
        "model_config": {"provider": config.llm.provider, "model": config.llm.model},
        "limits": {"max_calls_per_run": max_calls, "timeout_seconds_per_run": timeout_seconds},
        "runs": runs,
        "limitations": ["No trade execution or return calculation; factual accuracy requires review.",
            "Source publication times are supplied by the caller, not independently certified.",
            "Model knowledge may include future information; forward evaluation remains necessary.",
            "Call limits are equal ceilings, not equal token spend. Token usage is unavailable.",
            "model_calls counts application requests; native agent requests may contain internal model rounds.",
            "Live portfolio risk warnings are excluded; account context is frozen input only."]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", type=Path)
    parser.add_argument("--run-models", action="store_true", help="Run configured models after validating the packet")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--max-calls", type=int, default=13)
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args()
    case = ResearchCase.model_validate_json(args.case.read_text(encoding="utf-8"))
    if not args.run_models:
        print(json.dumps({"case_hash": _hash(case.model_dump(mode="json")),
                          "variants": VARIANTS, "model_calls": 0}, ensure_ascii=False, indent=2))
        return
    if args.output is None or args.output.exists():
        parser.error("--run-models requires a new --output path")
    if not args.output.parent.is_dir():
        parser.error("the output directory must exist before calling models")
    result = compare_research(case, load_app_config(), repeats=args.repeats,
                             max_calls=args.max_calls, timeout_seconds=args.timeout)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(result, output, ensure_ascii=False, indent=2)
    print(str(args.output.resolve()))


if __name__ == "__main__":
    main()
