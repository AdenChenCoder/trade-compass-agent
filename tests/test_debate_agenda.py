import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from trade_compass_agent.llm.providers import ChatCompletion, LLMExecutionCancelled, ToolCall, llm_request_deadline
from trade_compass_agent.runtime.exceptions import TurnInterruptedError
from trade_compass_agent.runtime.specialists.multi_agent.assets import load_multi_agent_plan_asset
from trade_compass_agent.runtime.specialists.multi_agent.evidence import ResearchEvidence
from trade_compass_agent.runtime.specialists.multi_agent.strategies import debate_team


def debate(client, *, specialist="equity_research", enabled=True, challenge=False):
    plan = load_multi_agent_plan_asset(specialist, "debate_v2")
    plan = replace(plan, stages={**plan.stages, "debate": replace(plan.stages["debate"], enabled=enabled)},
                   defaults={**plan.defaults, "debate_mode": "challenge" if challenge else "independent"})
    variables = {"policy_context": "研究规则", "symbol": "600036", "research_context": "已有依据"}
    registry = ResearchEvidence(SimpleNamespace(schemas=[]), "600036", tuple(plan.agents), ())
    registry.record("technical_analyst", "get_bars", {"symbol": "600036"},
                    json.dumps({"symbol": "600036", "bars": [{"close": 35.87}]}))
    args = dict(state=SimpleNamespace(on_event=None, task="检查订单变化"), symbol="600036", plan_asset=plan,
                context="市场情境", client=client, registry=registry,
                variables=variables, research_brief="已有依据")
    rounds, gap = debate_team._run_debate_stage(**args)
    return rounds, gap, args


@pytest.mark.parametrize("specialist", ["debate", "equity_research"])
@pytest.mark.parametrize("challenge", [True, False])
@pytest.mark.parametrize("questions", [[], ["订单", "库存", " 毛利  YoY ", "毛利 yoy", "回款"]])
def test_chair_agenda_drives_discussion_and_final_judgment(specialist, challenge, questions):
    discussions = []
    chaired = []
    verdicts = []

    def complete(messages, *, tools=None):
        system, prompt = messages[0].content, messages[-1].content
        if "有限议程" in prompt:
            chaired.append((system, prompt, tools))
            body = json.dumps({"questions": questions}, ensure_ascii=False)
            return ChatCompletion(content=f"```json\n{body}\n```" if questions else body)
        if "最终判决" in prompt:
            verdicts.append(prompt)
            return ChatCompletion(content="裁决")
        discussions.append(prompt)
        return ChatCompletion(content=f"答复-{len(discussions)}。")

    rounds, gap, args = debate(SimpleNamespace(complete=complete), specialist=specialist, challenge=challenge)
    assert gap is None and len(chaired) == 1
    system, prompt, tools = chaired[0]
    assert not tools and "研究规则" in system and "stop_loss" not in system
    assert all(text in prompt for text in ("已有依据", "检查订单变化", "35.87", "答复-1。", "答复-2。"))
    expected = ["订单", "库存", "毛利 YoY", "回款"] if questions else []
    assert len(rounds) == len(expected) + 1 and len(discussions) == 2 * len(rounds)
    assert "答复-1。" not in discussions[1]
    for i, question in enumerate(expected, 1):
        first, second = discussions[2 * i:2 * i + 2]
        assert question in first and question in second
        assert (f"答复-{i * 2 + 1}。" in second) == challenge
    debate_team._run_synthesis_stage(**args, debate_record=debate_team._format_debate(rounds))
    assert len(verdicts) == 1
    assert all(q in verdicts[0] for q in expected)
    assert all(f"答复-{i + 1}。" in verdicts[0] for i in range(len(discussions)))


@pytest.mark.parametrize("chair", [
    ChatCompletion(content=""), ChatCompletion(content="{}"), ChatCompletion(content='{"questions":42}'),
    ChatCompletion(content='{"questions":["新问题","  "]}'), ChatCompletion(content='{"questions":[1]}'),
    ChatCompletion(content='{"questions":[], "error":"缺少信息"}'),
    ChatCompletion(content='{"questions":["核对口径"],"questions":[]}'),
    ChatCompletion(content='{"questions":[]}', incomplete_reason="interrupted"),
    ChatCompletion(content='{"questions":[]}', tool_calls=[ToolCall(id="x", name="get_bars", arguments="{}")]),
    RuntimeError("private upstream message"),
])
def test_invalid_chair_response_cannot_mean_consensus(chair):
    def complete(messages, *, tools=None):
        if "有限议程" in messages[-1].content:
            if isinstance(chair, Exception):
                raise chair
            return chair
        return ChatCompletion(content="首轮立场")

    rounds, gap, _ = debate(SimpleNamespace(complete=complete))
    assert len(rounds) == 1 and "议程" in gap and "private" not in gap
    assert "首轮立场" in debate_team._format_debate(rounds)


@pytest.mark.parametrize("interrupt", ["turn", "cancel"])
def test_interrupted_chair_cannot_start_another_round(interrupt):
    calls = []
    cancelled = False

    def complete(messages, *, tools=None):
        nonlocal cancelled
        calls.append(messages[-1].content)
        if "有限议程" in calls[-1]:
            if interrupt == "turn":
                raise TurnInterruptedError("stop")
            cancelled = True
            return ChatCompletion(content='{"questions":["后续问题"]}')
        return ChatCompletion(content="立场")

    with llm_request_deadline(None, is_cancelled=lambda: cancelled):
        with pytest.raises(TurnInterruptedError if interrupt == "turn" else LLMExecutionCancelled):
            debate(SimpleNamespace(complete=complete))
    assert len(calls) == 3


def test_disabled_debate_does_not_request_an_agenda():
    rounds, gap, _ = debate(None, enabled=False)
    assert not rounds and gap is None
