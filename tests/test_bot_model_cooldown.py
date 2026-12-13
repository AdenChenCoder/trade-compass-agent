from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
from threading import Event
from uuid import uuid4

import httpx
import pytest

from trade_compass_agent.bots import model_recovery, runtime, store
from trade_compass_agent.bots.models import Action, ControlInput, CreateBot, MessageInput
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.config import AppConfig, LLMConfig, load_app_config
from trade_compass_agent.llm import providers
from trade_compass_agent.runtime import loop
from trade_compass_agent.runtime.exceptions import AgentTurnError, ModelRateLimited
from trade_compass_agent.web import bots_api


@pytest.fixture
def cooldown(tmp_path, monkeypatch):
    config = AppConfig(
        data_dir=tmp_path / "data", memory_dir=tmp_path / "memory",
        llm=LLMConfig(provider="openai", model="fixture", api_key_env="TEST_BOT_MODEL_KEY"),
    )
    clock = [datetime.now(timezone.utc)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    service = BotService(config.data_dir, config.memory_dir)
    monkeypatch.setattr(store, "datetime", Clock)
    monkeypatch.setattr(bots_api, "service", lambda: service)
    monkeypatch.setattr(bots_api, "load_app_config", lambda: config)
    return service, config, clock


def submit(service, text):
    bot = service.create(CreateBot(name=text, instructions="直接回应简单问题。", request_id=uuid4().hex))
    service.send(bot["id"], MessageInput(request_id=uuid4().hex, content=text))
    return bot["id"]


def completion(text):
    frame = {"id": "test", "object": "chat.completion.chunk", "model": "fixture", "created": 1,
             "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": "stop"}]}
    return httpx.Response(200, text=f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n",
                          headers={"Content-Type": "text/event-stream"})


