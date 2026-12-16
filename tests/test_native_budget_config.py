from __future__ import annotations


import pytest
import yaml

from trade_compass_agent.config import LLMConfig, invalidate_config_cache, load_app_config


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    monkeypatch.setenv("TRADE_COMPASS_CONFIG", str(path))
    monkeypatch.setenv("TRADE_COMPASS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TRADE_COMPASS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TRADE_COMPASS_MEMORY_DIR", str(tmp_path / "memory"))
    invalidate_config_cache()
    yield path
    invalidate_config_cache()


@pytest.mark.parametrize("legacy", [None, 1, 3600, "old-setting"])
def test_legacy_agent_limits_are_inactive(config_path, legacy):
    config_path.write_text(yaml.safe_dump({"llm": {"provider": "codex", "agent_timeout": legacy,
                                                  "native_max_tool_calls": legacy},
                                          "agent": {"max_tool_rounds": 30}}))
    config = load_app_config()
    assert config.llm == LLMConfig(provider="codex")
    assert config.agent.max_tool_rounds == 30  # retained only for compatibility


@pytest.mark.parametrize("initial,other", [("codex", "lmstudio"), ("lmstudio", "codex")])
def test_connection_api_preserves_explicit_request_timeout_across_provider_switch(client, config_path, monkeypatch, initial, other):
    monkeypatch.setattr("trade_compass_agent.ops.tick_scheduler.reload_active_scheduler", lambda: None)
    original = {
        "llm": {"provider": initial, "model": "custom", "native_max_tool_calls": 9,
                "agent_timeout": 120, "timeout": 20},
        "agent": {"max_tool_rounds": 4},
    }
    config_path.write_text(yaml.safe_dump(original))

    for provider in (other, initial):
        response = client.patch("/api/agent/connection", json={"provider": provider, "model": "custom"})
        assert response.status_code == 200
        assert response.json()["provider"] == provider
        persisted = yaml.safe_load(config_path.read_text())
        assert persisted["llm"]["native_max_tool_calls"] == 9
        reloaded = load_app_config()
        assert reloaded.llm.timeout == 20
        assert reloaded.agent.max_tool_rounds == 4

    assert yaml.safe_load(config_path.with_suffix(".llm-backup.yaml").read_text()) == original
