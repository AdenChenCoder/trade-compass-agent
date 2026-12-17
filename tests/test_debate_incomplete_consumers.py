from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from bot_contract_helpers import report_reply
from trade_compass_agent.config import AppConfig, LLMConfig
from trade_compass_agent.llm.native import NativeAgentClient
from trade_compass_agent.llm.providers import ChatCompletion, ToolCall
from trade_compass_agent.runtime import loop as loop_module
from trade_compass_agent.runtime.loop import AgentLoop
from trade_compass_agent.runtime.market_stack import MarketStack
from trade_compass_agent.runtime.specialists.asset_runner import run_asset_specialist
from trade_compass_agent.runtime.specialists.assets import load_specialist_profiles
from trade_compass_agent.runtime.specialists.multi_agent.strategies import debate_team
from trade_compass_agent.runtime.tools.dispatch import tool_dispatch_specialists


# The evidence-v1 analyst plan has its own structured-consumer regressions.
pytestmark = pytest.mark.usefixtures("legacy_analyst_plan")


@pytest.mark.parametrize("consumer", ["asset", "dispatch", "agent"])
@pytest.mark.parametrize("failure", [None, "budget", "provider", "agenda"])
def test_debate_incomplete_research_reaches_consumer(tmp_path, monkeypatch, consumer, failure):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="codex", model=""))
    stack = MarketStack.from_config(config)
    incomplete = failure is not None
    reason = "技术研究未完成：已达到工具预算。" if failure != "provider" else "专家任务未完成：模型额度不足。"
    if failure == "agenda":
        reason = "主持人未提交有效的争点议程，已保留首轮观点。"
    available = "已保留技术研究中取得的日线信息。"
    stages = []

    def stage(**kwargs):
        agent = kwargs["agent"].id
        stages.append(agent)
        if agent == "technical_analyst":
            registry = kwargs["registry"]
            arguments = {"symbol": registry.symbol, "timeframe": "1d"}
            registry.record(agent, "get_bars", arguments, json.dumps({
                **arguments, "bars": [{"timestamp": "2026-10-23T15:00:00", "close": 91.73}],
                "_meta": {"retrieved_at": "2026-10-23T08:00:00+00:00", "timezone": "Asia/Shanghai"},
            }))
            if failure == "provider":
                return json.dumps({"error": "模型额度不足。", "report_markdown": available}, ensure_ascii=False)
            if failure == "budget":
                return json.dumps({"error": reason, "incomplete_reason": reason,
                                   "report_markdown": available, "warnings": [reason]}, ensure_ascii=False)
            return available
        if agent == "pm_judge":
            return '{"status":"completed","rating":"hold","confidence":0.6,"reasoning":"证据均衡。"}'
        return f"{agent} 的可用研究内容。"

    monkeypatch.setattr(debate_team, "_run_agent", stage)
    def complete(messages, **kwargs):
        if "有限议程" in messages[-1].content:
            agenda = '{"questions":["收盘依据是否充分？"]}'
            if failure == "agenda":
                agenda = '{"questions":["待核实"], "questions":[]}'
            return ChatCompletion(content=agenda)
        return report_reply(messages, metrics={"close"})

    monkeypatch.setattr(debate_team, "_chat_client", lambda *a, **kw: SimpleNamespace(complete=complete))
    monkeypatch.setattr(debate_team, "build_research_context", lambda stack: "隔离市场证据")
    monkeypatch.setattr(debate_team, "build_situation_summary", lambda stack, *, research_context: "隔离账户情境")
    events = []
    if consumer == "asset":
        # Two symbols prove that report concatenation does not discard status.
        output = run_asset_specialist(stack, load_specialist_profiles()["debate"],
                                      "分析 600519, 000858", config=config, on_event=events.append)
    elif consumer == "dispatch":
        dispatched = json.loads(tool_dispatch_specialists(stack,
            [{"specialist": "debate", "task": "分析600519"}], config=config, on_event=events.append))
        output = dispatched["results"][0]["output"]
        assert [e.data["status"] for e in events if e.event == "specialist_done"] == ["error" if incomplete else "ok"]
    else:
        reviews = []

        class MainClient(NativeAgentClient):
            def __init__(self):
                self.name, self.model = "codex", ""

            def run_agent(self, messages, *, tools, execute_tool, **kwargs):
                if tools:
                    execute_tool(ToolCall(id="debate-call", name="dispatch_specialists",
                        arguments=json.dumps({"tasks": [{"specialist": "debate", "task": "分析600519"}]})))
                elif answer := report_reply(messages, metrics={"close"}):
                    return answer
                # The application must retain the child status even if the main
                # model does not repeat the incomplete warning itself.
                return ChatCompletion(content="以下为已取得的研究内容。")

        monkeypatch.setattr(loop_module, "create_chat_client", lambda cfg: MainClient())
        monkeypatch.setattr(AgentLoop, "_maybe_background_review", lambda *a, **kw: reviews.append(kw))
        response = AgentLoop.from_config(config, on_event=events.append).run_turn("请安排专家研究600519")
        assert response.degraded is incomplete
        assert bool(reviews) is not incomplete
        if incomplete:
            assert reason in response.summary and reason in response.warnings
        assert events[-1].event == "done" and events[-1].data["degraded"] is incomplete
        return

    assert "pm_judge" in stages  # Later synthesis cannot erase earlier gaps.
    expected_rounds = (1 if failure == "agenda" else 2) * (2 if consumer == "asset" else 1)
    assert stages.count("bull_debater") == stages.count("bear_debater") == expected_rounds
    if incomplete:
        payload = json.loads(output)
        if failure == "agenda":
            assert all(d["rating"] is None for d in payload["decisions"])
            artifacts = list((config.data_dir / "report_artifacts").glob("*.json"))
            assert len(artifacts) == len(payload["decisions"])
            for path in artifacts:
                saved = json.loads(path.read_text())
                assert saved["research_decision"] is None and saved["verification"]["status"] == "incomplete"
        assert payload["incomplete_reason"] == payload["error"]
        assert reason in payload["warnings"]
        assert "91.73" in payload["report_markdown"]
        assert reason in payload["report_markdown"]
        assert '"report_markdown"' not in payload["report_markdown"]
        if consumer == "asset":
            assert "# 600519" in payload["report_markdown"] and "# 000858" in payload["report_markdown"]
    else:
        payload = json.loads(output)
        assert payload["status"] == "completed"
        assert all(decision["rating"] == "hold" for decision in payload["decisions"])
        assert "91.73" in payload["report_markdown"] and reason not in payload["report_markdown"]


@pytest.fixture
def legacy_analyst_plan(monkeypatch):
    """Exercise v3 free-text consumer compatibility, separately from v4 contracts."""
    from dataclasses import replace
    from trade_compass_agent.runtime.specialists.multi_agent.assets import load_multi_agent_plan_asset
    from trade_compass_agent.runtime.specialists.multi_agent.strategies import debate_team

    def load(*args, **kwargs):
        plan = load_multi_agent_plan_asset(*args, **kwargs)
        return replace(plan, version=3, defaults={k: v for k, v in plan.defaults.items() if k != "analyst_contract"})

    monkeypatch.setattr(debate_team, "load_multi_agent_plan_asset", load)
