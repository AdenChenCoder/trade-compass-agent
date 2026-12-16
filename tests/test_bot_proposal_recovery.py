"""Rejected Bot proposals must leave the original actor able to correct them."""

import json
from uuid import uuid4

import pytest

from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.models import Action, CreateBot, MessageInput
from trade_compass_agent.bots.runtime import BotExecutor, build_prompt
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.config import AppConfig
from trade_compass_agent.portfolio.accounts import AccountStore
from trade_compass_agent.runtime.market_stack import MarketStack
from trade_compass_agent.runtime.tools.registry import ToolRegistry


@pytest.fixture
def scene(tmp_path):
    cfg = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    service = BotService(cfg.data_dir, cfg.memory_dir)
    return cfg, service, service.ensure_primary_bot()


def send(service, bot, text, **fields):
    return service.send(bot, MessageInput(request_id=uuid4().hex, content=text, **fields))


def actor(cfg, service, claim):
    context = BotRuntimeContext(service, claim)
    tools = ToolRegistry(MarketStack.from_config(cfg), bot_context=context, memory_actor="bot")
    return context, lambda proposal: json.loads(tools.execute("bot_decide", proposal))


def rejected(context, result, code):
    assert result["code"] == code and result["execution"] == "not_applied"
    assert result["tool"] == "bot_decide" and context.action is None


@pytest.mark.parametrize("kind", ["start_work", "offer_follow_up"])
def test_repair_related_messages_before_authorizing_or_offering_work(scene, kind):
    cfg, service, bot = scene
    foreign = service.create(CreateBot(name="另一位助手", instructions="其他研究", request_id=uuid4().hex))
    prior = send(service, bot, "电力设备只看公开订单。")
    service.finish(service.claim("coordinate"), Action(kind="reply", text="好的。"))
    send(service, bot, "按刚才的口径持续复查。")
    claim = service.claim("coordinate")
    context, decide = actor(cfg, service, claim)
    approvals = []
    context.authorize_launch = lambda action: approvals.append(action) or action
    proposal = dict(kind=kind, title="订单", objective="复查订单变化")
    if kind == "offer_follow_up":
        proposal["offered_research"] = {"subject": "电力设备", "sessions": 2}
    for msg in [send(service, foreign["id"], "别的研究"), send(service, bot, "稍后的消息")]:
        result = decide({**proposal, "related_inputs": [msg["message_id"]]})
        rejected(context, result, "invalid_task_context")
    assert not approvals and not service.snapshot(bot)["work"] and not service.snapshot(bot)["attentions"]
    proposal["related_inputs"] = [prior["message_id"]]
    if kind == "offer_follow_up":
        rejected(context, decide({**proposal, "offered_research": {"subject": "   "}}), "invalid_task_context")
    assert decide(proposal)["state"] == "proposed"
    service.finish(claim, context.action)
    snapshot = service.snapshot(bot)
    if kind == "start_work":
        assert len(approvals) == len(snapshot["work"]) == 1
        assert prior["source_ids"][0] in service.work_input(bot, snapshot["work"][0]["id"])["source_ids"]
    else:
        assert len(snapshot["attentions"]) == 1 and not snapshot["work"]


def test_repair_invalid_work_target_and_keep_linked_supplement_on_one_work(scene):
    cfg, service, bot = scene
    for title in ("客运量", "订单"):
        send(service, bot, "研究" + title)
        service.finish(service.claim("coordinate"), Action(kind="start_work", title=title, objective=title))
    worker = service.claim("work")
    service.finish(worker, Action(kind="finish_work", text="核对完成。"))
    closed = worker["work"]
    target = next(w for w in service.snapshot(bot)["work"] if w["id"] != closed["id"])
    send(service, bot, f"将{target['title']}改为每周复查。")
    claim = service.claim("coordinate")
    context, decide = actor(cfg, service, claim)
    action = dict(kind="revise_work", work_id=target["id"])
    rejected(context, decide(action), "missing_work_revision")
    action["work_reference"] = {"quote": target["title"], "revision": target["revision"]}
    rejected(context, decide({**action, "work_id": uuid4().hex}), "not_found")
    rejected(context, decide({**action, "work_id": closed["id"]}), "work_closed")
    assert decide(action)["state"] == "proposed"
    service.finish(claim, context.action)
    send(service, bot, "只核对公开来源。", work_id=target["id"], expected_work_revision=2)
    claim = service.claim("coordinate")
    context, decide = actor(cfg, service, claim)
    rejected(context, decide({**action, "work_id": closed["id"]}), "scope_violation")
    assert decide(dict(kind="revise_work", work_id=target["id"]))["state"] == "proposed"
    service.finish(claim, context.action)
    items = {w["id"]: w for w in service.snapshot(bot)["work"]}
    assert items[closed["id"]]["state"] == "completed"
    assert items[target["id"]]["revision"] == 3
    assert items[target["id"]]["objective"].count("只核对公开来源") == 1


