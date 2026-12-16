import asyncio
import json
import sys
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from trade_compass_agent import cli
from trade_compass_agent.bots.models import Action, MessageInput, ResponsibilityInput
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.memory.rules_store import RulesStore


def test_responsibility_proposal_is_deduplicated_and_applied_once(client, tmp_path):
    service = BotService(tmp_path / "data", tmp_path / "memory")
    primary = client.get("/api/bots").json()["primary_bot_id"]
    for _ in range(2):
        response = client.post(f"/api/bots/{primary}/messages", json={"request_id": uuid4().hex, "content": "每天关注公告"})
        assert response.status_code == 202
        service.finish(service.claim("coordinate"), Action(
            kind="create_responsibility",
            responsibility={"objective": "关注公告", "trigger": {"kind": "daily", "time": "08:50"}},
        ))
    view = service.snapshot(primary)
    assert view["responsibilities"] == []
    assert len(view["attentions"]) == 1
    card = view["attentions"][0]
    assert card["kind"] == "responsibility"
    assert len([m for m in view["messages"] if m.get("metadata", {}).get("attention_id") == card["id"]]) == 1
    req = {"request_id": uuid4().hex, "expected_revision": card["revision"], "decision": "approve"}
    for _ in range(2):
        assert client.post(f"/api/bots/{primary}/attentions/{card['id']}/resolve", json=req).status_code == 200
    view = service.snapshot(primary)
    assert len(view["responsibilities"]) == 1
    assert view["responsibilities"][0]["spec"]["objective"] == "关注公告"
    assert service.claim("coordinate") is None


def test_legacy_responsibility_endpoint_and_cli_only_replay_prior_receipts(client, tmp_path, monkeypatch, capsys):
    service = BotService(tmp_path / "data", tmp_path / "memory")
    bot_id = client.get("/api/bots").json()["primary_bot_id"]
    request = ResponsibilityInput(request_id=uuid4().hex, objective="研究笔记", trigger={"kind": "source_changed"})
    body = request.model_dump(mode="json")
    route = f"/api/bots/{bot_id}/responsibilities"
    request_file = tmp_path / "responsibility.json"
    request_file.write_text(request.model_dump_json())
    monkeypatch.setattr(sys, "argv", ["trade-compass", "bot", "responsibility", bot_id, str(request_file)])

    result = client.post(route, json=body)
    assert result.status_code == 410
    assert result.json()["detail"]["code"] == "responsibility_requires_conversation"
    with pytest.raises(SystemExit) as failed:
        cli.main()
    assert failed.value.code == 2
    assert "Bot 对话" in json.loads(capsys.readouterr().err)["error"]
    assert service.snapshot(bot_id)["responsibilities"] == []
    assert service.snapshot(bot_id)["messages"] == []

    # These are the request and response formats already persisted by older versions.
    receipt = {"id": uuid4().hex, "revision": 1}
    with service.connect(write=True) as db:
        service._remember(db, request.request_id, {"op": "responsibility", "bot": bot_id, **body}, receipt)
    assert client.post(route, json=body).json() == receipt
    cli.main()
    assert json.loads(capsys.readouterr().out) == receipt
    assert client.post(route, json={**body, "objective": "被改写的请求"}).status_code == 409
    assert service.snapshot(bot_id)["responsibilities"] == []


