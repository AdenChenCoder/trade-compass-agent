"""Bounded workflow execution; only ResearchChecks may publish its result."""
from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from trade_compass_agent.ops.agent_session import ScheduledAgentSession
from trade_compass_agent.ops.research_evidence import READ_TOOLS, ResearchReport, read_receipts, validate_report


def run_research_agent(config, check, *, timeout):
    from trade_compass_agent.config import PACKAGE_ROOT, PROJECT_ROOT, is_source_checkout
    from trade_compass_agent.ops.research_tasks import ResearchTaskService
    # Neither an internal tool name nor caller-supplied paths grant execution ownership.
    service = ResearchTaskService(config.data_dir / "scheduler.db", config=config)
    check = service.checks.execution_input(check)
    root = PROJECT_ROOT / ".trade-compass" / "skills" if is_source_checkout() else PACKAGE_ROOT / "builtin_skills"
    instructions = (root / "research-tracking" / "SKILL.md").read_text(encoding="utf-8")
    spec = json.loads(check["spec_json"])
    day = datetime.fromisoformat(check["started_at"]).astimezone(ZoneInfo(spec["schedule"]["timezone"])).date()
    config = replace(config, allow_external_llm_memory=False,
                     agent=replace(config.agent, learning_enabled=False),
                     scheduler=replace(config.scheduler, timezone=spec["schedule"]["timezone"]))

    def output_issues(text):
        # Feed format/reference defects into the existing bounded correction
        # stage, which has no tools. Missing real-world evidence is not repaired.
        try:
            result = validate_report(text, read_receipts(config, check["session_id"]), spec, day,
                                     baseline=check.get("baseline"))
        except ValueError as exc:
            return ["研究结果须完整符合所给 JSON schema，每个标的与假设仅一项；只修正格式，不添加未取得的事实。" + str(exc)[:500]]
        if any("引用未匹配本轮有日期的来源回执。" in a["gaps"] for a in result["assessments"]):
            return ["研究引用的 pointer、value、observed_on 须匹配本轮回执中的同一条观测；例如 /bars/0/close 或 /bars/0/source，"
                    "不能引用 /provider 或 /_meta 代替观测字段。更正有实际回执的引用；没有证据则移除该引用并保留 unresolved 与缺口。"]
        return []

    session = ScheduledAgentSession(config, job_id=f"research:{check['task_id']}", run_date=day,
        run_id=check["run_id"], session_id=check["session_id"], tool_whitelist=READ_TOOLS,
        memory_actor="research", verify_report_grounding=True, allowed_symbols=frozenset(spec["symbols"]),
        structured_output=True, output_issues=output_issues)
    prompt = (instructions + "\n本轮研究要求：\n" + json.dumps(spec, ensure_ascii=False)
              + "\n历史基线（不是本轮证据）：\n" + json.dumps(check.get("baseline"), ensure_ascii=False)
              + "\n最终输出必须是以下 schema 的纯 JSON（不得使用 Markdown 围栏）：\n"
              + json.dumps(ResearchReport.model_json_schema(), ensure_ascii=False))
    text = session.run(prompt, timeout=timeout)
    receipts = read_receipts(config, check["session_id"])
    return {"research_result": validate_report(text, receipts, spec, day,
                baseline=check.get("baseline"), degraded=session.degraded), "receipts": receipts}


class ResearchTaskExecutor:
    def __init__(self, service, *, is_stopped=lambda: False):
        self.service = service
        self.config = service.config
        self.is_stopped = is_stopped

    def execute(self, check):
        from trade_compass_agent.data.network import run_with_timeout
        from trade_compass_agent.llm.providers import LLMExecutionCancelled, llm_request_deadline
        from trade_compass_agent.runtime.workflows import run_workflow_asset_by_id

        if self.is_stopped() or not self.service.checks.valid(check):
            return self.service.checks.finish(check, error="Research check stopped before execution", reason="interrupted")
        cancelled = threading.Event()
        last_renewed = 0.0
        budget = max(0.001, check["deadline"] - self.service._now().timestamp())
        deadline = time.monotonic() + budget

        def stopped():
            nonlocal last_renewed
            if cancelled.is_set() or self.is_stopped() or time.monotonic() >= deadline:
                cancelled.set()
            elif time.monotonic() - last_renewed >= 1:
                last_renewed = time.monotonic()
                if not self.service.checks.valid(check, renew=True):
                    cancelled.set()
            return cancelled.is_set()

        def work():
            with llm_request_deadline(deadline, is_cancelled=stopped):
                return run_workflow_asset_by_id("research_tracking",
                    inputs={"as_of": check["scheduled_for"][:10], "run_id": check["run_id"], "check": check},
                    config=self.config, data_dir=self.config.data_dir, persist=False,
                    trigger=check["trigger_kind"], run_id=check["run_id"], cancel_event=cancelled)

        try:
            output = run_with_timeout(work, budget, "Research check deadline", is_cancelled=stopped, on_timeout=cancelled.set)
            if stopped():
                raise TimeoutError("Research check stopped before publication")
            data = output.get("data", {})
            if output.get("degraded") or "research_result" not in data:
                raise ValueError(output.get("error") or data.get("error") or "Research workflow did not produce a complete validated result")
            return self.service.checks.finish(check, result=data["research_result"], receipts=data["receipts"])
        except (Exception, LLMExecutionCancelled) as exc:
            reason = "timed_out" if time.monotonic() >= deadline else "interrupted" if cancelled.is_set() else "execution_error"
            return self.service.checks.finish(check, receipts=read_receipts(self.config, check["session_id"]),
                                              error=f"{type(exc).__name__}: {exc}", reason=reason)
        finally:
            cancelled.set()
