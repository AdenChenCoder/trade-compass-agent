import json
from types import SimpleNamespace as NS
from uuid import uuid4
from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.models import Action, MessageInput
from trade_compass_agent.bots.runtime import BotExecutor
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.config import AppConfig, AgentConfig
from trade_compass_agent.runtime.loop import AgentLoop
from trade_compass_agent.llm.providers import ChatCompletion, ToolCall, OpenAIChatClient


def config(tmp_path):
    return AppConfig(
        data_dir=tmp_path / "data",
        memory_dir=tmp_path / "memory",
        data_provider="sample",
        agent=AgentConfig(learning_enabled=False, llm_session_titles=False),
    )


def test_cut_text(tmp_path, monkeypatch):
    model = OpenAIChatClient(model="fixture", api_key="fixture", base_url="http://127.0.0.1:1/v1")
    calls = []

    def send(**kwargs):
        calls.append(bool(kwargs.get("tools")))
        first = len(calls) == 1
        if not first:
            assert "只输出剩余部分" in kwargs["messages"][-1]["content"]
            assert "prepare_chat_reply" not in str(kwargs["messages"])
        piece = "第一项已经核实。\n第二项还" if first else "第二项也已核实。"

        def chunk(content, end):
            return NS(choices=[NS(delta=NS(content=content, tool_calls=None), finish_reason=end)])

        return iter([chunk(piece, None), chunk(None, "length" if first else "stop")])

    monkeypatch.setattr(model._client.chat.completions, "create", send)
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda *_: model)
    loop = AgentLoop.from_config(config(tmp_path))
    model.name, model.model = "lmstudio", "qwen3.6-35b-a3b"
    loop.activity_snapshot = lambda *args: None
    response = loop.run_turn("整理这两条测试资料", turn_id="samplecut")
    assert "第一项已经核实。\n第二项也已核实。" in response.summary
    assert calls == [True, False]