@pytest.mark.parametrize("trigger", [
    {"kind": "account_drawdown", "threshold_pct": 5},
    {"kind": "holding_suspension"},
])
def test_unavailable_risk_account_returns_to_agent_without_seeding_accounts(scene, trigger):
    cfg, service, bot = scene
    send(service, bot, "观察短线模拟账户的风险变化。")
    claim = service.claim("coordinate")
    context, decide = actor(cfg, service, claim)
    path = cfg.data_dir / "accounts.json"
    action = dict(kind="create_responsibility", responsibility={
        "objective": "观察短线风险", "trigger": {**trigger, "account": "short_stock"},
    })
    rejected(context, decide(action), "risk_account_unavailable")
    assert not path.exists() and not service.snapshot(bot)["attentions"]
    AccountStore(path)
    assert decide(action)["state"] == "proposed"
    service.finish(claim, context.action)
    view = service.snapshot(bot)
    assert len(view["attentions"]) == 1 and not view["responsibilities"]
    assert view["attentions"][0]["payload"]["risk_scope"]["account_id"]


def study(scene, *, historical=False):
    cfg, service, bot = scene
    text = "需求数据仍待验证。"
    source = send(service, bot, text)["source_ids"][0]
    if historical:
        service.finish(service.claim("coordinate"), Action(kind="reply", text="已收到。"))
        send(service, bot, "请复核之前的需求记录，整理成笔记。")
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="复核", objective="整理笔记"))
    claim = service.claim("work")
    item = dict(id="c", statement=text, quote=text, source_id=source,
                assessment="insufficient", testability="source_check", reason="缺乏数据")
    action = dict(kind="finish_work", text=text, study=dict(title="笔记", claims=[item]))
    with service.connect() as db:
        path = cfg.data_dir / db.execute("SELECT path FROM bot_sources WHERE id=?", (source,)).fetchone()[0]
    return claim, action, path


@pytest.mark.parametrize("content,code", [(None, "source_unavailable"), (b"\xff", "source_unavailable"),
                                         (b"changed", "source_changed")])
def test_unreadable_study_source_returns_safe_feedback_and_can_be_restored(scene, content, code):
    cfg, service, bot = scene
    claim, action, path = study(scene)
    context, decide = actor(cfg, service, claim)
    original = path.read_bytes()
    if content is None:
        path.unlink()
    else:
        path.write_bytes(content)
    result = decide(action)
    assert str(cfg.data_dir) not in str(result)
    rejected(context, result, code)
    assert not service.snapshot(bot)["artifacts"]
    path.write_bytes(original)
    rejected(context, decide({**action, "work_id": uuid4().hex}), "scope_violation")
    assert decide(action)["state"] == "proposed"


