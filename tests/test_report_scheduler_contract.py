"""Exercise task coverage through the scheduled-job consumer boundary."""
import json

import pytest
from fastapi.testclient import TestClient

from report_contract_helpers import report_reply
from trade_compass_agent.config import AgentConfig, AppConfig
from trade_compass_agent.llm.providers import ChatCompletion, ToolCall
from trade_compass_agent.ops.agent_session import SCHEDULER_OUTPUT_RULES
from trade_compass_agent.ops.prompt_jobs import PromptJobExecutor, PromptJobStore
from trade_compass_agent.ops.run_store import SqliteRunStore


def declare_status(body, *, missing_data=(), unfinished=()):
    status = json.dumps({"missing_data": list(missing_data), "unfinished": list(unfinished)}, ensure_ascii=False)
    return f"{body}\n<task-report-status>{status}</task-report-status>"


@pytest.mark.parametrize(("case", "report", "code"), [
    ("complete", "complete", None),
    ("optional", "complete", None),
    ("missing", "partial", "required_data_missing"),
    ("unfinished", "partial", "required_content_missing"),
    ("unlabeled_metric", "partial", "required_content_missing"),
    ("silent", "unknown", "completion_unconfirmed"),
    ("malformed", "unknown", "completion_unconfirmed"),
    ("detached", "unknown", "completion_unconfirmed"),
    ("business_json", "unknown", "completion_unconfirmed"),
])
def test_job_delivers_business_answer_without_a_publication_review(tmp_path, monkeypatch, case, report, code):
    task = "列出原始收盘价，计算价格变动并说明方向。"
    if case in {"missing", "silent", "malformed"}:
        task += "还需比较营收。"
    if case == "optional":
        task += "如有营收资料，可补充比较。"
    if case == "unfinished":
        task += "还需提供一张对照表。"
    body = "收盘价由6.60元/股升至7.46元/股。价格上涨13.03%。"
    if case == "unlabeled_metric":
        body = "价格由6.60元/股升至7.46元/股。价格上涨13.03%。"
    if case in {"missing", "optional", "silent", "malformed"}:
        body += "营收资料未取得，暂不能比较。"
    if case == "business_json":
        body += '\n{"missing_data":[],"unfinished":[]}'
    responses = {
        "missing": declare_status(body, missing_data=["缺少营收资料，无法比较。"]),
        "unfinished": declare_status(body, unfinished=["尚未交付任务所需的对照表。"]),
        "unlabeled_metric": declare_status(body, unfinished=["正文未标明两笔价格是收盘价。"]),
        "silent": body,
        "business_json": body,
        "detached": body + '\n</task-report-status>\n{"missing_data":[],"unfinished":[]}',
        "malformed": body + '\n<task-report-status>{"missing_data":[]}</task-report-status>',
    }
    response = responses.get(case, declare_status(body))
    execution_prompts, publication_tasks = [], []
    monkeypatch.setattr("trade_compass_agent.llm.providers.create_local_report_fact_check",
                        lambda *a, **k: pytest.fail("Ordinary delivery must not create a factual reviewer"))

    class Client:
        name = model = "mock"

        def stream_complete(self, messages, *, tools=None, **kwargs):
            # Ordinary delivery must not invoke composition, classification or review.
            execution_prompts.extend(m.content for m in messages if m.role == "user")
            if not any(m.role == "tool" for m in messages):
                return ChatCompletion(content="", tool_calls=[ToolCall("bars", "get_bars", '{"symbol":"002415","limit":1}')])
            return ChatCompletion(content=response)

        complete = stream_complete

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory",
                       data_provider="sample", agent=AgentConfig(learning_enabled=False))
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda _: Client())
    calls = []

    def execute(self, name, arguments):
        calls.append(name)
        assert name == "get_bars"
        return json.dumps({"symbol": "002415", "name": "海康威视", "bars": [
            {"timestamp": "2026-11-09", "close": 6.60}, {"timestamp": "2026-11-10", "close": 7.46}]})

    monkeypatch.setattr("trade_compass_agent.runtime.tools.registry.ToolRegistry.execute", execute)
    monkeypatch.setattr("trade_compass_agent.ops.delivery.DeliveryRouter.deliver", lambda *_: None)
    jobs = PromptJobStore(config.data_dir / "scheduler.db")
    job = jobs.create(name="收盘价", prompt=task, schedule="daily 12:00", delivery_channels=())
    runs = SqliteRunStore(config.data_dir / "scheduler.db")
    PromptJobExecutor(config, runs).execute(job)
    run = runs.recent_runs(job_id=f"custom:{job.id}")[0]
    assert run.status == ("degraded" if code else "completed")
    assert calls == ["get_bars"]
    assert publication_tasks == []
    assert any(SCHEDULER_OUTPUT_RULES in p and task in p for p in execution_prompts)
    required_guidance = ("每个来源标签必须逐字采用本轮返回该数据的工具名", "每轮都必须在报告末尾单独声明本轮状态",
                         "正文不得引用状态行、标签或字段名", "数据依据也只列这些日期和指标", "标题、正文、表格和来源说明均只写指定对象", "保留任务要求的对照对象",
                         "数字对应的对象、指标和单位", "按最终正文逐项核对", "每个报告对象的证券代码",
                         "在相关数字旁用 [工具名] 标注来源", "达到次数上限后不再请求该工具", "改动查询参数也算再次调用",
                         "即使正文已经说明缺口，也必须将对应项目写入 missing_data")
    assert all(all(rule in p for rule in required_guidance) for p in execution_prompts if task in p)

    monkeypatch.setattr("trade_compass_agent.web.api.load_app_config", lambda: config)
    from trade_compass_agent.web.app import create_app
    detail = TestClient(create_app()).get(f"/api/jobs/runs/{run.id}").json()
    verification = detail["step_runs"][0]["data"]["verification"]
    assert detail["status"] == run.status
    assert verification["execution"] == "completed"
    assert verification["status"] == ("incomplete" if code else "not_reviewed")
    assert verification["report"] == report
    assert verification["data"] == ("insufficient" if case == "missing" else "available")
    assert [finding["code"] for finding in verification["findings"]] == ([code] if code else [])
    assert verification["review_status"] == "not_requested"
    artifact = json.loads((config.data_dir / "report_artifacts" / (verification["artifact_id"] + ".json")).read_text())
    assert artifact["published_text"] == detail["analysis"]
    assert artifact["composition_input"]["draft"] == body
    assert detail["analysis"].startswith(body)
    assert "<task-report-status>" not in detail["analysis"]
    assert bool(run.error) is bool(code)