def test_bot_model_override_routes_requests_and_cooldowns_without_changing_agent(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text(
        "llm:\n  provider: lmstudio\n  model: local-fixture\n"
        "bot_llm:\n  provider: deepseek\n  model: deepseek-flash\n",
        encoding="utf-8",
    )
    config = replace(load_app_config(path), data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    service = BotService(config.data_dir, config.memory_dir)
    bot = submit(service, "测试独立连接")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-fixture")
    calls = []

    def reply(request):
        calls.append((request.url.host, json.loads(request.content)["model"]))
        return httpx.Response(429, headers={"Retry-After": "120"}, json={"error": {"message": "quota"}})

    monkeypatch.setattr(providers, "_usage_http_client", lambda: httpx.Client(transport=httpx.MockTransport(reply)))
    claim = service.claim("coordinate", config=config)
    runtime.BotExecutor(config, service).execute(claim)
    assert calls == [("api.deepseek.com", "deepseek-flash")]
    reopened = BotService(config.data_dir, config.memory_dir)
    assert reopened.snapshot(bot, config=config)["execution"]["limited_until"]
    assert not reopened.claim("coordinate", config=config)
    inherited = replace(config, bot_llm=None)
    assert inherited.for_bot() is inherited
    assert reopened.snapshot(bot, config=inherited)["execution"]["limited_until"] is None
    assert providers.create_chat_client(config).name == "lmstudio"


def test_model_cooldown_survives_restart_and_does_not_count_as_a_business_failure(cooldown, client, monkeypatch):
    service, config, clock = cooldown
    first = submit(service, "第一条请求")
    second = submit(service, "另一条请求")
    calls = []

    def reply(request):
        content = json.loads(request.content)
        calls.append(content)
        if len(calls) <= 2:
            return httpx.Response(429, headers={"Retry-After": str(120 * len(calls))},
                                  json={"error": {"message": "provider private diagnostics"}})
        return completion('{"kind":"reply"}' if not content.get("tools") else "我已收到。")

    monkeypatch.setattr(providers, "_usage_http_client", lambda: httpx.Client(transport=httpx.MockTransport(reply)))
    monkeypatch.setenv("TEST_BOT_MODEL_KEY", "test-fixture")
    assert loop.create_chat_client is providers.create_chat_client
    admitted = [service.claim("coordinate", config=config), service.claim("coordinate", config=config)]
    assert all(admitted)
    for claim in admitted:
        runtime.BotExecutor(config, service).execute(claim)
    reopened = BotService(config.data_dir, config.memory_dir)
    before = client.get(f"/api/bots/{first}").json()
    during = client.get(f"/api/bots/{second}").json()
    until = datetime.fromisoformat(before["execution"]["limited_until"])
    assert until > clock[0] + timedelta(seconds=230)
    assert during["execution"]["limited_until"] == before["execution"]["limited_until"]
    assert before["execution"]["runs_used"] == during["execution"]["runs_used"] == 0
    assert [m["role"] for m in before["messages"]] == ["user", "assistant"]
    assert [m["role"] for m in during["messages"]] == ["user"]
    assert before["runs"][0]["status"] == "model_limited" and not before["runs"][0]["error"]
    assert not reopened.claim("coordinate", config=config) and not reopened.claim("work", config=config)
    assert len(calls) == 2
    assert "provider private diagnostics" not in str(before)
    other = replace(config, llm=replace(config.llm, model="other"))
    assert reopened.snapshot(first, config=other)["execution"]["limited_until"] is None
    clock[0] = until + timedelta(seconds=1)
    for owner in (first, second):
        claim = reopened.claim("coordinate", config=config)
        original = next(c for c in admitted if c["bot"]["id"] == owner)
        assert claim["event"]["id"] == original["event"]["id"]
        runtime.BotExecutor(config, reopened).execute(claim)
        view = client.get(f"/api/bots/{owner}").json()
        assert view["messages"][-1]["content"] == "我已收到。"
        assert view["execution"]["runs_used"] == 1 and view["execution"]["limited_until"] is None
    assert len(calls) == 6


def test_manual_model_probe_is_tool_free_and_only_recovers_on_success(cooldown, client, monkeypatch):
    service, config, clock = cooldown
    bot = submit(service, "保留并处理这条原消息")
    first = service.claim("coordinate", config=config)
    assert service.defer_model(first, config, ModelRateLimited(clock[0] + timedelta(minutes=3),
                                                               provider=config.llm.provider, model=config.llm.model))
    service.flush_outbox()
    calls = []
    responding = Event()
    deliver = Event()

    def respond(request):
        payload = json.loads(request.content)
        calls.append(payload)
        if len(calls) <= 3:
            assert payload["messages"] == [{"role": "user", "content": "只需回答 OK。"}]
            assert not payload.get("tools")
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "600"}, json={"error": {"message": "private details"}})
        if len(calls) == 2:
            return httpx.Response(503, json={"error": {"message": "private details"}})
        if len(calls) == 3:
            responding.set()
            assert deliver.wait(4)
        if len(calls) == 3:
            return completion("OK")
        return completion("原请求已处理。" if payload.get("tools") else '{"kind":"reply"}')

    monkeypatch.setattr(providers, "_usage_http_client", lambda: httpx.Client(transport=httpx.MockTransport(respond)))
    monkeypatch.setenv("TEST_BOT_MODEL_KEY", "test-fixture")

    def retry(request_id):
        return client.post(f"/api/bots/{bot}/control", json={
            "request_id": request_id, "action": "retry_model", "expected_revision": 1,
        }).json()

    def view():
        return client.get(f"/api/bots/{bot}").json()

    request_id = uuid4().hex
    assert retry(request_id) == {"state": "queued"}
    assert retry(request_id) == retry(uuid4().hex) == {"state": "queued"}
    supervisor = runtime.BotSupervisor(config, automatic=False)
    try:
        for expected in ("limited", "failed", None):
            assert view()["execution"]["model_probe"] == "queued"
            supervisor.tick()
            assert supervisor.model_probe is not None
            if expected is None:
                assert responding.wait(4)
                waiting = view()
                assert waiting["execution"]["model_probe"] == "running"
                assert waiting["execution"]["runs_used"] == 0 and len(waiting["messages"]) == 2
                deliver.set()
            supervisor.model_probe.result(timeout=5)
            saved = view()
            assert saved["execution"]["model_probe"] == expected
            assert saved["execution"]["runs_used"] == 0 and len(saved["messages"]) == 2
            if expected:
                assert datetime.fromisoformat(saved["execution"]["limited_until"]) > clock[0] + timedelta(minutes=9)
                assert not supervisor.service.claim("coordinate", config=config)
                assert retry(uuid4().hex) == {"state": "queued"}
        supervisor.tick()
        business, = supervisor.active.values()
        assert business[1]["event"]["id"] == first["event"]["id"]
        business[0].result(timeout=5)
        assert view()["messages"][-1]["content"] == "原请求已处理。"
        assert retry(request_id) == {"state": "queued"}
        assert retry(uuid4().hex) == {"state": "idle"}
        assert "private details" not in str(view()) and len(calls) == 5
    finally:
        supervisor.stop()


