from collections import deque
from contextlib import asynccontextmanager
import asyncio
from types import SimpleNamespace

import pytest

from trade_compass_agent.channels import gateway
from trade_compass_agent.channels.base import ChannelMessage
from trade_compass_agent.channels.inbound import IM_APPROVAL_REJECTION_NOTICE
from trade_compass_agent.channels.wecom import WecomBotAdapter


@asynccontextmanager
async def responder():
    web = pytest.importorskip("aiohttp.web")
    connections = asyncio.Queue()
    commands = asyncio.Queue()

    async def endpoint(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        await connections.put(socket)
        async for message in socket:
            await commands.put(message.json())
        return socket

    app = web.Application()
    app.router.add_get("/fixture", endpoint)
    server = web.AppRunner(app)
    await server.setup()
    await web.TCPSite(server, "127.0.0.1", 0).start()
    try:
        yield f"ws://127.0.0.1:{server.addresses[0][1]}/fixture", connections, commands
    finally:
        await server.cleanup()


async def get(queue):
    return await asyncio.wait_for(queue.get(), timeout=2)


def callback(request_id, message_id, text, *, group=False):
    body = {"msgid": message_id, "aibotid": "test-aibot", "chattype": "group" if group else "single",
            "from": {"userid": "test-member"}, "msgtype": "text", "text": {"content": text}}
    if group:
        body["chatid"] = "test-group"
    return {"cmd": "aibot_msg_callback", "headers": {"req_id": request_id}, "body": body}


async def accept(socket, frame, *, errcode=0):
    await socket.send_json({"headers": frame["headers"], "errcode": errcode})


def test_official_wecom_connection_routes_approval_and_normal_reply_with_provider_ack(monkeypatch):
    model_calls = []

    def run_turn(text, *, session_id):
        model_calls.append((text, session_id))
        return SimpleNamespace(summary="收到普通消息。")

    monkeypatch.setattr(gateway, "_get_channel_agent", lambda: SimpleNamespace(run_turn=run_turn))

    async def scene():
        async with responder() as (url, connections, commands):
            replies = asyncio.Queue()
            adapter = WecomBotAdapter("test-aibot", "local-fixture-secret", ws_url=url)
            daemon = gateway.GatewayDaemon(gateway.agent_message_handler)
            daemon.register(adapter)

            async def received(message):
                await daemon._dispatch(message)
                replies.put_nowait(message)

            task = asyncio.create_task(adapter.start_listening(received))
            try:
                socket, auth = await get(connections), await get(commands)
                assert auth["cmd"] == "aibot_subscribe"
                assert auth["body"] == {"bot_id": "test-aibot", "secret": "local-fixture-secret"}
                assert auth["headers"]["req_id"]
                assert not await adapter.send(ChannelMessage(content="验证前无法发送", metadata={"chat_id": "test-group"}))
                await accept(socket, auth)
                present = callback("approval-request", "approval-message", "同意", group=True)
                await socket.send_json(present)
                approval = await get(commands)
                assert approval["cmd"] == "aibot_respond_msg" and approval["headers"] == present["headers"]
                assert approval["body"]["msgtype"] == "stream"
                assert approval["body"]["stream"]["content"] == IM_APPROVAL_REJECTION_NOTICE
                assert approval["body"]["stream"]["finish"] is True
                assert not model_calls and replies.empty()
                await accept(socket, approval)
                assert (await get(replies)).metadata["chat_id"] == "test-group"

                await socket.send_json(present)
                chat = callback("chat-request", "regular-message", "你好，随便聊聊。")
                await socket.send_json(chat)
                normal = await get(commands)
                assert normal["headers"] == chat["headers"]
                assert normal["body"]["stream"]["content"] == "收到普通消息。"
                assert model_calls == [("你好，随便聊聊。", "channel-wecom_bot-test-member")]
                await accept(socket, normal)
                assert (await get(replies)).metadata["chat_type"] == "p2p"

                assert not await adapter.send(ChannelMessage(content="无接收方提醒"))
                assert commands.empty()
                direct = ChannelMessage(content="脱敏提醒", metadata={"user_id": "test-member"})
                pending = asyncio.create_task(asyncio.to_thread(adapter.send_sync, direct))
                send = await get(commands)
                assert send["cmd"] == "aibot_send_msg"
                assert send["body"] == {"chatid": "test-member", "msgtype": "markdown", "markdown": {"content": "脱敏提醒"}}
                assert not pending.done()
                await socket.send_json({"headers": {"req_id": "unrelated"}, "errcode": 0})
                await accept(socket, send, errcode=400)
                assert not await asyncio.wait_for(pending, timeout=2)

                pending = asyncio.create_task(adapter.send(direct))
                await accept(socket, await get(commands))
                assert await asyncio.wait_for(pending, timeout=2)
            finally:
                await adapter.stop_listening()
                await asyncio.wait_for(task, timeout=2)

    asyncio.run(scene())


def test_wecom_does_not_accept_an_unrelated_auth_ack():
    async def scene():
        async with responder() as (url, connections, commands):
            adapter = WecomBotAdapter("test-aibot", "local-fixture-secret", ws_url=url)
            received = deque()

            async def inbound(message):
                received.append(message)

            task = asyncio.create_task(adapter.start_listening(inbound))
            try:
                socket, auth = await get(connections), await get(commands)
                await socket.send_json({"headers": {"req_id": "unrelated"}, "errcode": 0})
                await socket.send_json(callback("before-auth", "ignored", "同意"))
                await accept(socket, auth, errcode=401)
                await asyncio.wait_for(task, timeout=2)
                assert not received
                assert not await adapter.send(ChannelMessage(content="拒绝后的提醒", metadata={"chat_id": "test-group"}))
            finally:
                await adapter.stop_listening()

    asyncio.run(scene())