def test_repeated_job_reacquires_evidence_and_keeps_complete_history(tmp_path, monkeypatch):
    """A prior tool receipt must not satisfy a later scheduled execution."""
    class Client:
        name = model = "mock"

        def stream_complete(self, messages, **kwargs):
            result = report_reply(messages, metrics={"close"})
            if result:
                return result
            current_request = next(m.content for m in reversed(messages) if m.role == "user")
            assert "按最终正文逐项核对" in current_request
            if any(m.role == "tool" for m in messages):
                raw = json.loads(next(m.content for m in reversed(messages) if m.role == "tool"))
                return ChatCompletion(content=declare_status(f"本次收盘价为{raw['bars'][-1]['close']}元/股。"))
            return ChatCompletion(content="", tool_calls=[ToolCall(
                "bars", "get_bars", '{"symbol":"002415","limit":1}')])

        complete = stream_complete

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory",
                       data_provider="sample", agent=AgentConfig(learning_enabled=False))
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda _: Client())
    monkeypatch.setattr("trade_compass_agent.ops.delivery.DeliveryRouter.deliver", lambda *_: None)
    calls = []

    def execute(self, name, arguments):
        assert name == "get_bars"
        calls.append(name)
        return json.dumps({"symbol": "002415", "bars": [
            {"timestamp": "2026-11-11", "close": 30 + len(calls)}]})

    monkeypatch.setattr("trade_compass_agent.runtime.tools.registry.ToolRegistry.execute", execute)
    jobs = PromptJobStore(config.data_dir / "scheduler.db")
    job = jobs.create(name="重复查询", prompt="列出本次读取的收盘价。", schedule="sat 23:59", delivery_channels=())
    monkeypatch.setattr("trade_compass_agent.web.api.load_app_config", lambda: config)
    monkeypatch.setattr("trade_compass_agent.web.agent_api.load_app_config", lambda: config)
    from trade_compass_agent.web.app import create_app
    previous = []
    run_ids = []
    session_ids = []
    for index in range(3):
        # Reopen stores/executor/API to cover continuation after restart.
        runs = SqliteRunStore(config.data_dir / "scheduler.db")
        PromptJobExecutor(config, runs).execute(job)
        run = runs.recent_runs(job_id=f"custom:{job.id}")[0]
        api = TestClient(create_app())
        detail = api.get(f"/api/jobs/runs/{run.id}").json()
        assert calls == ["get_bars"] * (index + 1)
        assert detail["status"] == "completed"
        assert str(31 + index) in detail["analysis"]
        sid = detail["step_runs"][0]["data"]["session_id"]
        session_ids.append(sid)
        messages = api.get(f"/api/agent/sessions/{sid}").json()["messages"]
        assert all("按最终正文逐项核对" not in m["content"] for m in messages)
        assert messages[:len(previous)] == previous
        assert len(messages) > len(previous)
        previous = messages
        run_ids.append(run.id)
    assert len(set(session_ids)) == 1
    assert len(set(run_ids)) == 3
    for rid in run_ids:
        assert api.get(f"/api/jobs/runs/{rid}").json()["status"] == "completed"


