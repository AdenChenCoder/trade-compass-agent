"""WeCom (企业微信) channel adapter — webhook push + AI bot WebSocket bidirectional.

Supports two modes:
1. Webhook push: POST to WeCom group robot webhook
2. Bot bidirectional: WebSocket to wss://openws.work.weixin.qq.com (AI Bot gateway)

"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any
from uuid import uuid4

import httpx

from trade_compass_agent.channels.base import (
    ChannelAdapter,
    ChannelMessage,
    IncomingMessage,
)

logger = logging.getLogger(__name__)

_WECOM_WS_URL = "wss://openws.work.weixin.qq.com"
_HEARTBEAT_INTERVAL = 30  # seconds
_REQUEST_TIMEOUT = 10  # seconds
_DEDUP_WINDOW = 300  # seconds


class WecomWebhookAdapter(ChannelAdapter):
    """Push-only adapter using WeCom group robot webhook.

    Env vars:
    - WECOM_WEBHOOK_URL: Robot webhook URL (includes key param)
    """

    name = "wecom_webhook"

    def __init__(self, webhook_url: str | None = None) -> None:
        self.webhook_url = webhook_url or os.environ.get("WECOM_WEBHOOK_URL", "")

    async def send(self, message: ChannelMessage) -> bool:
        if not self.webhook_url:
            logger.warning("WeCom webhook URL not configured")
            return False

        payload = self._build_payload(message)
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(self.webhook_url, json=payload)
                if resp.status_code == 200:
                    body = resp.json()
                    if body.get("errcode") == 0:
                        return True
                    logger.warning("WeCom webhook error: %s", body.get("errmsg"))
                    return False
                logger.warning("WeCom webhook HTTP %d", resp.status_code)
                return False
        except Exception as exc:
            logger.error("WeCom webhook send failed: %s", exc)
            return False

    def _build_payload(self, message: ChannelMessage) -> dict[str, Any]:
        """Build WeCom markdown message payload."""
        content = message.content
        if message.title:
            content = f"## {message.title}\n{content}"

        return {
            "msgtype": "markdown",
            "markdown": {"content": content},
        }


class WecomBotAdapter(ChannelAdapter):
    """Bidirectional WeCom AI Bot via WebSocket gateway.

    Connects to wss://openws.work.weixin.qq.com and authenticates via
    aibot_subscribe. Supports DM + group messaging.

    Env vars:
    - WECOM_BOT_ID: AI Bot ID
    - WECOM_SECRET: AI Bot Secret
    """

    name = "wecom_bot"

    def __init__(
        self,
        bot_id: str | None = None,
        secret: str | None = None,
        ws_url: str | None = None,
    ) -> None:
        self.bot_id = bot_id or os.environ.get("WECOM_BOT_ID", "")
        self.secret = secret or os.environ.get("WECOM_SECRET", "")
        self.ws_url = ws_url or os.environ.get("WECOM_WEBSOCKET_URL", _WECOM_WS_URL)
        self._on_message: Any = None
        self._ws: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._running = False
        self._acks: dict[str, asyncio.Future[bool]] = {}
        self._handlers: set[asyncio.Task] = set()
        self._seen: dict[str, float] = {}  # msg dedup

    async def send(self, message: ChannelMessage) -> bool:
        """Send on the authenticated connection and wait for the provider's result."""
        if not self._ws or asyncio.get_running_loop() is not self._loop:
            return False
        reply_id = message.metadata.get("wecom_req_id")
        if isinstance(reply_id, str) and reply_id:
            return await self._request("aibot_respond_msg", {
                "msgtype": "stream",
                "stream": {"id": uuid4().hex, "finish": True, "content": message.content},
            }, request_id=reply_id)
        if message.reply_to or message.metadata.get("reply_msg_id"):
            return False
        target = message.metadata.get("chat_id") or message.metadata.get("user_id")
        if not isinstance(target, str) or not target.strip():
            logger.warning("WeCom bot: no target for proactive message")
            return False
        return await self._request("aibot_send_msg", {
            "chatid": target,
            "msgtype": "markdown",
            "markdown": {"content": message.content},
        })

    def send_sync(self, message: ChannelMessage) -> bool:
        loop = self._loop
        if loop is None or not loop.is_running():
            return False
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            return False
        operation = self.send(message)
        try:
            future = asyncio.run_coroutine_threadsafe(operation, loop)
        except RuntimeError:
            operation.close()
            return False
        try:
            return future.result(timeout=_REQUEST_TIMEOUT + 1)
        except TimeoutError:
            future.cancel()
            return False

    async def start_listening(self, on_message: Any = None) -> None:
        """Connect to WeCom WebSocket gateway and listen for messages.

        This method blocks while the connection is alive.
        """
        self._on_message = on_message
        self._running = True

        try:
            import aiohttp
        except ImportError:
            logger.error("aiohttp not installed; WeCom bot requires: pip install aiohttp")
            return

        if not self.bot_id or not self.secret:
            logger.error("WECOM_BOT_ID / WECOM_SECRET not set")
            return

        logger.info("WeCom bot: connecting to %s", self.ws_url)

        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(self.ws_url) as ws:
                if not await self._subscribe(ws):
                    logger.error("WeCom bot: subscription failed")
                    return
                self._ws = ws
                self._loop = asyncio.get_running_loop()
                logger.info("WeCom bot: connected and subscribed")
                heartbeat = asyncio.create_task(self._heartbeat_loop(ws))
                try:
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            self._handle_frame(msg.data)
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
                finally:
                    self._ws = None
                    self._loop = None
                    for ack in self._acks.values():
                        if not ack.done():
                            ack.set_result(False)
                    self._acks.clear()
                    tasks = (heartbeat, *self._handlers)
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)

    async def stop_listening(self) -> None:
        self._running = False
        if self._ws is not None:
            await self._ws.close()
        logger.info("WeCom bot: disconnected")

    async def _subscribe(self, ws) -> bool:
        request_id = f"aibot_subscribe-{uuid4().hex}"
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT):
                await ws.send_json({"cmd": "aibot_subscribe", "headers": {"req_id": request_id},
                                    "body": {"bot_id": self.bot_id, "secret": self.secret}})
                while True:
                    frame = await ws.receive_json()
                    if isinstance(frame, dict) and not frame.get("cmd") and self._request_id(frame) == request_id:
                        return self._acknowledged(frame)
        except (OSError, RuntimeError, TypeError, ValueError):
            return False

    async def _heartbeat_loop(self, ws) -> None:
        consecutive_failures = 0
        while self._running and self._ws is ws:
            await asyncio.sleep(_HEARTBEAT_INTERVAL)
            consecutive_failures = 0 if await self._request("ping") else consecutive_failures + 1
            if consecutive_failures >= 2:
                logger.warning("WeCom bot: missed heartbeat acknowledgements")
                await ws.close()
                return

    @staticmethod
    def _request_id(frame: dict) -> str:
        headers = frame.get("headers")
        identifier = headers.get("req_id") if isinstance(headers, dict) else None
        return identifier if isinstance(identifier, str) else ""

    @staticmethod
    def _acknowledged(frame: dict) -> bool:
        code = frame.get("errcode")
        return type(code) is int and code == 0

    def _handle_frame(self, raw: str) -> None:
        try:
            frame = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(frame, dict):
            return
        request_id = self._request_id(frame)
        if frame.get("cmd") == "aibot_msg_callback":
            self._handle_message(request_id, frame.get("body"))
        elif not frame.get("cmd") and (ack := self._acks.get(request_id)) is not None and not ack.done():
            ack.set_result(self._acknowledged(frame))

    def _handle_message(self, request_id: str, body) -> None:
        if not self._on_message or not request_id or not isinstance(body, dict) or body.get("msgtype") != "text":
            return
        text = body.get("text")
        sender = body.get("from")
        content = text.get("content") if isinstance(text, dict) else None
        user_id = sender.get("userid") if isinstance(sender, dict) else None
        message_id = body.get("msgid")
        if not all(isinstance(value, str) and value.strip() for value in (content, user_id, message_id)):
            return
        channel = body.get("chattype")
        chat_id = body.get("chatid", "")
        if channel not in ("group", "single") or (channel == "group" and not (isinstance(chat_id, str) and chat_id.strip())):
            return
        if self._is_duplicate(message_id):
            return
        incoming = IncomingMessage(
            platform="wecom_bot",
            sender_id=user_id,
            sender_name=user_id,
            content=content.strip(),
            message_id=message_id,
            metadata={
                "user_id": user_id,
                "chat_id": chat_id if channel == "group" else "",
                "chat_type": "group" if channel == "group" else "p2p",
                "reply_msg_id": message_id,
                "wecom_req_id": request_id,
            },
        )
        task = asyncio.create_task(self._on_message(incoming))
        self._handlers.add(task)
        task.add_done_callback(self._handlers.discard)

    async def _request(self, cmd: str, body: dict | None = None, *, request_id: str = "") -> bool:
        ws = self._ws
        identifier = request_id or f"{cmd}-{uuid4().hex}"
        if ws is None or identifier in self._acks:
            return False
        ack = asyncio.get_running_loop().create_future()
        self._acks[identifier] = ack
        frame = {"cmd": cmd, "headers": {"req_id": identifier}}
        if body is not None:
            frame["body"] = body
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT):
                await ws.send_json(frame)
                return await ack
        except (OSError, RuntimeError):
            logger.warning("WeCom bot: %s did not receive an acknowledgement", cmd)
            return False
        finally:
            if self._acks.get(identifier) is ack:
                self._acks.pop(identifier)

    def _is_duplicate(self, msg_id: str) -> bool:
        now = time.time()
        cutoff = now - _DEDUP_WINDOW
        self._seen = {k: v for k, v in self._seen.items() if v > cutoff}
        if msg_id in self._seen:
            return True
        self._seen[msg_id] = now
        return False
