from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from trade_compass_agent.llm.providers import ChatCompletion, ToolCall


def test_remote_agent_turn_without_api_key_returns_503(client: TestClient, tmp_path, monkeypatch) -> None:
    from trade_compass_agent.config import invalidate_config_cache

    config = tmp_path / "remote.yaml"
    config.write_text("llm:\n  provider: openai\n  model: gpt-4o-mini\n  api_key_env: OPENAI_API_KEY\n")
    monkeypatch.setenv("TRADE_COMPASS_CONFIG", str(config))
    invalidate_config_cache()
    response = client.post(
        "/api/agent/turn",
        json={"message": "今天大盘怎么样"},
    )
    assert response.status_code == 503
    body = response.json()
    detail = body.get("detail", "")
    assert (
        "DEEPSEEK_API_KEY" in detail
        or "OPENAI_API_KEY" in detail
        or "llm.provider" in detail.lower()
        or "LLM" in detail
    )


def test_agent_skills_lists_bundled_skills(client: TestClient) -> None:
    response = client.get("/api/agent/skills")
    assert response.status_code == 200
    names = {item["name"] for item in response.json()["skills"]}
    assert {"intraday-tech", "investment-masters"} <= names


def test_agent_skill_references_follow_the_runtime_catalog(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trade_compass_agent.memory.skill_store import SkillStore
    from trade_compass_agent.runtime.tools.skills import tool_load_skill

    config_path = tmp_path / "agent_skills.yaml"
    config_path.write_text("enabled_skills: [intraday-tech]\n", encoding="utf-8")
    monkeypatch.setattr("trade_compass_agent.runtime.skills.AGENT_SKILLS_CONFIG_PATH", config_path)
    memory_dir = tmp_path / "memory"
    name = "learned.review-v2"
    store = SkillStore(memory_dir / "skills")
    assert store.create(
        name,
        "---\ndescription: Learned review checklist\n---\n\n## Steps\n1. Check inputs.\n2. Record the review.\n",
        created_by="agent",
    )["ok"]
    store.mark_stale(name)
    other_store = SkillStore(tmp_path / "other-memory" / "skills")
    assert other_store.create(
        "other-review",
        "---\ndescription: Another project's review\n---\n\n## Steps\n1. Check inputs.\n",
    )["ok"]

    settings = client.get("/api/agent/skills")
    assert settings.status_code == 200
    assert [item["name"] for item in settings.json()["skills"]] == ["intraday-tech"]

    response = client.get("/api/agent/skills?purpose=reference")
    assert response.status_code == 200
    candidates = {item["name"]: item for item in response.json()["skills"]}
    assert candidates.keys() == {"intraday-tech", name}
    assert candidates[name]["source"] == "memory_vault"
    assert candidates[name]["description"] == "Learned review checklist"
    assert candidates[name]["path"] is None
    assert "Record the review" in tool_load_skill(memory_dir=memory_dir, name=name)

    assert SkillStore(memory_dir / "skills").archive(name)["ok"]
    reopened = TestClient(client.app)
    archived = reopened.get("/api/agent/skills?purpose=reference")
    assert archived.status_code == 200
    assert [item["name"] for item in archived.json()["skills"]] == ["intraday-tech"]
    assert json.loads(tool_load_skill(memory_dir=memory_dir, name=name))["disposition"] == "archived"


def test_agent_commands_uses_canonical_catalog(client: TestClient) -> None:
    response = client.get("/api/agent/commands")

    assert response.status_code == 200
    commands = {item["command"]: item for item in response.json()["commands"]}
    assert "trade-compass data check" in commands
    assert ["data-check"] in commands["trade-compass data check"]["aliases"]
    assert commands["trade-compass service verify"]["supports_json"] is True


def _collect_sse_event_names(client: TestClient, session_id: str) -> list[str]:
    names: list[str] = []
    deadline = time.monotonic() + 5.0
    with client.stream("GET", f"/api/agent/stream?session_id={session_id}") as response:
        assert response.status_code == 200
        event_name = "message"
        for raw in response.iter_lines():
            if time.monotonic() > deadline:
                break
            if raw.startswith("event:"):
                event_name = raw.split(":", 1)[1].strip()
                continue
            if raw == "" and event_name:
                names.append(event_name)
                if event_name in {"done", "error", "interrupted"}:
                    break
                event_name = "message"
    return names


def test_load_skill_emits_skill_loaded_sse(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call_count = {"n": 0}

    class SkillThenReplyClient:
        name = "mock"

        def stream_complete(self, messages, *, tools=None, on_delta=None, is_cancelled=None):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return ChatCompletion(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="call_skill",
                            name="load_skill",
                            arguments=json.dumps({"name": "intraday-tech"}),
                        )
                    ],
                    model="mock",
                    provider="mock",
                )
            text = "skill loaded reply"
            if on_delta:
                on_delta(text)
            return ChatCompletion(content=text, model="mock", provider="mock")

    monkeypatch.setattr(
        "trade_compass_agent.runtime.loop.create_chat_client",
        lambda config: SkillThenReplyClient(),
    )

    created = client.post("/api/agent/sessions")
    session_id = created.json()["session_id"]

    collected: list[str] = []

    def consume() -> None:
        collected.extend(_collect_sse_event_names(client, session_id))

    thread = threading.Thread(target=consume, daemon=True)
    thread.start()
    time.sleep(0.05)

    turn = client.post(
        "/api/agent/turn",
        json={"message": "load intraday-tech skill", "session_id": session_id},
    )
    thread.join(timeout=5)

    assert turn.status_code == 200
    assert "skill_loaded" in collected


def test_connection_change_reaches_next_turn_with_same_data_root(client, tmp_path, monkeypatch):
    from trade_compass_agent.config import invalidate_config_cache
    from trade_compass_agent.runtime import loop
    from trade_compass_agent.web import agent_api

    path = tmp_path / "connection.yaml"
    path.write_text("llm:\n  provider: lmstudio\n  model: qwen3.5-35b-a3b\n")
    monkeypatch.setenv("TRADE_COMPASS_CONFIG", str(path))
    invalidate_config_cache()
    monkeypatch.setattr(agent_api, "_cached_stack", None)
    monkeypatch.setattr(agent_api, "_cached_config", None)
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_kwargs: None)

    class Client:
        name = "lmstudio"

        def __init__(self, config):
            self.model = config.llm.model

        def stream_complete(self, messages, **kwargs):
            return ChatCompletion(content=self.model, model=self.model, provider=self.name)

        complete = stream_complete

    monkeypatch.setattr(loop, "create_chat_client", Client)
    first = client.post("/api/agent/turn", json={"message": "报告当前模型"})
    assert first.status_code == 200 and first.json()["summary"] == "qwen3.5-35b-a3b"
    changed = client.patch("/api/agent/connection", json={"provider": "lmstudio", "model": "qwen3.8-27b"})
    assert changed.status_code == 200 and changed.json()["model"] == "qwen3.8-27b"
    second = client.post("/api/agent/turn", json={"message": "报告当前模型"})
    assert second.status_code == 200 and second.json()["summary"] == "qwen3.8-27b"