@pytest.mark.parametrize("error,reader", [
    ("not_found", "get_bars"), ("invalid_evidence", "get_bars"), ("missing_experiment", "get_bars"),
    ("invalid_evidence", "bot_read_signal_evaluations"), ("not_found", "bot_read_portfolio_snapshot"),
    ("invalid_evidence", "bot_read_lab"), ("not_found", "bot_read_lab"),
    ("source_changed", "bot_read_signal_evaluations"), ("invalid_path", "get_bars"),
])
def test_invalid_study_at_restart_preserves_receipts_and_returns_to_original_work(scene, monkeypatch, error, reader):
    cfg, service, bot = scene
    claim, action, path = study(scene, historical=error in {"source_changed", "invalid_path"})
    bad = Action.model_validate(action)
    if error == "not_found":
        bad.study.claims[0].source_id = uuid4().hex
    elif error == "missing_experiment":
        bad.study.claims[0].testability = "quantifiable"
        bad.study.claims[0].assessment = "supported"
    elif error == "invalid_evidence":
        bad.study.claims[0].quote = "不存在的结论"
    if reader == "get_bars":
        receipt = (reader, '{"symbol":"600036","bars":[]}')
    else:
        tools = ToolRegistry(MarketStack.from_config(cfg), bot_context=BotRuntimeContext(service, claim), memory_actor="bot")
        receipt = (reader, tools.execute(reader, {}))
        assert "error" not in json.loads(receipt[1])
    service.checkpoint(claim, [receipt], bad)
    original = path.read_bytes()
    if error == "source_changed":
        path.write_text("未经核对的替换资料", encoding="utf-8")
    elif error == "invalid_path":
        copy = path.with_suffix(".backup")
        path.rename(copy)
        path.symlink_to(copy)
    restarted = BotService(cfg.data_dir, cfg.memory_dir)
    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client",
                        lambda *_: pytest.fail("invalid study reached report generation"))
    BotExecutor(cfg, restarted).execute(restarted.claim("work"))
    reopened = BotService(cfg.data_dir, cfg.memory_dir)
    retry = reopened.claim("work")
    assert retry and retry["work"]["id"] == claim["work"]["id"]
    saved = reopened.execution_checkpoint(retry)
    assert saved["stage"] == "tools" and saved["action"] is None
    assert list(receipt) in saved["evidence"] and not reopened.snapshot(bot)["artifacts"]
    context, decide = actor(cfg, reopened, retry)
    prompt = build_prompt(context, saved)
    assert error in prompt and str(path) not in prompt and "未经核对的替换资料" not in prompt
    if error in {"source_changed", "invalid_path"}:
        rejected(context, decide(action), error)
        path.unlink()
        path.write_bytes(original)
    assert decide(action)["state"] == "proposed"
    reopened.checkpoint(retry, saved["evidence"], context.action)

    from bot_contract_helpers import report_reply

    class Review:
        def stream_complete(self, messages, **kwargs):
            response = report_reply(messages)
            assert response is not None
            return response

    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client", lambda _: Review())
    monkeypatch.setattr("trade_compass_agent.bots.runtime.AgentLoop.from_config",
                        lambda *a, **kw: pytest.fail("review replayed research"))
    for _ in range(5):
        reopened = BotService(cfg.data_dir, cfg.memory_dir)
        pending = reopened.claim("work")
        if pending is None:
            break
        BotExecutor(cfg, reopened).execute(pending)
    view = reopened.snapshot(bot)
    assert view["work"][0]["state"] == "completed"
    artifact, = view["artifacts"]
    filed = reopened.read_artifact(bot, artifact["id"])["content"]
    assert filed["study"]["claims"][0]["quote"] == action["text"]
    assert "不存在的结论" not in json.dumps(filed, ensure_ascii=False)


def test_external_read_preserves_the_reply_without_turning_a_bad_offer_into_work(scene):
    cfg, service, bot = scene
    original = send(service, bot, "核对这份公告。", sources=[{"name": "公告", "content": "项目仍在审批。"}])
    claim = service.claim("coordinate")
    context, decide = actor(cfg, service, claim)
    context.read_source(original["source_ids"][-1])
    reply = "项目仍在审批。"
    result = decide(dict(kind="offer_follow_up", text=reply, title="后续", objective="跟踪公告",
                         offered_research={"subject": "未交办的主题"}, related_inputs=[uuid4().hex]))
    assert result["state"] == "proposed"
    service.finish(claim, context.action)
    view = service.snapshot(bot)
    assert view["messages"][-1]["content"] == reply and view["messages"][-1]["metadata"]["taint"] == "external"
    assert not view["attentions"] and not view["work"]


def test_target_must_be_named_before_disclosing_revision_and_still_open_at_commit(scene):
    from trade_compass_agent.bots.models import ControlInput

    cfg, service, bot = scene
    send(service, bot, "持续观察运价")
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="运价", objective="核对航运"))
    work, = service.snapshot(bot)["work"]
    send(service, bot, "把运价改成每周复查。")
    claim = service.claim("coordinate")
    context, decide = actor(cfg, service, claim)
    proposal = dict(kind="revise_work", work_id=work["id"])
    wrong = decide({**proposal, "work_reference": {"quote": "库存", "revision": 2}})
    rejected(context, wrong, "scope_violation")
    assert "revision" not in wrong and "work_reference" not in wrong
    full = decide({**proposal, "work_reference": {"quote": "把运价改成每周复查。", "revision": 1}})
    rejected(context, full, "scope_violation")
    stale = decide({**proposal, "work_reference": {"quote": "运价", "revision": 2}})
    rejected(context, stale, "stale_work_revision")
    assert stale["revision"] == 1
    assert stale["work_reference"] == {"quote": "运价", "revision": 1}
    proposal["work_reference"] = stale["work_reference"]
    assert decide(proposal)["state"] == "proposed"
    service.control(bot, ControlInput(request_id=uuid4().hex, action="stop_work", target_id=work["id"],
                                     expected_revision=service.get(bot)["revision"]))
    service.finish(claim, context.action)
    final, = service.snapshot(bot)["work"]
    assert final["state"] == "cancelled" and "每周复查" not in final["objective"]


