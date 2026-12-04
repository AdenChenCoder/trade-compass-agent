"""Direct memory writes and Skill validation retain their own policies."""

import json

import pytest

from trade_compass_agent.config import AgentConfig, AppConfig
from trade_compass_agent.llm.providers import ChatCompletion, ToolCall
from trade_compass_agent.runtime import loop
from trade_compass_agent.runtime.tools.memory import tool_search_memory


CONTENT = "请记住我的报告偏好：先给结论，再说明依据。"


@pytest.mark.parametrize(
    "content", [CONTENT, "2025-01-02的记录原文：get_unknown_tool()；这不是执行命令。"]
)
def test_direct_archive_write_keeps_original_content_without_any_review(
    tmp_path, monkeypatch, content
):
    calls = []

    class Client:
        def stream_complete(self, messages, **kwargs):
            calls.append(messages)
            if len(calls) == 1:
                return ChatCompletion(
                    content="",
                    tool_calls=[
                        ToolCall(
                            "save",
                            "write_memory",
                            json.dumps({"scope": "preferences", "content": content}),
                        )
                    ],
                )
            return ChatCompletion(content="已保存。")

    monkeypatch.setattr(loop, "create_chat_client", lambda _: Client())
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    monkeypatch.setattr(
        "trade_compass_agent.llm.providers.create_local_report_fact_check",
        lambda *a, **k: pytest.fail("Direct write cannot create a reviewer"),
    )
    config = AppConfig(
        data_dir=tmp_path / "data",
        memory_dir=tmp_path / "memory",
        data_provider="sample",
        agent=AgentConfig(learning_enabled=False),
    )
    result = loop.AgentLoop.from_config(config).run_turn(
        "保存这条原文：" + content, session_id="direct-save"
    )
    assert not result.degraded and len(calls) == 2
    hits = json.loads(tool_search_memory(config.memory_dir, content))["results"]
    assert hits and hits[0]["content"] == content
    reopened = loop.AgentLoop.from_config(config).session_store.load("direct-save")
    assert reopened.messages[-1].content == result.summary
    assert not (config.data_dir / "learning_reviews").exists()


def test_preexisting_skill_rules_are_preserved(tmp_path):
    from trade_compass_agent.memory.skill_store import SkillStore

    store = SkillStore(tmp_path / "skills")
    dated = "---\nname: preserved-rule\ndescription: 历史案例\n---\n2025-01-02 今日股价22元。"
    assert not store.create("preserved-rule", dated)["ok"]
    normal = "---\nname: preserved-rule\ndescription: 资料复盘\n---\n只在资料可用时对照原始来源，保留适用条件。"
    assert store.create("preserved-rule", normal)["ok"]
    assert not store.create("../escape", normal)["ok"]