def test_probe_lease_and_new_limits_fence_late_results(cooldown):
    service, config, clock = cooldown
    bot = submit(service, "测试旧租约")
    other_bot = submit(service, "测试后到限额")
    first = service.claim("coordinate", config=config)
    in_flight = service.claim("coordinate", config=config)
    limit = ModelRateLimited(clock[0] + timedelta(minutes=4), provider=config.llm.provider, model=config.llm.model)
    assert service.defer_model(first, config, limit)

    def request(bot_id):
        return service.control(bot_id, ControlInput(action="retry_model", request_id=uuid4().hex,
                                                   expected_revision=service.get(bot_id)["revision"]), config=config)

    assert request(bot) == {"state": "queued"}
    abandoned = model_recovery.claim(service, config)
    assert request(other_bot) == {"state": "running"}
    assert not model_recovery.claim(service, config)
    assert service.defer_model(in_flight, config, limit)
    model_recovery.finish(service, abandoned, "recovered")
    assert service.snapshot(bot, config=config)["execution"]["model_probe"] == "interrupted"
    assert request(other_bot) == {"state": "queued"}
    crashed = model_recovery.claim(service, config)
    clock[0] += timedelta(seconds=36)
    reopened = BotService(config.data_dir, config.memory_dir)
    assert reopened.snapshot(bot, config=config)["execution"]["model_probe"] == "interrupted"
    assert not model_recovery.claim(reopened, config)
    assert request(bot) == {"state": "queued"}
    replacement = model_recovery.claim(reopened, config)
    model_recovery.finish(reopened, crashed, "recovered")
    assert reopened.snapshot(bot, config=config)["execution"]["model_probe"] == "running"
    service.control(bot, ControlInput(request_id=uuid4().hex, expected_revision=1, action="pause_all"))
    model_recovery.finish(reopened, replacement, "recovered")
    assert reopened.snapshot(bot, config=config)["execution"]["model_probe"] == "interrupted"
    assert not reopened.claim("coordinate", config=config)


def test_completed_operation_is_not_replayed_when_a_model_window_ends(cooldown, client):
    service, config, clock = cooldown
    bot = submit(service, "测试工作")
    coordinator = service.claim("coordinate", config=config)
    service.finish(coordinator, Action(kind="start_work", title="测试工作", objective="测试工作"))
    worker = service.claim("work", config=config)
    operation = uuid4().hex
    with service.connect(write=True) as db:
        db.execute(
            "INSERT INTO bot_operations VALUES(?,?,?,?,?,?,?)",
            (operation, worker["run_id"], "bot_trade_lab", "trade-receipt", "completed", "{}", clock[0].isoformat()),
        )
    until = clock[0] + timedelta(minutes=4)
    limited = ModelRateLimited(until, provider=config.llm.provider, model=config.llm.model)
    assert service.defer_model(worker, config, limited)
    clock[0] = until + timedelta(seconds=1)
    reopened = BotService(config.data_dir, config.memory_dir)
    assert reopened.claim("work", config=config) is None
    view = client.get(f"/api/bots/{bot}").json()
    assert view["work"][0]["state"] == "paused" and "已有操作记录" in view["work"][0]["outcome"]
    with reopened.connect() as db:
        assert db.execute("SELECT state FROM bot_operations WHERE id=?", (operation,)).fetchone()[0] == "completed"