def test_reupgrade_restores_questions_created_after_returning_to_the_old_version(client, tmp_path):
    service = BotService(tmp_path / "data", tmp_path / "memory")
    bot_id = client.get("/api/bots").json()["primary_bot_id"]
    path = f"/api/bots/{bot_id}"
    service.send(bot_id, MessageInput(request_id=uuid4().hex, content="核对研究范围"))
    service.finish(service.claim("coordinate"), Action(kind="ask_user", question="原有的问题？"))
    original, = service.snapshot(bot_id)["attentions"]
    answer = {"request_id": uuid4().hex, "expected_revision": original["revision"], "decision": "answer", "answer": "合并报表"}
    assert client.post(f"{path}/attentions/{original['id']}/resolve", json=answer).status_code == 200
    original, = service.snapshot(bot_id)["attentions"]

    restored_id = uuid4().hex
    with service.connect(write=True) as db:
        assert db.execute("SELECT 1 FROM bot_schema WHERE version=3").fetchone()
        db.execute(
            "CREATE TABLE bot_requests(id TEXT PRIMARY KEY,bot_id TEXT NOT NULL,work_id TEXT,revision INTEGER NOT NULL,"
            "question TEXT NOT NULL,choices TEXT NOT NULL,state TEXT NOT NULL,answer TEXT,created_at TEXT NOT NULL)"
        )
        db.executemany("INSERT INTO bot_requests VALUES(?,?,?,?,?,?,?,?,?)", [
            (original["id"], bot_id, None, 1, original["question"], "[]", "open", None, original["created_at"]),
            (restored_id, bot_id, None, 1, "回到旧版本后新增的问题？", '["仅年报"]', "open", None, original["created_at"]),
        ])

    for _ in range(2):
        view = client.get(path)
        view.raise_for_status()
        cards = {card["id"]: card for card in view.json()["attentions"]}
        assert cards[original["id"]] == original
        restored = cards[restored_id]
        assert restored["question"] == "回到旧版本后新增的问题？"
        assert restored["state"] == "open" and restored["choices"] == ["仅年报"]
    with service.connect() as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='bot_requests'").fetchone() is None


def test_rule_card_rejects_stale_version_and_only_applies_fresh_approval(client, tmp_path):
    service = BotService(tmp_path / "data", tmp_path / "memory")
    rules = RulesStore(service.memory_dir)
    rules.add("保留原规则", actor="user")
    target = rules.list_entries()[0].id
    rules.set_enabled(target, False, actor="user")
    rules.add("另一条规则", actor="user")
    untouched = rules.list_entries()[1]
    primary = client.get("/api/bots").json()["primary_bot_id"]

    def propose():
        service.send(primary, MessageInput(request_id=uuid4().hex, content="请拟好规则修改"))
        service.finish(service.claim("coordinate"), Action(kind="propose_rules", previous_rule=rules.list_entries()[0].text, proposed_rules="修订后规则"))
        return next(card for card in service.snapshot(primary)["attentions"] if card["kind"] == "rules")

    def approve(card):
        return client.post(f"/api/bots/{primary}/attentions/{card['id']}/resolve", json={
            "request_id": uuid4().hex, "expected_revision": card["revision"], "decision": "approve",
        })

    stale = propose()
    assert stale["payload"]["before"] == "保留原规则"
    rules.replace(target, "用户手动修改", actor="user")
    assert approve(stale).status_code == 409
    assert rules.list_entries()[0].text == "用户手动修改"
    fresh = propose()
    assert fresh["id"] != stale["id"]
    assert approve(fresh).status_code == 200
    updated, other = RulesStore(service.memory_dir).list_entries()
    assert updated.text == "修订后规则" and updated.id == target and not updated.enabled
    assert other == untouched