@pytest.mark.parametrize("scope,requested", [(None, "get_bars"), (set(), "get_bars"),
                                            ({"get_bars"}, "get_bars"), ({"get_bars"}, "place_paper_trade")])
def test_prompt_executor_capabilities_reach_model_and_execution_boundary(tmp_path, monkeypatch, scope, requested):
    observed, executed = [], []

    class Client:
        name = model = "mock"

        def stream_complete(self, messages, *, tools=None, **kwargs):
            reply = report_reply(messages, metrics={"close"})
            if reply:
                return reply
            if not observed:
                observed.append({tool["function"]["name"] for tool in tools or []})
                # Deliberately request an unavailable tool even when the model
                # received an empty schema list. No business write may execute.
                return ChatCompletion(content="", tool_calls=[ToolCall("request", requested, '{"symbol":"002415","limit":1}')])
            return ChatCompletion(content=declare_status("已结束查询。"))

        complete = stream_complete

    config = AppConfig(data_dir=tmp_path/"data", memory_dir=tmp_path/"memory",
                       data_provider="sample", agent=AgentConfig(learning_enabled=False))
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda _: Client())
    monkeypatch.setattr("trade_compass_agent.ops.delivery.DeliveryRouter.deliver", lambda *_: None)

    def execute(self, name, arguments):
        executed.append(name)
        assert name == "get_bars"
        return json.dumps({"symbol": "002415", "bars": [{"timestamp": "2025-01-01", "close": 22}]})

    # Keep the actual registry guard; freeze only the operation behind it.
    monkeypatch.setattr("trade_compass_agent.runtime.tools.registry.ToolRegistry._execute", execute)
    jobs = PromptJobStore(config.data_dir/"scheduler.db")
    job = jobs.create(name="受限查询", prompt="列出收盘价。", schedule="sat 23:59", delivery_channels=())
    runs = SqliteRunStore(config.data_dir/"scheduler.db")
    granted = set(scope) if scope is not None else None
    executor = PromptJobExecutor(config, runs, tool_whitelist=granted)
    if granted is not None:
        granted.add("place_paper_trade")
    executor.execute(job)
    if scope is None:
        assert "get_bars" in observed[0] and "place_paper_trade" in observed[0]
    else:
        assert observed == [scope]
    denied = scope is not None and requested not in scope
    assert executed == ([] if denied else ["get_bars"])
    run = runs.recent_runs(job_id="custom:"+job.id)[0]
    assert run.status == ("degraded" if denied else "completed")


