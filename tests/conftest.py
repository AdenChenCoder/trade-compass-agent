from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_LLM_API_KEY_ENV_VARS = (
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENROUTER_API_KEY",
)
_MISSING = object()
_ORIGINAL_LLM_API_KEYS: dict[str, str | object] = {}


@pytest.fixture()
def legacy_analyst_plan(monkeypatch):
    """Exercise v3 free-text consumer compatibility, separately from v4 contracts."""
    from dataclasses import replace
    from trade_compass_agent.evaluation import agent_research
    from trade_compass_agent.runtime.specialists.multi_agent.assets import load_multi_agent_plan_asset
    from trade_compass_agent.runtime.specialists.multi_agent.strategies import debate_team

    def load(*args, **kwargs):
        plan = load_multi_agent_plan_asset(*args, **kwargs)
        return replace(plan, version=3, defaults={k: v for k, v in plan.defaults.items() if k != "analyst_contract"})

    monkeypatch.setattr(debate_team, "load_multi_agent_plan_asset", load)
    monkeypatch.setattr(agent_research, "load_multi_agent_plan_asset", load)


@pytest.fixture(autouse=True)
def _isolate_native_tokenizer(monkeypatch):
    """Unit tests must not depend on the developer's running local model."""
    monkeypatch.setattr("trade_compass_agent.llm.providers._measure_lmstudio_context", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _isolate_native_user_config(tmp_path, monkeypatch):
    """Native subprocess tests must not use the developer's credentials/config."""
    monkeypatch.setattr("trade_compass_agent.llm.native_runtime.host_codex_home", lambda: tmp_path / "codex-user")


def pytest_sessionstart(session: pytest.Session) -> None:
    """Keep the test process offline unless a test injects an explicit fake key."""
    del session
    for key in _LLM_API_KEY_ENV_VARS:
        _ORIGINAL_LLM_API_KEYS[key] = os.environ.get(key, _MISSING)
        os.environ[key] = ""


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    del session, exitstatus
    for key, value in _ORIGINAL_LLM_API_KEYS.items():
        if value is _MISSING:
            os.environ.pop(key, None)
        else:
            os.environ[key] = str(value)


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("TRADE_COMPASS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TRADE_COMPASS_MEMORY_DIR", str(tmp_path / "memory"))
    monkeypatch.setenv("TRADE_COMPASS_DATA_PROVIDER", "sample")
    from trade_compass_agent.web.app import app

    return TestClient(app)


@pytest.fixture()
def structured_report_model(monkeypatch):
    """Mock only the report model; keep real binding, validation and persistence.

    Transport/history tests own their business model transcript and opt into
    this separate protocol double. Publication failure tests use their own.
    """
    from trade_compass_agent.llm.providers import ChatMessage
    from trade_compass_agent.runtime import report_publication
    from report_contract_helpers import report_reply
    publish = report_publication.publish_report
    def model(system, user):
        reply = report_reply([ChatMessage(role="system", content=system), ChatMessage(role="user", content=user)])
        assert reply is not None
        return reply.content
    def run(**kwargs):
        return publish(**{**kwargs, "call": model})
    monkeypatch.setattr(report_publication, "publish_report", run)


@pytest.fixture()
def structured_http_report(monkeypatch):
    """Exercise the strict report protocol through the full HTTP transport."""
    from functools import partial
    from trade_compass_agent.web import agent_api

    monkeypatch.setattr(agent_api, "AgentLoop", partial(agent_api.AgentLoop, verify_report_grounding=True))