@pytest.mark.parametrize("deferred", [False, True])
def test_external_reminders_keep_private_details_in_the_workbench(client, tmp_path, monkeypatch, deferred):
    from trade_compass_agent.channels import gateway
    from trade_compass_agent.channels.base import IncomingMessage
    from trade_compass_agent.channels.inbound import IM_APPROVAL_REJECTION_NOTICE

    received = []

    def receive(request):
        received.append((request.url.host, json.loads(request.content)))
        return httpx.Response(200, json={"code": 0, "errcode": 0})

    async_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: async_client(transport=httpx.MockTransport(receive), **kw))
    monkeypatch.setenv("FEISHU_WEBHOOK_URL", "https://feishu.test/notify")
    monkeypatch.setenv("WECOM_WEBHOOK_URL", "https://wecom.test/notify")
    for name in ("FEISHU_WEBHOOK_SECRET", "FEISHU_APP_ID", "WECOM_BOT_ID", "WEBHOOK_NOTIFICATION_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(gateway, "get_gateway_adapters", lambda: {})
    monkeypatch.setattr(gateway, "_get_channel_agent", lambda: pytest.fail("card approval called the model"))

    service = BotService(tmp_path / "data", tmp_path / "memory")
    bot = client.post("/api/bots", json={
        "request_id": uuid4().hex, "name": "只在工作台可见的席位名称", "instructions": "研究我的策略",
    }).json()
    bot_id = bot["id"]
    path = f"/api/bots/{bot_id}"
    assert client.post(f"{path}/messages", json={"request_id": uuid4().hex, "content": "请拟好规则"}).status_code == 202
    with monkeypatch.context() as publication:
        if deferred:
            publication.setattr(BotService, "flush_outbox", lambda self: None)
        service.finish(service.claim("coordinate"), Action(kind="propose_rules", proposed_rules="只在工作台可见的规则正文"))
        view = client.get(path).json()
        card, = view["attentions"]
        assert view["bot"]["spec"]["name"] == "只在工作台可见的席位名称"
        assert card["payload"]["after"] == "只在工作台可见的规则正文"
        if deferred:
            assert len(received) == 0
            assert not any((message.get("metadata") or {}).get("attention_id") == card["id"]
                           for message in view["messages"])

        for platform in ("feishu_bot", "wecom_bot"):
            reply = asyncio.run(gateway.agent_message_handler(IncomingMessage(
                platform=platform, sender_id="external", sender_name="external", content="同意。", message_id="reply",
            )))
            assert reply == IM_APPROVAL_REJECTION_NOTICE
        assert client.get(path).json()["attentions"][0]["state"] == "open"
        assert client.post(f"{path}/attentions/{card['id']}/resolve", json={
            "request_id": uuid4().hex, "expected_revision": card["revision"], "decision": "reject",
        }).status_code == 200

    # A queued outcome keeps the original card link across restart.
    with service.connect(write=True) as db:
        service._publish(db, bot, "prior-outcome", "assistant", "只在工作台可见的结案回执",
                         attention_id=card["id"], notify=True)
    reopened = BotService(service.data_dir, service.memory_dir)
    reopened.flush_outbox()
    reopened.flush_outbox()
    latest = client.get(path).json()
    assert latest["attentions"][0]["state"] == "resolved"
    assert any(message["content"] == "只在工作台可见的结案回执" for message in latest["messages"])
    assert any(message["message_id"] == f"result:{card['run_id']}" for message in latest["messages"])

    assert [host for host, _ in received] == ["feishu.test", "wecom.test"] * (1 if deferred else 2)
    decision_title = "Norel · 待你决定"
    decision_body = "投资幕僚有一项待你决定的事项，请在已配对的手机或桌面端「我的 Bot」处理。"
    update_title = "Norel · 进展更新"
    update_body = "投资幕僚有一条新消息，请在已配对的手机或桌面端「我的 Bot」查看。"
    expected = [(update_title, update_body)]
    if not deferred:
        expected.insert(0, (decision_title, decision_body))
    for index, (title, body) in enumerate(expected):
        feishu, wecom = (payload for _, payload in received[index * 2:index * 2 + 2])
        assert feishu["card"]["header"]["title"]["content"] == title
        assert feishu["card"]["elements"] == [{"tag": "markdown", "content": body}]
        assert wecom["markdown"]["content"] == f"## {title}\n{body}"
    serialized = json.dumps(received, ensure_ascii=False)
    assert "只在工作台可见" not in serialized and card["id"] not in serialized


@pytest.mark.parametrize("configured_chat", ["", "oc_owner"])
def test_im_reminder_only_uses_configured_recipients(client, tmp_path, monkeypatch, configured_chat):
    pytest.importorskip("lark_oapi")
    from trade_compass_agent.channels import gateway
    from trade_compass_agent.channels.base import ChannelMessage
    from trade_compass_agent.channels.feishu import FeishuBotAdapter
    from trade_compass_agent.channels.subscriber_store import save_channel_subscribers
    from trade_compass_agent.channels.weixin import WeixinBotAdapter
    from trade_compass_agent.config import load_app_config
    from trade_compass_agent.ops.delivery import DeliveryRouter

    replies, pushes, personal, webhooks = [], [], [], []
    ok = SimpleNamespace(success=lambda: True)

    def reply(request):
        replies.append((request.message_id, json.loads(request.request_body.content)["text"]))
        return ok

    def create(request):
        pushes.append((request.request_body.receive_id, json.loads(request.request_body.content)["text"]))
        return ok

    async def send_personal(payload):
        personal.append(payload["msg"]["to_user_id"])
        return {"ret": 0}

    def receive(request):
        webhooks.append(json.loads(request.content))
        return httpx.Response(200)

    sdk = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
        message=SimpleNamespace(reply=reply, create=create),
    )))
    config = load_app_config()
    subscribers = config.data_dir / "channel_subscribers.json"
    save_channel_subscribers(subscribers, {"feishu": {"oc_prior_chat"}})
    monkeypatch.setenv("FEISHU_PUSH_CHAT_ID", configured_chat)
    monkeypatch.setenv("WEBHOOK_NOTIFICATION_URL", "https://example.test/explicit")
    for name in ("FEISHU_WEBHOOK_URL", "WECOM_WEBHOOK_URL", "WECOM_BOT_ID"):
        monkeypatch.delenv(name, raising=False)
    http_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: http_client(transport=httpx.MockTransport(receive), **kw))
    monkeypatch.setattr(gateway, "_active_gateway", None)
    monkeypatch.setattr(gateway, "_get_channel_agent", lambda: SimpleNamespace(
        run_turn=lambda text, *, session_id: SimpleNamespace(summary=f"普通回复：{text}（{session_id}）"),
    ))
    monkeypatch.setattr(FeishuBotAdapter, "_get_lark_client", lambda self: sdk)
    weixin = WeixinBotAdapter(str(tmp_path / "weixin.json"))
    weixin._subscriber_users.add("personal-contact")
    weixin._context_tokens["personal-contact"] = "fixture"
    monkeypatch.setattr(weixin, "_send_api_post", send_personal)

    def connect_gateway():
        feishu = FeishuBotAdapter("test-app", "fixture", subscribers_path=subscribers)
        daemon = gateway.GatewayDaemon(gateway.agent_message_handler)
        daemon.register(feishu)
        daemon.register(weixin)
        gateway.set_active_gateway(daemon)
        return feishu, daemon

    async def ordinary_group_chat(feishu, daemon):
        handled = asyncio.Event()

        async def dispatch(message):
            await daemon._dispatch(message)
            handled.set()

        feishu._main_loop = asyncio.get_running_loop()
        feishu._on_message = dispatch
        feishu._on_message_event(SimpleNamespace(event=SimpleNamespace(
            sender=SimpleNamespace(sender_id=SimpleNamespace(open_id="oc_sender")),
            message=SimpleNamespace(
                message_id="om_group", create_time="0", message_type="text",
                content='{"text":"你好"}', chat_id="oc_ordinary_group", chat_type="group",
            ),
        )))
        await asyncio.wait_for(handled.wait(), timeout=2)

    feishu, daemon = connect_gateway()
    asyncio.run(ordinary_group_chat(feishu, daemon))
    assert replies == [("om_group", "普通回复：你好（channel-feishu_bot-oc_sender）")]
    original_subscriptions = subscribers.read_bytes()

    service = BotService(config.data_dir, config.memory_dir)
    bot_id = client.get("/api/bots").json()["primary_bot_id"]
    path = f"/api/bots/{bot_id}"
    for number in (1, 2):
        received_before = len(webhooks)
        assert client.post(f"{path}/messages", json={"request_id": uuid4().hex, "content": "核对研究范围"}).status_code == 202
        service.finish(service.claim("coordinate"), Action(kind="ask_user", question=f"仅在工作台显示的范围 {number}？"))
        view = client.get(path).json()
        assert sum(card["state"] == "open" for card in view["attentions"]) == number
        assert len(webhooks) == received_before + 1
        assert webhooks[-1]["title"] == "Norel · 待你回复" and webhooks[-1]["metadata"] == {}
        assert "仅在工作台" not in webhooks[-1]["content"]
        assert pushes == [
            (configured_chat, f"**{webhook['title']}**\n\n{webhook['content']}")
            for webhook in webhooks if configured_chat
        ]
        assert personal == []
        service = BotService(config.data_dir, config.memory_dir)
        feishu, _ = connect_gateway()

    assert subscribers.read_bytes() == original_subscriptions
    legacy = DeliveryRouter(config).channel_router
    assert legacy.get_adapter("feishu").send_sync(ChannelMessage(content="普通任务结果"))
    assert set(pushes[-len(feishu.delivery_targets()):]) == {
        (chat, "普通任务结果") for chat in ("oc_prior_chat", "oc_ordinary_group", configured_chat) if chat
    }
    assert legacy.get_adapter("weixin").send_sync(ChannelMessage(content="普通任务结果"))
    assert personal == ["personal-contact"]