def test_revenue_source_failure_survives_in_report_and_job_api(tmp_path, monkeypatch):
    from trade_compass_agent.runtime.tools import search

    query = "002415 2024 2025 年报 全年营收"
    failure = json.dumps({"query": query, "error": "annual report source unavailable", "results": []})
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "free")
    monkeypatch.delenv("WEB_SEARCH_FALLBACK_PROVIDER", raising=False)
    for backend in ("_web_search_ddg", "_web_search_news"):
        monkeypatch.setattr(search, backend, lambda **kwargs: failure)

    class Client:
        name = model = "mock"

        def stream_complete(self, messages, *, tools=None, **kwargs):
            tool_reply = next((m for m in reversed(messages) if m.role == "tool"), None)
            if tool_reply is None:
                assert [schema["function"]["name"] for schema in tools] == ["web_search"]
                return ChatCompletion(content="", tool_calls=[ToolCall(
                    "revenue", "web_search", json.dumps({"query": query}),
                )])
            assert json.loads(tool_reply.content)["error"] == "annual report source unavailable"
            return ChatCompletion(content="年报来源暂不可用，缺少两年营收数据，无法比较。")

        complete = stream_complete

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory",
                       data_provider="sample", agent=AgentConfig(learning_enabled=False, llm_session_titles=False))
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda _: Client())
    monkeypatch.setattr("trade_compass_agent.ops.delivery.DeliveryRouter.deliver", lambda *_: None)
    monkeypatch.setattr("trade_compass_agent.web.api.load_app_config", lambda: config)

    jobs = PromptJobStore(config.data_dir / "scheduler.db")
    job = jobs.create(name="营收比较", prompt="查找年报并比较两年全年营收。",
                      schedule="daily 12:00", delivery_channels=())
    runs = SqliteRunStore(config.data_dir / "scheduler.db")
    PromptJobExecutor(config, runs, tool_whitelist={"web_search"}).execute(job)
    (run,) = runs.recent_runs(job_id=f"custom:{job.id}")

    from trade_compass_agent.web.app import create_app

    response = TestClient(create_app()).get(f"/api/jobs/runs/{run.id}")
    assert response.status_code == 200
    detail = response.json()
    verification = detail["step_runs"][0]["data"]["verification"]
    assert detail["status"] == "degraded"
    assert "缺少两年营收数据，无法比较" in detail["analysis"]
    assert verification["execution"] == "completed" and verification["data"] == "insufficient"
    assert any(finding["code"] == "source_unavailable" and finding["tool"] == "web_search"
               and finding["scope"] == query for finding in verification["findings"])


def test_batch_scope_guidance_is_only_in_the_model_request(tmp_path, monkeypatch):
    task = "查询000001、000005、002415，只比较002415和000005。"
    raw = json.dumps({"results": {s: {"bars": [{"C": 50}]} for s in ("000001", "000005", "002415")}})
    body = "002415 与 000005 的收盘价均为50元/股。"
    seen = []

    class Client:
        name = model = "mock"

        def stream_complete(self, messages, **kwargs):
            seen.append(list(messages))
            if len(seen) == 1:
                return ChatCompletion(content="", tool_calls=[ToolCall(
                    "batch", "batch_get_bars", '{"symbols":"000001,000005,002415"}')])
            return ChatCompletion(content=declare_status(body))

        complete = stream_complete

    config = AppConfig(data_dir=tmp_path/"data", memory_dir=tmp_path/"memory",
                       data_provider="sample", agent=AgentConfig(learning_enabled=False))
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda _: Client())
    monkeypatch.setattr("trade_compass_agent.runtime.tools.registry.ToolRegistry.execute", lambda *_: raw)
    monkeypatch.setattr("trade_compass_agent.ops.delivery.DeliveryRouter.deliver", lambda *_: None)
    job = PromptJobStore(config.data_dir/"scheduler.db").create(
        name="对照", prompt=task, schedule="sat 23:59", delivery_channels=())
    runs = SqliteRunStore(config.data_dir/"scheduler.db")
    PromptJobExecutor(config, runs).execute(job)
    run = runs.recent_runs(job_id="custom:" + job.id)[0]
    assert run.status == "completed" and len(seen) == 2
    assert task in seen[0][-1].content
    assert seen[1][-2].role == "tool" and seen[1][-2].content == raw
    instruction = seen[1][-1].content
    assert "批量回执" in instruction and "对照" in instruction
    assert "只有代码，就只写代码" in instruction
    monkeypatch.setattr("trade_compass_agent.web.api.load_app_config", lambda: config)
    monkeypatch.setattr("trade_compass_agent.web.agent_api.load_app_config", lambda: config)
    from trade_compass_agent.web.app import create_app
    api = TestClient(create_app())
    detail = api.get("/api/jobs/runs/" + run.id).json()
    data = detail["step_runs"][0]["data"]
    history = api.get("/api/agent/sessions/" + data["session_id"]).json()["messages"]
    assert all(instruction not in m["content"] for m in history)
    assert history[-1]["content"] == detail["analysis"]
    assert body in detail["analysis"] and "000001" not in detail["analysis"]
    artifact = json.loads((config.data_dir/"report_artifacts"/(data["verification"]["artifact_id"]+".json")).read_text())
    assert artifact["receipts"][0]["result"] == raw