def test_risk_account_is_rechecked_before_creating_card(scene):
    cfg, service, bot = scene
    path = cfg.data_dir / "accounts.json"
    AccountStore(path)
    send(service, bot, "观察短线账户停牌。")
    claim = service.claim("coordinate")
    context, decide = actor(cfg, service, claim)
    result = decide(dict(kind="create_responsibility", responsibility={
        "objective": "观察停牌", "trigger": {"kind": "holding_suspension", "account": "short_stock"},
    }))
    assert result["state"] == "proposed"
    path.unlink()
    with pytest.raises(BotError) as caught:
        service.finish(claim, context.action)
    assert caught.value.code == "risk_account_unavailable"
    assert not path.exists() and not service.snapshot(bot)["attentions"]


@pytest.mark.parametrize("reason", ["cancel", "prior_operation", "repeated"])
def test_study_recovery_cannot_replay_operations_or_loop(scene, monkeypatch, reason):
    from trade_compass_agent.bots.labs import create_lab

    cfg, service, bot = scene
    claim, action, _ = study(scene)
    invalid = Action.model_validate(action)
    invalid.study.claims[0].quote = "找不到"
    if reason == "prior_operation":
        create_lab(service, claim, {"name": "隔离模拟", "hypothesis": "验证假设"})
        service.checkpoint(claim, [])
        claim = service.claim("work")
    service.checkpoint(claim, [], invalid)
    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client",
                        lambda *_: pytest.fail("started a model after rejection"))
    restarted = BotService(cfg.data_dir, cfg.memory_dir)
    if reason == "repeated":
        BotExecutor(cfg, restarted).execute(restarted.claim("work"))
        claim = restarted.claim("work")
        evidence = restarted.execution_checkpoint(claim)["evidence"]
        restarted.checkpoint(claim, evidence, invalid)
    review = restarted.claim("work")
    BotExecutor(cfg, restarted).execute(review, stopped=lambda: reason == "cancel")
    with restarted.connect() as db:
        checkpoint = db.execute("SELECT checkpoint FROM bot_runs WHERE run_id=?", (review["run_id"],)).fetchone()[0]
        assert json.loads(checkpoint).get("stage") != "tools"
        assert db.execute("SELECT count(*) FROM bot_operations").fetchone()[0] == int(reason == "prior_operation")
    assert not restarted.snapshot(bot)["artifacts"]


def test_memory_reference_must_be_the_current_message_even_when_an_earlier_quote_matches(scene):
    cfg, service, bot = scene
    preference = "只看季度合计"
    prior = send(service, bot, preference)
    service.finish(service.claim("coordinate"), Action(kind="reply", text="好。"))
    current = send(service, bot, "请记住：" + preference, sources=[{"name": "口径", "content": preference}])
    claim = service.claim("coordinate")
    context, decide = actor(cfg, service, claim)
    for source in (uuid4().hex, prior["source_ids"][0], current["source_ids"][1]):
        rejected(context, decide(dict(kind="remember", memory_quote=preference, memory_source_id=source)),
                 "invalid_evidence")
    assert not service.snapshot(bot)["memory"]
    assert decide(dict(kind="remember", memory_quote=preference,
                       memory_source_id=current["source_ids"][0]))["state"] == "proposed"
    service.finish(claim, context.action)
    memory, = BotService(cfg.data_dir, cfg.memory_dir).snapshot(bot)["memory"]
    assert preference in memory.values()


@pytest.mark.parametrize("invalid_path", [False, True])
def test_returning_a_draft_does_not_bypass_verification_of_the_current_user_message(scene, invalid_path):
    cfg, service, bot = scene
    claim, action, path = study(scene)
    original = path.read_bytes()
    service.checkpoint(claim, [], Action.model_validate(action))
    if invalid_path:
        copy = path.with_suffix(".backup")
        path.rename(copy)
        path.symlink_to(copy)
    else:
        path.write_text("未经核对的替换资料", encoding="utf-8")
    BotExecutor(cfg, service).execute(service.claim("work"))
    restarted = BotService(cfg.data_dir, cfg.memory_dir)
    retry = restarted.claim("work")
    context = BotRuntimeContext(restarted, retry)
    saved = restarted.execution_checkpoint(retry)
    with pytest.raises(BotError) as caught:
        build_prompt(context, saved)
    assert caught.value.code == ("invalid_path" if invalid_path else "source_changed")
    assert not restarted.snapshot(bot)["artifacts"]
    path.unlink()
    path.write_bytes(original)
    prompt = build_prompt(context, saved)
    assert caught.value.code in prompt and action["text"] in prompt and "未经核对的替换资料" not in prompt
