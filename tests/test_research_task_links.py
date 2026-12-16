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


def test_research_notices_link_only_their_own_committed_check(tmp_path, monkeypatch):
    from trade_compass_agent.config import LLMConfig
    from trade_compass_agent.domain import Notification
    from trade_compass_agent.ops.notifications import JsonNotificationStore
    from trade_compass_agent.web import api

    cfg = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory",
                    data_provider="sample", llm=LLMConfig(provider="fixture"))
    monkeypatch.setattr(research_api, "load_app_config", lambda: cfg)
    monkeypatch.setattr(api, "load_app_config", lambda: cfg)
    app = FastAPI()
    app.include_router(research_api.router, prefix="/api")
    app.include_router(api.router)
    client = TestClient(app)
    now = datetime(2030, 6, 3, 2, tzinfo=timezone.utc)
    service = ResearchTaskService(cfg.data_dir / "scheduler.db", config=cfg, clock=lambda: now)
    task = service.create(CreateResearchTask(
        request_key="same-title", title="检查需求", original_request="跟踪研究假设",
        spec=dict(symbols=["SZ000001"], hypotheses=[dict(id="a", statement="需求变化", evidence_requirements=["公告"])],
                  schedule=dict(time="13:00", timezone="Asia/Shanghai"), ends_at=now + timedelta(days=7),
                  budget=dict(max_checks=3, max_check_seconds=30)),
    ))["task"]
    ids = []
    for i in range(3):
        with service._conn() as conn:
            run = service.checks.enqueue(conn, task, trigger="scheduled", key=str(i), scheduled_for=now)
        ids.append(run)
        claim = service.checks.claim()
        assert claim["deadline"] == now.timestamp() + 30
        result = dict(summary="相同摘要", changes=["变化"], assessments=[], gaps=[], outcome="material_change",
                      identities={}, identity_verified=False)
        assert service.checks.finish(claim, result=result, error="private" if i == 2 else "") == (i != 2)
        service.checks.deliver_pending()
    notices = client.get("/api/notifications").json()
    assert notices[0]["message"] == notices[1]["message"]
    assert [n["research_check_id"] for n in notices] == ids
    assert all(n["research_task_id"] == task["id"] for n in notices)
    url = f"/api/research/tasks/{task['id']}/checks/"
    for i, run in enumerate(ids):
        response = client.get(url + run)
        assert response.status_code == 200
        payload = response.json()
        assert payload["run_id"] == run and payload["task_id"] == task["id"]
        assert "receipts" not in payload and "private" not in response.text
        assert (payload["result"] is None) == (i == 2)
        assert client.get(f"/api/research/tasks/{uuid4()}/checks/{run}").status_code == 404
    assert client.get(url + str(uuid4())).status_code == 404
    assert client.get(url + "invalid").status_code == 422
    assert service.get(task["id"])["execution"]["checks_used"] == 3
    JsonNotificationStore(cfg.data_dir / "notifications.jsonl").append(
        Notification(channel="research:" + task["id"], title="旧记录", message="旧消息"), event_id="research-check:bad")
    legacy = client.get("/api/notifications").json()[-1]
    assert legacy["research_task_id"] is None and legacy["research_check_id"] is None
