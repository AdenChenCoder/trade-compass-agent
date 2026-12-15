from __future__ import annotations

from unittest.mock import MagicMock, patch

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import trade_compass_agent.channels.gateway as gateway_mod
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.channels.base import IncomingMessage
from trade_compass_agent.channels.gateway import _get_channel_agent, agent_message_handler
from trade_compass_agent.channels.inbound import IM_APPROVAL_REJECTION_NOTICE


def test_get_channel_agent_resolves_agent_loop():
    gateway_mod._channel_agent = None
    fake_loop = MagicMock()
    with patch("trade_compass_agent.runtime.loop.AgentLoop") as mock_cls:
        mock_cls.from_config.return_value = fake_loop
        agent = _get_channel_agent()
        assert agent is fake_loop
        mock_cls.from_config.assert_called_once()
    gateway_mod._channel_agent = None


def test_agent_message_handler_no_name_error():
    gateway_mod._channel_agent = None
    fake_loop = MagicMock()
    fake_loop.run_turn.return_value = MagicMock(summary="ok")
    with patch.object(gateway_mod, "_get_channel_agent", return_value=fake_loop):
        reply = asyncio.run(
            agent_message_handler(
                IncomingMessage(
                    platform="feishu_bot",
                    sender_id="u1",
                    sender_name="u1",
                    content="hi",
                    message_id="m1",
                )
            )
        )
    assert reply == "ok"
    session_id = fake_loop.run_turn.call_args.kwargs["session_id"]
    assert session_id == "channel-feishu_bot-u1"


@pytest.mark.parametrize("text", ["同意。", "「同意」！", "我同意。", "不同意。", "批红", "撤单！"])
def test_im_approval_reply_does_not_require_a_pending_card_or_model(monkeypatch, text):
    def unavailable(*args, **kwargs):
        pytest.fail("an explicit approval reply looked up account state or opened a model")

    monkeypatch.setattr(gateway_mod, "_get_channel_agent", unavailable)
    monkeypatch.setattr("trade_compass_agent.config.load_app_config", unavailable)
    for platform in ("feishu_bot", "wecom_bot"):
        received = []

        async def send(reply):
            received.append(reply)
            return True

        gateway = gateway_mod.GatewayDaemon(on_message=agent_message_handler)
        gateway.register(SimpleNamespace(name=platform, send=send))
        incoming = IncomingMessage(platform, "fixture", "fixture", text, "reply-id", metadata={"chat_id": "test-room"})
        asyncio.run(gateway._dispatch(incoming))
        reply, = received
        assert reply.content == IM_APPROVAL_REJECTION_NOTICE
        assert reply.metadata == incoming.metadata and reply.reply_to == incoming.message_id


@pytest.mark.parametrize(("kind", "expired", "blocked"), [
    ("skill", False, True), ("delegation", False, True),
    ("question", False, True), ("question", True, False),
])
def test_ambiguous_im_ack_requires_a_current_pending_card(client, tmp_path, monkeypatch, kind, expired, blocked):
    service = BotService(tmp_path / "data", tmp_path / "memory")
    bot_id = service.ensure_primary_bot()
    expiry = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat() if expired else None
    with service.connect(write=True) as db:
        service._insert_attention(
            db, service._bot(db, bot_id), work_id=None, run_id=None, kind=kind,
            dedupe_key="fixture-review", title="待审", question="请确认", choices=[], expires_at=expiry,
        )
    before = client.get(f"/api/bots/{bot_id}").json()
    fake = MagicMock()
    fake.run_turn.return_value.summary = "保留普通会话"
    monkeypatch.setattr(gateway_mod, "_get_channel_agent", lambda: fake)
    message = IncomingMessage("wecom_bot", "fixture", "fixture", "好的。", "reply-id")
    assert asyncio.run(agent_message_handler(message)) == (IM_APPROVAL_REJECTION_NOTICE if blocked else "保留普通会话")
    assert fake.run_turn.call_count == (0 if blocked else 1)
    current = client.get(f"/api/bots/{bot_id}").json()
    assert current["attentions"] == before["attentions"] and current["messages"] == before["messages"]
    assert not (tmp_path / "data" / "paper_trades.jsonl").exists()


def test_plain_channel_research_can_quote_approval_without_becoming_a_reply(monkeypatch):
    fake = MagicMock()
    fake.run_turn.return_value.summary = "投票说明"
    monkeypatch.setattr(gateway_mod, "_get_channel_agent", lambda: fake)
    question = "请解释投票统计中「同意」的含义。"
    message = IncomingMessage("feishu_bot", "fixture", "fixture", question, "question-id")
    assert asyncio.run(agent_message_handler(message)) == "投票说明"
    fake.run_turn.assert_called_once_with(question, session_id="channel-feishu_bot-fixture")
