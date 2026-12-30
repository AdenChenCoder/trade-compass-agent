"""The recovery service must stay independent of the native research scheduler."""
import asyncio
import sys

from fastapi import FastAPI

from trade_compass_agent.config import AppConfig, LLMConfig
from trade_compass_agent.web import app as web


def test_recovery_lifespan_keeps_ordinary_service_without_resident(tmp_path, monkeypatch):
    cfg = AppConfig(data_dir=tmp_path/"data", memory_dir=tmp_path/"memory",
                    llm=LLMConfig(provider="disabled"), data_provider="sample")
    monkeypatch.setattr(web, "load_app_config", lambda: cfg)
    monkeypatch.setenv("TRADE_COMPASS_NO_SCHEDULER", "true")
    monkeypatch.setenv("TRADE_COMPASS_BOT_RESEARCH_SCHEDULER", "true")
    monkeypatch.setenv("TRADE_COMPASS_NATIVE_DISCOVERY", "{}")
    monkeypatch.setitem(sys.modules, "trade_compass_agent.bots.discovery_resident", None)

    async def start():
        app = FastAPI()
        async with web._lifespan(app):
            supervisor = app.state.bot_supervisor
            async with asyncio.timeout(15):
                while not supervisor.last_tick and not supervisor.error:
                    await asyncio.sleep(0.05)
            assert not supervisor.error
            assert supervisor.status()["running"]
            assert not supervisor.status()["research_automatic"]
            assert supervisor.research_status("desk") == {"stage": "offline"}
        assert not supervisor.status()["running"]

    asyncio.run(start())