@pytest.mark.parametrize(("suspend", "activate"), [("pause_all", "resume_all"), ("archive", "restore")])
@pytest.mark.parametrize(("tool", "operation_state"), [("bot_trade_lab", "completed"), ("bot_run_experiment", "unknown")])
def test_bulk_restore_keeps_model_wait_requiring_operation_review(
    cooldown, client, monkeypatch, suspend, activate, tool, operation_state,
):
    service, config, clock = cooldown
    bot = submit(service, "核对已有实验")
    service.finish(service.claim("coordinate", config=config),
                   Action(kind="start_work", title="核对已有实验", objective="核对已有实验"))
    worker = service.claim("work", config=config)
    held = worker["work"]["id"]
    operation = uuid4().hex
    with service.connect(write=True) as db:
        db.execute(
            "INSERT INTO bot_operations VALUES(?,?,?,?,?,?,?)",
            (operation, worker["run_id"], tool, "prior-operation", operation_state, "{}", clock[0].isoformat()),
        )
    until = clock[0] + timedelta(minutes=4)
    assert service.defer_model(worker, config,
                               ModelRateLimited(until, provider=config.llm.provider, model=config.llm.model))
    clock[0] = until + timedelta(seconds=1)
    service.send(bot, MessageInput(request_id=uuid4().hex, content="继续普通研究"))
    service.finish(service.claim("coordinate", config=config),
                   Action(kind="start_work", title="继续普通研究", objective="继续普通研究"))

    route = f"/api/bots/{bot}"

    def control(action, revision, *, target_id=None):
        response = client.post(f"{route}/control", json={
            "action": action, "expected_revision": revision, "request_id": uuid4().hex, "target_id": target_id,
        })
        assert response.status_code == 200, response.text
        return response.json()

    inactive = control(suspend, 1)
    service = BotService(config.data_dir, config.memory_dir)
    monkeypatch.setattr(bots_api, "service", lambda: service)
    active = control(activate, inactive["revision"])
    view = client.get(route).json()
    original = next(row for row in view["work"] if row["id"] == held)
    assert original["state"] == "paused" and "已有操作记录" in original["outcome"]
    research = service.claim("work", config=config)
    assert research["work"]["title"] == "继续普通研究"
    service.finish(research, Action(kind="finish_work", text="普通研究已完成"))
    assert service.claim("work", config=config) is None
    with service.connect() as db:
        assert db.execute("SELECT state FROM bot_operations WHERE id=?", (operation,)).fetchone()[0] == operation_state

    # The user can review the receipt and continue this particular work.
    clock[0] += timedelta(seconds=1)
    control("resume_work", active["revision"], target_id=held)
    inactive = control(suspend, active["revision"])
    control(activate, inactive["revision"])
    assert service.claim("work", config=config)["work"]["id"] == held


def test_model_result_cannot_requeue_a_work_item_stopped_by_the_user(cooldown):
    service, config, clock = cooldown
    bot = submit(service, "测试取消")
    service.finish(service.claim("coordinate", config=config),
                   Action(kind="start_work", title="测试取消", objective="测试取消"))
    worker = service.claim("work", config=config)
    service.control(bot, ControlInput(request_id=uuid4().hex, expected_revision=worker["work"]["revision"],
                                     action="stop_work", target_id=worker["work"]["id"]))
    limited = ModelRateLimited(clock[0] + timedelta(minutes=4), provider=config.llm.provider, model=config.llm.model)
    assert not service.defer_model(worker, config, limited)
    snapshot = service.snapshot(bot, config=config)
    assert snapshot["execution"]["limited_until"] is None and snapshot["work"][0]["state"] == "cancelled"


@pytest.mark.parametrize(("status", "header", "limited"), [
    (429, "http-date", True), (429, "120", True), (429, "0", False),
    (429, "", False), (429, "99999999999999999999", False), (503, "120", False),
])
def test_only_structured_model_429_recovery_times_are_propagated(monkeypatch, tmp_path, status, header, limited):
    if header == "http-date":
        header = format_datetime(datetime.now(timezone.utc) + timedelta(minutes=4), usegmt=True)

    def response(_):
        return httpx.Response(status, headers={"Retry-After": header}, json={"error": {"message": "failed"}})

    monkeypatch.setattr(providers, "_usage_http_client", lambda: httpx.Client(transport=httpx.MockTransport(response)))
    chat = providers.OpenAIChatClient(
        model="fixture", api_key="test", name="openai", max_retries=0,
        usage_db_path=tmp_path / "llm_usage.db",
    )
    with pytest.raises(AgentTurnError) as exc:
        chat.complete([providers.ChatMessage(role="user", content="test")])
    assert isinstance(exc.value, ModelRateLimited) == limited
