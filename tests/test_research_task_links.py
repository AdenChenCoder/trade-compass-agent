from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from trade_compass_agent.config import AppConfig
from trade_compass_agent.ops.research_tasks import CreateResearchTask, ResearchTaskService
from trade_compass_agent.runtime.tools.research_tasks import research_task_receipts, tool_research_tasks
from trade_compass_agent.web import research_api


def test_task_link_opens_persisted_task_without_starting_checks(tmp_path, monkeypatch):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    monkeypatch.setattr(research_api, "load_app_config", lambda: config)
    app = FastAPI()
    app.include_router(research_api.router, prefix="/api")
    client = TestClient(app)
    url = "/api/research/tasks"
    assert client.get(url).json()["tasks"] == []
    service = ResearchTaskService(config.data_dir / "scheduler.db", config=config)
    for symbol in ("SZ000001", "SH600000"):
        task = service.create(CreateResearchTask(
            request_key=symbol, title=f"研究 {symbol}", original_request="跟踪研究假设",
            spec=dict(symbols=[symbol], hypotheses=[dict(id="a", statement="关注变化", evidence_requirements=["公告"])],
                      schedule=dict(time="13:00", timezone="Asia/Shanghai"),
                      ends_at=datetime.now(timezone.utc) + timedelta(days=7),
                      budget=dict(max_checks=2, max_check_seconds=30)),
        ))["task"]
        task_id = task["id"]
        name = "read_research_tasks"
        result = json.loads(tool_research_tasks(config, name, {"action": "get", "task_id": task_id},
                            actor="agent", user_message="查看研究任务", request_id=str(uuid4())))
        assert result["url"] == f"/research-tasks?task={task_id}"
        assert result["url"] in research_task_receipts(name, result)[0][0]["message"]
        detail = client.get(f"{url}/{task_id}").json()
        assert detail == service.get(task_id)
        assert detail["execution"]["checks_used"] == 0
        assert detail["spec"]["symbols"] == [symbol]
        assert client.post(f"{url}/{task_id}").status_code == 405
    assert client.get(url).json()["total"] == 2
    assert client.get(f"{url}/{uuid4()}").status_code == 404
    assert client.get(f"{url}/invalid").status_code == 422