@pytest.mark.parametrize("stage", ["sources", "ledger", "after_ledger", "command"])
@pytest.mark.parametrize("edit", [True, False])
def test_rule_approval_recovers_only_committed_edits(client, tmp_path, monkeypatch, stage, edit):
    data, memory = tmp_path / "data", tmp_path / "memory"
    primary = client.get("/api/bots").json()["primary_bot_id"]
    service = BotService(data, memory)
    rules = RulesStore(memory)
    rules.add("保留原规则", actor="user")
    original = rules.list_entries()[0]
    service.send(primary, MessageInput(request_id=uuid4().hex, content="请拟好规则修改"))
    service.finish(service.claim("coordinate"), Action(
        kind="propose_rules", previous_rule=original.text if edit else None, proposed_rules="盘后核实成交",
    ))
    card = service.snapshot(primary)["attentions"][0]
    path = f"/api/bots/{primary}/attentions/{card['id']}/resolve"
    approve = dict(request_id=uuid4().hex, expected_revision=card["revision"], decision="approve")
    reject = {**approve, "request_id": uuid4().hex, "decision": "reject"}
    write = RulesStore._write_ledger

    def interrupt(*args, **kwargs):
        if stage == "after_ledger":
            write(*args, **kwargs)
        raise OSError("injected approval failure")

    with monkeypatch.context() as patch:
        if stage in {"ledger", "after_ledger"}:
            patch.setattr(RulesStore, "_write_ledger", interrupt)
        else:
            patch.setattr(BotService, "_store_sources" if stage == "sources" else "_remember", interrupt)
        with pytest.raises(OSError, match="injected approval failure"):
            client.post(path, json=approve)

    committed = stage in {"after_ledger", "command"}
    if committed:
        assert rules.list_entries()[-1].text == "盘后核实成交"
        # A later human edit must survive reconciliation of the earlier approval.
        rules.replace(original.id, "用户再次编辑", actor="user")
    else:
        assert rules.list_entries() == [original]
    version = rules.version()
    reopened = BotService(data, memory)
    cards = reopened.snapshot(primary)["attentions"]
    if not committed:
        assert cards[0]["state"] == "open"
        if edit:
            assert client.post(path, json=reject).status_code == 200
            assert client.post(path, json=approve).status_code == 409
            assert rules.list_entries() == [original]
            return
    else:
        assert not any(c["id"] == card["id"] and c["state"] == "open" for c in cards)
    response = client.post(path, json=approve)
    assert response.status_code == 200
    assert client.post(path, json=approve).json() == response.json()
    assert client.post(path, json=reject).status_code == 409
    assert len(rules.list_entries()) == (1 if edit else 2)
    if committed:
        assert rules.version() == version
        assert rules.list_entries()[0].text == "用户再次编辑"
    else:
        assert rules.list_entries()[-1].text == "盘后核实成交"
