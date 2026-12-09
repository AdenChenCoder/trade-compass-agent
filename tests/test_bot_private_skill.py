"""Exercise the real Bot attention boundary for human-approved private procedures."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from trade_compass_agent.bots import private_skills
from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.models import Action, CreateBot, MessageInput, ResolveAttentionInput
from trade_compass_agent.bots.runtime import BotExecutor, build_prompt
from trade_compass_agent.bots.store import BotError, BotService, now
from trade_compass_agent.config import AppConfig, LLMConfig, NotificationConfig
from trade_compass_agent.llm.providers import ChatCompletion, ToolCall

METHOD = "先用经营现金流表核对经营活动现金流净额，再回到附注核对大额变动原因。查不到原件时标记待核实。"
TEACH = "照刚才这套现金流排雷法以后复用，保存为私有 Skill。"
NAME = "cash-flow-review"
REVISED = "保留原方法，更新 cash-flow-review。步骤二先对比同口径上期，再核对附注。"


@pytest.fixture
def scene(tmp_path, monkeypatch):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="disabled"), notifications=NotificationConfig(enabled=False))
    service = BotService(config.data_dir, config.memory_dir)
    bot = service.ensure_primary_bot()
    teach_model(monkeypatch)
    return SimpleNamespace(service=service, config=config, bot=bot, monkeypatch=monkeypatch)


def teach_model(monkeypatch, *, name=NAME, fabricated=False):
    def complete(messages, **kwargs):
        assert kwargs["tools"] is None
        user = json.loads(messages[-1].content)["message"]
        if isinstance(user, str):
            result = {"kind": "update", "target": NAME} if user == REVISED else {"kind": "create"}
        else:
            mode = user["意图"]["kind"]
            offered = user["原文片段"]
            if mode == "update":
                source = next(key for key, item in offered.items() if item["role"] == "previous_skill" and "在经营现金流量表核对净额" in item["quote"])
                sample = next(key for key, item in offered.items()
                              if item["message_id"] == user["当前请求编号"] and "同口径" in item["quote"])
                steps = [
                    {"instruction": "在经营现金流量表核对净额。", "passage_id": source},
                    {"instruction": "先对比同口径上期，再查大额变动附注。", "passage_id": sample},
                ]
            else:
                source = next(key for key, item in offered.items() if "用经营现金流表核对经营活动现金流净额" in item["quote"])
                steps = [
                    {"instruction": "在经营现金流量表核对净额。", "passage_id": source},
                    {"instruction": "核对附注中大额变动的原因。", "passage_id": source},
                ]
            if fabricated:
                steps[0]["passage_id"] = "p9999999"
            result = {"status": "draft", "lesson": {"name": name, "title": "核对经营现金流", "description": "检查经营现金流的来源和变动",
                      "applicability": "核对上市公司已披露的财务报表。", "steps": steps,
                      "output_limits": "缺少披露原件时标记待核实。"}}
        return ChatCompletion(content=json.dumps(result, ensure_ascii=False))

    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client", lambda *_: SimpleNamespace(stream_complete=complete))


def demonstrate(scene):
    event = scene.service.send(scene.bot, MessageInput(request_id=uuid4().hex, content=METHOD))
    scene.service.finish(scene.service.claim("coordinate"), Action(kind="reply", text="收到，核对时保留原件和缺口。"))
    return event


def draft(scene, text=TEACH):
    scene.service.send(scene.bot, MessageInput(request_id=uuid4().hex, content=text))
    BotExecutor(scene.config, scene.service).execute(scene.service.claim("coordinate"))
    cards = [card for card in scene.service.snapshot(scene.bot)["attentions"] if card["kind"] == "skill" and card["state"] == "open"]
    return cards[0] if cards else None


def decide(scene, card, *, decision="approve", actor="web", request_id=None):
    return scene.service.resolve(scene.bot, card["id"], ResolveAttentionInput(request_id=request_id or uuid4().hex,
        expected_revision=card["revision"], decision=decision), actor=actor)


def skill_file(scene, name=NAME):
    return scene.config.memory_dir / "bots" / scene.bot / "skills" / name / "SKILL.md"


@pytest.mark.parametrize("actor", ["web", "mobile_pwa"])
def test_approval_is_required_and_same_bot_can_reuse_after_reopen(scene, actor):
    origin = demonstrate(scene)
    card = draft(scene)
    snapshot = card["payload"]["skill"]
    assert snapshot["base_version"] is None and snapshot["before"] == ""
    assert all(item["message_id"] == origin["message_id"] for item in snapshot["evidence"])
    assert all(item["quote"] in METHOD for item in snapshot["evidence"])
    assert snapshot["diff"].startswith("--- 新建\n")
    assert not skill_file(scene).exists() and private_skills.catalog(scene.service, scene.bot) == []
    with pytest.raises(BotError, match="已配对"):
        decide(scene, card, actor="cli")
    request_id = uuid4().hex
    result = decide(scene, card, actor=actor, request_id=request_id)
    assert result == decide(scene, card, actor=actor, request_id=request_id)
    assert result["applied"]["skill_version"] == snapshot["next_version"]
    assert skill_file(scene).read_text() == snapshot["after"]
    scene.service = BotService(scene.config.data_dir, scene.config.memory_dir)
    scene.service.send(scene.bot, MessageInput(request_id=uuid4().hex, content="请按保存的现金流方法告诉我核对顺序。"))
    context = BotRuntimeContext(scene.service, scene.service.claim("coordinate"))
    assert snapshot["next_version"] in build_prompt(context)
    context.guard("bot_read_skill", {"name": NAME})
    loaded = json.loads(context.execute("bot_read_skill", {"name": NAME}, None))
    assert loaded["content"] == snapshot["after"] and loaded["version"] == snapshot["next_version"]
    with pytest.raises(BotError, match="已同意"):
        context.execute("bot_read_skill", {"name": "bot-chief-coordinator"}, None)
    other = scene.service.create(CreateBot(name="独立席位", instructions="核对其他研究资料。", request_id=uuid4().hex))
    assert private_skills.catalog(scene.service, other["id"]) == []
    assert not (scene.config.memory_dir / "skills" / NAME).exists()


def test_reject_and_changed_version_do_not_modify_current_skill(scene):
    demonstrate(scene)
    card = draft(scene)
    decide(scene, card, decision="reject")
    assert not skill_file(scene).exists()
    initial = draft(scene)
    decide(scene, initial)
    update = draft(scene, REVISED)
    assert update["payload"]["skill"]["base_version"] == initial["payload"]["skill"]["next_version"]
    assert "--- " in update["payload"]["skill"]["diff"] and "同口径上期" in update["payload"]["skill"]["after"]
    local = private_skills._store(scene.service, scene.bot)
    edited = skill_file(scene).read_text().replace("大额变动的原因", "大额变动与列报口径")
    assert local.edit(NAME, edited, actor="user")["ok"]
    external = skill_file(scene).read_bytes()
    response = decide(scene, update, actor="mobile_pwa")
    assert response["attention_state"] == "superseded" and "新版本" in response["error"]
    assert skill_file(scene).read_bytes() == external


def test_update_saves_exact_reviewed_bytes_and_keeps_previous_version(scene):
    demonstrate(scene)
    first = draft(scene)
    decide(scene, first)
    update = draft(scene, REVISED)
    before = first["payload"]["skill"]
    change = update["payload"]["skill"]
    assert change["before"] == before["after"]
    assert decide(scene, update)["applied"]["skill_version"] == change["next_version"]
    assert skill_file(scene).read_text() == change["after"]
    archive = skill_file(scene).parent.parent / ".versions" / NAME / before["next_version"] / "SKILL.md"
    assert archive.read_text() == change["before"]


def test_approval_recovers_after_file_commit_without_reapplying(scene):
    demonstrate(scene)
    card = draft(scene)
    publish = private_skills.SkillStore.publish_approval
    observed = []

    def interrupt(store, *args, **kwargs):
        version = publish(store, *args, **kwargs)
        observed.append(version)
        raise OSError("simulated interruption after file commit")

    scene.monkeypatch.setattr(private_skills.SkillStore, "publish_approval", interrupt)
    request_id = uuid4().hex
    pending = decide(scene, card, request_id=request_id)
    assert pending["attention_state"] == "applying" and len(observed) == 1
    private_skills._publish(scene.service, scene.bot, card["id"])
    assert len(observed) == 1
    scene.monkeypatch.setattr(private_skills.SkillStore, "publish_approval", publish)
    time = datetime.fromisoformat(now()) + timedelta(minutes=1)
    scene.monkeypatch.setattr(private_skills, "now", lambda: time.isoformat())
    scene.service = BotService(scene.config.data_dir, scene.config.memory_dir)
    scene.service.flush_outbox()
    scene.service.flush_outbox()
    result = decide(scene, card, request_id=request_id)
    assert result["applied"]["skill_version"] == observed[0] == card["payload"]["skill"]["next_version"]
    usage = json.loads((skill_file(scene).parent.parent / ".usage.json").read_text())
    assert len(usage[NAME]["revisions"]) == 1
    view = scene.service.snapshot(scene.bot)
    assert len([message for message in view["messages"] if message["role"] == "user" and message["metadata"].get("attention_id") == card["id"]]) == 1


@pytest.mark.parametrize("committed", [False, True], ids=["before-file-commit", "after-file-commit"])
def test_persistent_skill_save_failure_pauses_and_resumes_original_approval(scene, committed):
    demonstrate(scene)
    card = draft(scene)
    publish = private_skills.SkillStore.publish_approval
    approval_id = uuid4().hex
    attempted = []
    time = datetime.fromisoformat(now())

    def fail_save(store, *args, **kwargs):
        attempted.append(kwargs["approval_id"])
        if committed and len(attempted) == 1:
            publish(store, *args, **kwargs)
        raise OSError("simulated persistent file or receipt failure")

    def reopen():
        scene.service = BotService(scene.config.data_dir, scene.config.memory_dir)

    def current_card():
        return next(item for item in scene.service.snapshot(scene.bot)["attentions"] if item["id"] == card["id"])

    scene.monkeypatch.setattr(private_skills, "now", lambda: time.isoformat())
    scene.monkeypatch.setattr(private_skills.SkillStore, "publish_approval", fail_save)
    assert decide(scene, card, request_id=approval_id)["attention_state"] == "applying"
    for _ in range(5):
        time += timedelta(minutes=10)
        reopen()
        scene.service.flush_outbox()

    paused = current_card()
    assert paused["state"] == "save_paused"
    assert paused["resolution"]["attempts"] == 6
    assert "retry_at" not in paused["resolution"]
    assert paused["payload"] == card["payload"] and paused["payload_sha256"] == card["payload_sha256"]
    assert decide(scene, card, request_id=approval_id)["attention_state"] == "save_paused"
    assert skill_file(scene).exists() is committed
    time += timedelta(days=1)
    reopen()
    scene.service.flush_outbox()
    assert attempted == [card["id"]] * 6

    with pytest.raises(BotError, match="已配对"):
        decide(scene, paused, decision="retry_skill", actor="cli")
    with pytest.raises(BotError):
        decide(scene, card, decision="retry_skill")
    failed_retry = uuid4().hex
    retry = decide(scene, paused, decision="retry_skill", request_id=failed_retry)
    assert retry == decide(scene, paused, decision="retry_skill", request_id=failed_retry)
    paused_again = current_card()
    assert paused_again["state"] == "save_paused" and paused_again["resolution"]["attempts"] == 7
    assert attempted == [card["id"]] * 7

    scene.monkeypatch.setattr(private_skills.SkillStore, "publish_approval", publish)
    request_id = uuid4().hex
    retry = decide(scene, paused_again, decision="retry_skill", actor="mobile_pwa", request_id=request_id)
    reopen()
    assert retry == decide(scene, paused_again, decision="retry_skill", actor="mobile_pwa", request_id=request_id)
    with pytest.raises(BotError, match="已配对"):
        decide(scene, paused_again, decision="retry_skill", actor="cli", request_id=request_id)
    result = decide(scene, card, request_id=approval_id)
    snapshot = card["payload"]["skill"]
    assert result["attention_state"] == current_card()["state"] == "resolved"
    assert result["applied"]["skill_version"] == snapshot["next_version"] and "error" not in result
    assert skill_file(scene).read_text() == snapshot["after"]
    usage = json.loads((skill_file(scene).parent.parent / ".usage.json").read_text())
    assert [row["approval"] for row in usage[NAME]["revisions"]] == [{"id": card["id"], "version": snapshot["next_version"]}]
    messages = [item for item in scene.service.snapshot(scene.bot)["messages"]
                if item["role"] == "user" and item["metadata"].get("attention_id") == card["id"]]
    assert len(messages) == 1


@pytest.mark.parametrize("bad", ["fabricated", "bundled_name", "disabled", "tampered"])
def test_unsafe_draft_or_save_does_not_publish(scene, bad):
    demonstrate(scene)
    if bad == "disabled":
        record = scene.service.get(scene.bot)
        record["spec"]["capabilities"]["private_memory"] = False
        with scene.service.connect(write=True) as db:
            db.execute("UPDATE bots SET spec=? WHERE id=?", (json.dumps(record["spec"]), scene.bot))
    teach_model(scene.monkeypatch, name="bot-chief-coordinator" if bad == "bundled_name" else NAME,
                fabricated=bad == "fabricated")
    card = draft(scene)
    if bad == "tampered":
        with scene.service.connect(write=True) as db:
            db.execute("UPDATE bot_attentions SET payload=? WHERE id=?", ("{}", card["id"]))
        with pytest.raises(BotError, match="校验失败"):
            decide(scene, card)
    else:
        assert card is None
    assert not skill_file(scene).exists() and not private_skills.catalog(scene.service, scene.bot)


def test_tainted_work_and_later_messages_cannot_supply_teaching_authority(scene):
    demonstrate(scene)
    event = scene.service.send(scene.bot, MessageInput(request_id=uuid4().hex, content=TEACH))
    claim = scene.service.claim("coordinate")
    late = scene.service.send(scene.bot, MessageInput(request_id=uuid4().hex, content="另一条尚未处理的消息。"))
    rows, _ = private_skills.materials(scene.service, claim, private_skills.Intent(kind="create"))
    assert rows[-1]["message_id"] == event["message_id"]
    assert late["message_id"] not in {row["message_id"] for row in rows}
    claim["taint"] = "external"
    executor = BotExecutor(scene.config, scene.service)
    assert executor._teach_request(scene.config, claim, lambda: False) is False
    with pytest.raises(BotError, match="外部资料"):
        scene.service.finish(claim, Action(kind="propose_skill"))
    assert not skill_file(scene).exists()


def test_pending_card_contents_do_not_reach_later_model_context(scene):
    demonstrate(scene)
    card = draft(scene)
    snapshot = card["payload"]["skill"]
    scene.service.send(scene.bot, MessageInput(request_id=uuid4().hex, content="请复述检查的一般范围。"))
    context = BotRuntimeContext(scene.service, scene.service.claim("coordinate"))
    prompt = build_prompt(context)
    assert snapshot["next_version"] not in prompt and "在经营现金流量表核对净额。" not in prompt
    assert "bot_read_skill" not in context.allowed_tools


def test_named_skill_is_loaded_through_normal_loop_before_the_model_answers(scene):
    demonstrate(scene)
    card = draft(scene)
    decide(scene, card)
    version = card["payload"]["skill"]["next_version"]
    calls = []

    def complete(messages, **_kwargs):
        loaded, = [message for message in messages if message.name == "bot_read_skill"]
        calls.append(json.loads(loaded.content))
        return ChatCompletion(content="", tool_calls=[ToolCall(
            id="reply", name="bot_decide", arguments=json.dumps({"kind": "reply", "text": "没有原件时标记待核实。"}),
        )])

    scene.monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client",
                             lambda *_: SimpleNamespace(name="fixture", stream_complete=complete))
    scene.monkeypatch.setattr(BotExecutor, "_review_coordination_reply", lambda *_args, **_kwargs: None)
    cfg = replace(scene.config, llm=LLMConfig(provider="lmstudio", model="fixture"))
    scene.service.send(scene.bot, MessageInput(request_id=uuid4().hex, content=f"用 {NAME} 核对方法，告诉我如何记录缺口。"))
    claim = scene.service.claim("coordinate")
    BotExecutor(cfg, scene.service).execute(claim)
    session = scene.service.sessions.load(claim["session_id"])
    receipt, = [message for message in session.messages if message.name == "bot_read_skill"]
    assert calls == [json.loads(receipt.content)]
    assert calls[0]["version"] == version and calls[0]["content"] == card["payload"]["skill"]["after"]
    assert "没有原件时标记待核实" in scene.service.snapshot(scene.bot)["messages"][-1]["content"]