def test_activity(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    svc = BotService(cfg.data_dir, cfg.memory_dir)
    bot = svc.ensure_primary_bot()
    sent = svc.send(
        bot,
        MessageInput(
            request_id=uuid4().hex,
            content="请核对这份资料。",
            sources=[{"name": "附件", "content": "编号 abc"}],
        ),
    )
    svc.finish(
        svc.claim("coordinate"), Action(kind="start_work", title="核对编号", objective="核对资料")
    )
    calls = []

    def complete(messages, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            return ChatCompletion(
                content="",
                tool_calls=[
                    ToolCall(
                        "read", "bot_read_source", json.dumps({"source_id": sent["source_ids"][1]})
                    )
                ],
            )
        return ChatCompletion(
            content="",
            tool_calls=[
                ToolCall(
                    "end", "bot_decide", json.dumps({"kind": "finish_work", "text": "编号 abc"})
                )
            ],
        )

    monkeypatch.setattr(
        "trade_compass_agent.runtime.loop.create_chat_client",
        lambda *_: NS(stream_complete=complete),
    )
    BotExecutor(cfg, svc).execute(svc.claim("work"))
    runs = BotService(cfg.data_dir, cfg.memory_dir).snapshot(bot)["runs"]
    assert calls == [1]
    activity = next(r["activity"] for r in runs if (r.get("activity") or {}).get("entries"))
    assert all(entry["status"] != "running" for entry in activity["entries"])
    assert "编号 abc" not in json.dumps(activity, ensure_ascii=False)
    assert {"查阅原始资料"} == {entry["label"] for entry in activity["entries"]}


def test_revision_feedback(tmp_path):
    cfg = config(tmp_path)
    svc = BotService(cfg.data_dir, cfg.memory_dir)
    bot = svc.ensure_primary_bot()

    def send(text):
        svc.send(bot, MessageInput(request_id=uuid4().hex, content=text))
        return svc.claim("coordinate")

    svc.finish(
        send("请研究新材料。"), Action(kind="start_work", title="新材料", objective="核对技术路线")
    )
    (work,) = svc.snapshot(bot)["work"]
    claim = send("把新材料改为按季度研究。")
    ctx = BotRuntimeContext(svc, claim)
    stale = dict(
        kind="revise_work",
        work_id=work["id"],
        work_reference=dict(quote="新材料", revision=work["revision"] + 1),
    )
    receipt = json.loads(ctx.execute("bot_decide", stale, None))
    assert receipt["code"] == "stale_work_revision" and receipt["execution"] == "not_applied"
    stale["work_reference"]["revision"] = work["revision"]
    assert json.loads(ctx.execute("bot_decide", stale, None))["state"] == "proposed"
    svc.finish(claim, ctx.action)
    assert svc.snapshot(bot)["work"][0]["revision"] == work["revision"] + 1


def test_owned_session_ui(tmp_path, monkeypatch):
    from trade_compass_agent.web import agent_api as api
    from fastapi import HTTPException

    cfg = config(tmp_path)
    svc = BotService(cfg.data_dir, cfg.memory_dir)
    bot = svc.ensure_primary_bot()
    svc.send(bot, MessageInput(request_id=uuid4().hex, content="合成测试消息"))
    sid = svc.get(bot)["main_session_id"]
    monkeypatch.setattr(api, "_session_store", lambda: svc.sessions)
    results = []
    for fn in [
        lambda: api.get_agent_session(sid),
        lambda: api.session_messages_payload(svc.sessions, sid, 10, None),
        lambda: api.update_agent_session(sid, api.SessionUpdateRequest(title="仅测试标题")),
    ]:
        try:
            fn()
            results.append("ok")
        except HTTPException as e:
            results.append(e.status_code)
    assert results == [404, 404, 409]
    ordinary = svc.sessions.get_or_create("bot-personal-history")
    assert api.get_agent_session(ordinary.session_id).session_id == ordinary.session_id


def test_split_exhaustion_never_approves_missing_rows():
    from trade_compass_agent.runtime.bot_report_publication import _recover_delegated_audit
    from trade_compass_agent.runtime.exceptions import LLMOutputLimitError
    from trade_compass_agent.runtime.report_audit import (
        ClaimExtraction,
        UnavailableAuditRow,
        audit_findings,
    )

    items = [{"id": key, "text": key} for key in ("a", "b", "c")]
    extraction = ClaimExtraction(rows=[{"id": item["id"], "numbers": []} for item in items])
    calls = []

    def review(prompt, raw):
        part = json.loads(raw)
        ids = [item["id"] for item in part["audit_items"]]
        assert ids == [row["id"] for row in part["extracted_numbers"]["rows"]]
        calls.append((ids, part.get("audit_step")))
        if "b" in ids:
            raise LLMOutputLimitError()
        return json.dumps({"reviews": [{"id": ids[0], "claims": []}]})

    result = _recover_delegated_audit(
        {"audit_items": items}, extraction, "", review, lambda: None, []
    )
    assert calls == [(["a"], None), (["b", "c"], None), (["b"], None), (["c"], None), (["b"], "inventory")]
    assert [r.id for r in result.reviews if isinstance(r, UnavailableAuditRow)] == ["b"]
    errors = audit_findings(
        result, items, NS(receipts=[], facts={}, derived={}, fact_references={}), extraction
    )
    assert any(f.item_id == "b" and f.code == "factual_audit_unavailable" for f in errors)


def test_resume_rejects_changed_question_and_stop_discards_checkpoint(tmp_path, monkeypatch):
    import pytest
    from fastapi import HTTPException
    from trade_compass_agent.web import agent_api as api
    from trade_compass_agent.runtime.exceptions import AgentTurnError, LLMOutputLimitError

    def cut(messages, *, on_delta, **kwargs):
        on_delta("已读取资料。")
        raise LLMOutputLimitError()

    monkeypatch.setattr(
        "trade_compass_agent.runtime.loop.create_chat_client", lambda *_: NS(stream_complete=cut)
    )
    loop = AgentLoop.from_config(config(tmp_path))
    store = loop.session_store
    monkeypatch.setattr(api, "_session_store", lambda: store)
    sid = store.create().session_id
    turn = str(uuid4())
    with pytest.raises(AgentTurnError):
        loop.run_turn("原请求", session_id=sid, turn_id=turn)
    assert api.get_agent_session(sid).pending_output_turn_id == turn
    with pytest.raises(HTTPException) as error:
        api.execute_agent_turn(
            api.TurnRequest(session_id=sid, message="另一项请求", resume_turn_id=turn)
        )
    assert error.value.status_code == 409
    assert api.get_agent_session(sid).pending_output_turn_id == turn
    response = loop.run_turn(
        "原请求", session_id=sid, turn_id=turn, resume_output=True, is_cancelled=lambda: True
    )
    assert response.interrupted
    assert api.get_agent_session(sid).pending_output_turn_id is None


def test_rejected_reply_can_be_corrected_without_modifying_work(tmp_path):
    cfg = config(tmp_path)
    svc = BotService(cfg.data_dir, cfg.memory_dir)
    bot = svc.ensure_primary_bot()
    svc.send(bot, MessageInput(request_id=uuid4().hex, content="请解释前一条资料"))
    claim = svc.claim("coordinate")
    ctx = BotRuntimeContext(svc, claim)
    for extra in ({"related_inputs": ["input:earlier"]}, {"work_reference": {"revision": 1}}):
        receipt = json.loads(
            ctx.execute("bot_decide", {"kind": "reply", "text": "答复", **extra}, None)
        )
        assert receipt["code"] == "invalid_reply_reference"
        assert receipt["execution"] == "not_applied"
        assert ctx.action is None
    assert (
        json.loads(ctx.execute("bot_decide", {"kind": "reply", "text": "答复"}, None))["state"]
        == "proposed"
    )
    svc.finish(claim, ctx.action)
    view = svc.snapshot(bot)
    assert view["messages"][-1]["content"] == "答复"
    assert not view["work"]
