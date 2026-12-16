from dataclasses import replace
from datetime import datetime, timedelta, timezone
import asyncio
import base64
import json
import secrets
from types import SimpleNamespace
from uuid import uuid4

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives import hashes
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
import http_ece
import pytest
import requests

from trade_compass_agent.config import AppConfig, MobileConfig
from trade_compass_agent.mobile.api import COOKIE, create_mobile_app
from trade_compass_agent.mobile.identity import load_or_create_identity
from trade_compass_agent.mobile.pairing import DeviceStore
from trade_compass_agent.mobile.push import PushStore, validate_subscription
from trade_compass_agent.mobile.tls import browser_tls
from trade_compass_agent.runtime.session import SessionStore, SessionMessageRecord

ORIGIN = 'https://computer.example:19705'
HEADERS = {'Origin': ORIGIN, 'X-Compass-PWA': '1'}


@pytest.fixture
def pwa(tmp_path, monkeypatch):
    config = AppConfig(data_dir=tmp_path / 'data', memory_dir=tmp_path / 'memory',
                       mobile=MobileConfig(True, '127.0.0.1', 19705, ORIGIN))
    monkeypatch.setenv('TRADE_COMPASS_DATA_DIR', str(config.data_dir))
    monkeypatch.setenv('TRADE_COMPASS_MEMORY_DIR', str(config.memory_dir))
    identity = load_or_create_identity(config.data_dir / 'mobile')
    devices = DeviceStore(config.data_dir / 'mobile')
    app = create_mobile_app(config, devices, identity)
    browser = TestClient(app, base_url=ORIGIN)
    from trade_compass_agent.web.app import create_app
    local_app = create_app()
    local_app.state.mobile_service = SimpleNamespace(running=True, config=config, identity=identity,
        devices=devices, port=19705, push=app.state.web_push)
    local = TestClient(local_app, client=('127.0.0.1', 1000))
    return config, identity, devices, browser, local


def pair_browser(pwa):
    _, _, _, browser, local = pwa
    invite = local.post('/api/mobile/pairing/invitations').json()
    result = browser.post('/mobile/v1/browser/claim', headers=HEADERS,
                          json={'invitation': invite['invitation'], 'name': 'iPhone PWA'})
    assert result.status_code == 202
    assert 'verification_code' not in result.json()
    device = next(d for d in local.get('/api/mobile/devices').json()['devices'] if d['device_id'] == result.json()['device_id'])
    assert local.post(f"/api/mobile/devices/{device['device_id']}/approve",
                      json={'verification_code': device['verification_code']}).status_code == 200
    return device


@pytest.mark.parametrize("case", ["pending", "answered", "expired", "outcome"])
def test_bot_worker_delivers_current_attention_or_result_without_stale_reminders(pwa, monkeypatch, case):
    from trade_compass_agent.bots.models import Action
    from trade_compass_agent.bots.store import BotService
    from trade_compass_agent.mobile import task_push
    from trade_compass_agent.ops.notifications import JsonNotificationStore

    config, identity, devices, phone, desktop = pwa
    device = pair_browser(pwa)
    monkeypatch.setattr(BotService, "_notify_external_im_reminder", lambda *args, **kwargs: None)
    private, auth, data = subscription()
    assert phone.post("/mobile/v1/push/subscription", json=data, headers=HEADERS).status_code == 200
    assert phone.post("/mobile/v1/push/tasks", json={"enabled": True}, headers=HEADERS).status_code == 200
    old_push = phone.app.state.web_push
    service = BotService(config.data_dir, config.memory_dir)
    primary = desktop.get("/api/bots").json()["primary_bot_id"]
    path = f"/api/bots/{primary}"
    assert desktop.post(f"{path}/messages", json={
        "request_id": uuid4().hex, "content": "核对私有的证券研究条件",
    }).status_code == 202
    expires = datetime.now(timezone.utc) + timedelta(minutes=5)
    service.finish(service.claim("coordinate"), Action(
        kind="ask_user", question="证券 000001 的 10.37 元条件是否按原笔记？", expires_at=expires,
    ), config=config)
    card, = desktop.get(path).json()["attentions"]
    source = JsonNotificationStore(config.data_dir / "notifications.jsonl")
    original_event, = source.events()
    assert original_event["event_id"].startswith(f"bot-attention:{card['id']}:result:")
    old_push.tasks.reconcile(source.events(), devices)
    queued = old_push.status(device["device_id"])["last_task"]
    assert queued["status"] == "queued"

    if case in {"answered", "outcome"}:
        reply = desktop.post(f"{path}/attentions/{card['id']}/resolve", json={
            "request_id": uuid4().hex, "expected_revision": card["revision"], "decision": "answer", "answer": "按原笔记",
        })
        assert reply.status_code == 200
        if case == "outcome":
            with service.connect(write=True) as db:
                service._publish(db, service.get(primary), f"settled:{card['id']}", "assistant",
                                 "已经处理，保留原卡和原结论。", attention_id=card["id"], notify=True)
            service.flush_outbox()

    before = desktop.get(path).json()
    saved = source.events()
    reopened_app = create_mobile_app(config, devices, identity)
    reopened = TestClient(reopened_app, base_url=ORIGIN)
    push = reopened_app.state.web_push
    assert push.public_key == old_push.public_key
    reopened.cookies.set(COOKIE, phone.cookies.get(COOKIE))
    worker_now = expires.timestamp() + 1 if case == "expired" else expires.timestamp() - 17
    monkeypatch.setattr(task_push, "time", SimpleNamespace(time=lambda: worker_now))
    monkeypatch.setattr(task_push, "load_app_config", lambda: config)
    deliveries = []

    def decode(value):
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

    def post(_session, url, **kwargs):
        assert url == data["endpoint"] and kwargs["allow_redirects"] is False
        headers = kwargs["headers"]
        assert headers["Content-Encoding"] == "aes128gcm"
        scheme, fields = headers["Authorization"].split(" ", 1)
        token = dict(field.strip().split("=", 1) for field in fields.split(","))
        assert scheme == "vapid" and token["k"] == push.public_key
        header, claims, signature_text = token["t"].split(".")
        signature = decode(signature_text)
        public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), decode(token["k"]))
        public.verify(encode_dss_signature(int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")),
                      f"{header}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
        signed_claims = json.loads(decode(claims))
        assert signed_claims["aud"] == "https://web.push.apple.com" and signed_claims["sub"] == ORIGIN
        payload = json.loads(http_ece.decrypt(kwargs["data"], private_key=private, auth_secret=auth,
                                             version="aes128gcm"))
        deliveries.append((payload, headers))
        response = requests.Response()
        response.status_code = 201
        return response

    monkeypatch.setattr(requests.Session, "post", post)

    class StopAfterTick:
        stopped = False

        def is_set(self):
            return self.stopped

        async def wait(self):
            self.stopped = True

    for _ in range(3):
        asyncio.run(task_push.run_task_push(push, devices, config, StopAfterTick()))

    last = reopened.get("/mobile/v1/push", headers=HEADERS).json()
    if case in {"pending", "outcome"}:
        assert len(deliveries) == 1
        (payload, headers), = deliveries
        assert payload == {"id": payload["id"], "kind": "bot_attention", "title": "Norel Bot 消息",
                           "body": "投资幕僚有一条新消息。打开 Norel 查看。"}
        assert headers["Topic"] == payload["id"]
        assert last["last_task"]["status"] == "accepted" and last["last_task"]["received_at"] is None
        if case == "pending":
            assert headers["ttl"] == "17" and payload["id"] == queued["id"]
        else:
            assert payload["id"] != queued["id"] and headers["ttl"] == "3600"
        destination = f"/mobile/v1/bots/notification/{payload['id']}"
        assert TestClient(reopened_app, base_url=ORIGIN).get(destination, headers=HEADERS).status_code == 401
        assert reopened.get(destination, headers=HEADERS).json() == {"bot_id": primary, "attention_id": card["id"]}
        assert reopened.post("/mobile/v1/push/received", json={"id": payload["id"]}, headers=HEADERS).status_code == 200
        assert reopened.get("/mobile/v1/push", headers=HEADERS).json()["last_task"]["received_at"] is not None
    else:
        assert len(deliveries) == 0
        assert last["last_task"]["status"] == ("expired" if case == "expired" else "cancelled")
        assert last["subscribed"] and last["tasks_enabled"]
    assert source.events() == saved
    after = desktop.get(path).json()
    assert after["messages"] == before["messages"] and after["attentions"] == before["attentions"]


@pytest.mark.parametrize('kind', ['standing_decision', 'do_not_do'])
def test_decision_pause_and_resume_keep_the_original_card_and_history(pwa, monkeypatch, kind):
    from trade_compass_agent.bots.models import Action, MessageInput
    from trade_compass_agent.bots.store import BotService

    config, _, _, phone, desktop = pwa
    monkeypatch.setattr(BotService, '_notify_external_im_reminder', lambda *args, **kwargs: None)
    service = BotService(config.data_dir, config.memory_dir)
    bot = desktop.get('/api/bots').json()['primary_bot_id']
    path = f'/api/bots/{bot}'

    def suggest(text):
        service.send(bot, MessageInput(request_id=uuid4().hex, content=text))
        service.finish(service.claim('coordinate'), Action(kind='ask_user', question=text, dedupe_key='observe-window'), config=config)

    def acknowledge(card, **fields):
        result = desktop.post(f'{path}/attentions/{card["id"]}/resolve', json={
            'request_id': uuid4().hex, 'expected_revision': card['revision'], 'decision': 'answer', 'answer': '采用 20 日', **fields,
        })
        assert result.status_code == 200
        service.finish(service.claim('coordinate'), Action(kind='reply', text='已记录。'), config=config)
        return result.json()

    suggest('观察窗口用多少个交易日？')
    first, = desktop.get(path).json()['attentions']
    original = acknowledge(first, **{
        'record_decision': {'kind': kind, 'scope_type': 'attention_key', 'scope_value': 'observe-window', 'user_quote': '观察窗口采用 20 个交易日'},
        **({'decision': 'reject'} if kind == 'do_not_do' else {}),
    })['decision_record']
    suggest('这次仍按多少个交易日观察？')
    assert len(desktop.get(path).json()['attentions']) == 1

    mobile_decision = f'/mobile/v1/bots/decisions/{original["id"]}'
    desktop_decision = f'/api/bots/decisions/{original["id"]}'
    pause = {'request_id': uuid4().hex, 'expected_revision': original['revision'], 'enabled': False}
    assert phone.patch(mobile_decision, json=pause, headers=HEADERS).status_code == 401
    pair_browser(pwa)
    paused = phone.patch(mobile_decision, json=pause, headers=HEADERS)
    assert paused.status_code == 200 and paused.json()['enabled'] is False
    assert paused.json()['origin_attention_id'] == first['id']
    assert desktop.patch(desktop_decision, json={**pause, 'request_id': uuid4().hex, 'enabled': True}).status_code == 409

    service = BotService(config.data_dir, config.memory_dir)
    suggest('重新确认观察窗口。')
    after_pause = desktop.get(path).json()
    live, = [card for card in after_pause['attentions'] if card['state'] == 'open']
    assert live['id'] != first['id']
    acknowledge(live)

    resume = {'request_id': uuid4().hex, 'expected_revision': paused.json()['revision'], 'enabled': True}
    active = desktop.patch(desktop_decision, json=resume)
    assert active.status_code == 200 and active.json()['enabled'] is True
    assert phone.patch(mobile_decision, json=pause, headers=HEADERS).json() == paused.json()
    service = BotService(config.data_dir, config.memory_dir)
    suggest('后续复用同一个观察窗口吗？')
    result = desktop.get(path).json()
    assert {card['id'] for card in result['attentions']} == {first['id'], live['id']}
    assert phone.get(f'/mobile/v1/bots/{bot}', headers=HEADERS).json()['decisions'] == result['decisions'] == [active.json()]
    with service.connect() as db:
        history = [json.loads(row[0]) for row in db.execute(
            'SELECT payload FROM bot_events WHERE kind=? AND bot_id=? ORDER BY created_at', ('attention_suppressed', bot))]
    assert [item['decision_revision'] for item in history] == [original['revision'], active.json()['revision']]
    assert {item['origin_attention_id'] for item in history} == {first['id']}


def test_bot_receipt_requires_the_exact_published_message_and_current_bot(pwa, monkeypatch):
    from trade_compass_agent.bots.models import CreateBot
    from trade_compass_agent.bots.store import BotService

    config, _, _, phone, desktop = pwa
    bot = desktop.get('/api/bots').json()['primary_bot_id']
    service = BotService(config.data_dir, config.memory_dir)
    create_request = uuid4().hex
    other = service.create(CreateBot(name='另一席', instructions='只看隔离记录', request_id=create_request))['id']
    web_path = f'/api/bots/{bot}'
    mobile_path = f'/mobile/v1/bots/{bot}'
    waiting = uuid4().hex
    params = {'message_request_id': waiting}
    assert phone.get(mobile_path, params=params, headers=HEADERS).status_code == 401
    pair_browser(pwa)
    assert 'message_receipt' not in desktop.get(web_path).json()
    assert 'message_receipt' not in phone.get(mobile_path, headers=HEADERS).json()

    def views():
        web = desktop.get(web_path, params=params).json()
        mobile = phone.get(mobile_path, params=params, headers=HEADERS).json()
        assert mobile['message_receipt'] == web['message_receipt']
        assert mobile['messages'] == web['messages']
        return web

    first_request = uuid4().hex
    text = '两条消息使用同一段文字。'
    first = desktop.post(f'{web_path}/messages', json={'request_id': first_request, 'content': text})
    assert first.status_code == 202
    assert views()['message_receipt'] is None
    assert desktop.get(web_path, params={'message_request_id': create_request}).json()['message_receipt'] is None
    assert desktop.get(f'/api/bots/{other}', params={'message_request_id': first_request}).json()['message_receipt'] is None
    assert phone.get(f'/mobile/v1/bots/{other}', params={'message_request_id': first_request}, headers=HEADERS).json()['message_receipt'] is None

    with monkeypatch.context() as patch:
        patch.setattr(BotService, 'flush_outbox', lambda _self: None)
        second = phone.post(f'{mobile_path}/messages', headers=HEADERS, json={'request_id': waiting, 'content': text})
        assert second.status_code == 202
        assert views()['message_receipt'] is None

    BotService(config.data_dir, config.memory_dir).flush_outbox()
    final = views()
    assert final['message_receipt'] == {'request_id': waiting, 'message_id': second.json()['message_id']}
    assert [item['message_id'] for item in final['messages']] == [first.json()['message_id'], second.json()['message_id']]
    assert final['runs'] == []
    assert views()['cursor'] == final['cursor']


def test_bot_rejects_corrupt_png_without_saving_any_message_or_source(pwa):
    import base64
    import io
    from PIL import Image

    _, _, _, browser, desktop = pwa
    pair_browser(pwa)
    bot_id = desktop.get('/api/bots').json()['primary_bot_id']
    buffer = io.BytesIO()
    Image.new('RGB', (2, 2), 'white').save(buffer, format='PNG')
    original = buffer.getvalue()
    # Keep the PNG recognizable but invalidate an image-data checksum.
    damaged = bytearray(original)
    offset = original.index(b'IDAT')
    size = int.from_bytes(original[offset - 4:offset], 'big')
    damaged[offset + 4 + size] ^= 1
    source = {'name': '截图.png', 'media_type': 'image/png', 'content': base64.b64encode(damaged).decode()}
    body = {'request_id': 'upload-screenshot', 'content': '核对附件', 'sources': [source]}
    mobile_path = f'/mobile/v1/bots/{bot_id}/messages'
    rejected = browser.post(mobile_path, json=body, headers=HEADERS)
    assert rejected.status_code == 422
    assert rejected.json()['detail'] == '请上传有效的静态 PNG、JPEG 或 WebP 图片'
    snapshot = desktop.get(f'/api/bots/{bot_id}').json()
    assert snapshot['messages'] == snapshot['sources'] == []

    source['content'] = base64.b64encode(original).decode()
    accepted = browser.post(mobile_path, json=body, headers=HEADERS)
    assert accepted.status_code == 202
    _, source_id = accepted.json()['source_ids']
    result = desktop.get(f'/api/bots/{bot_id}/sources/{source_id}/original')
    assert result.status_code == 200 and result.content == original
    assert browser.get(f'/mobile/v1/bots/{bot_id}/sources/{source_id}', headers=HEADERS).json()['authority'] == 'evidence'


def test_large_bot_attachment_limit_requires_the_paired_same_origin_route(pwa, monkeypatch):
    config, identity, devices, browser, desktop = pwa
    bot_id = desktop.get('/api/bots').json()['primary_bot_id']
    source = {'name': '研究笔记.txt', 'content': 'quoted evidence. ' * 6000}
    body = {'request_id': 'large-bot-attachment', 'content': '请核对附件', 'sources': [source]}
    path = f'/mobile/v1/bots/{bot_id}/messages'

    assert browser.post(path, json=body, headers=HEADERS).status_code == 413
    device = pair_browser(pwa)
    assert browser.post('/mobile/v1/sessions', json=body, headers=HEADERS).status_code == 413
    cross_site = {**HEADERS, 'Origin': 'https://another.test'}
    assert browser.post(path, json=body, headers=cross_site).status_code == 403
    monkeypatch.setenv('TRADE_COMPASS_MAX_REQUEST_BYTES', str(80 * 1024))
    assert browser.post(path, json=body, headers=HEADERS).status_code == 413
    monkeypatch.delenv('TRADE_COMPASS_MAX_REQUEST_BYTES', raising=False)
    accepted = browser.post(path, json=body, headers=HEADERS)
    assert accepted.status_code == 202
    _, source_id = accepted.json()['source_ids']
    assert desktop.get(f'/api/bots/{bot_id}/sources/{source_id}/original').text == source['content']

    # A bearer client (including native and peer transports) keeps the existing limit.
    token = secrets.token_urlsafe(32)
    invite = desktop.post('/api/mobile/pairing/invitations').json()
    peer = devices.claim(invite['invitation'], '小请求通道', token)
    devices.verify(peer['device_id'], devices.lookup(token)['verification_code'])
    direct = TestClient(create_mobile_app(config, devices, identity), base_url=ORIGIN)
    assert direct.post(path, json=body, headers={'Authorization': f'Bearer {token}'}).status_code == 413
    devices.revoke(device['device_id'])
    assert browser.post(path, json={**body, 'request_id': 'after-device-revoked'}, headers=HEADERS).status_code == 413
    assert len(desktop.get(f'/api/bots/{bot_id}').json()['messages']) == 1


def subscription():
    key = ec.generate_private_key(ec.SECP256R1())
    auth = secrets.token_bytes(16)
    def encode(data):
        return base64.urlsafe_b64encode(data).rstrip(b'=').decode()
    data = {'endpoint': 'https://web.push.apple.com/Q/test-device', 'keys': {
        'p256dh': encode(key.public_key().public_bytes(serialization.Encoding.X962,
                                                     serialization.PublicFormat.UncompressedPoint)),
        'auth': encode(auth)}}
    return key, auth, data


def test_workbench_reads_current_report_evidence_after_restart(pwa, monkeypatch):
    from trade_compass_agent.bots.models import Action, MessageInput
    from trade_compass_agent.bots.store import BotService

    monkeypatch.setattr(BotService, "_notify_external_im_reminder", lambda *args, **kwargs: None)
    config, identity, devices, browser, desktop = pwa
    pair_browser(pwa)
    bot = desktop.get("/api/bots").json()["primary_bot_id"]
    service = BotService(config.data_dir, config.memory_dir)

    def start(title):
        service.send(bot, MessageInput(request_id=uuid4().hex, content=title))
        service.finish(service.claim("coordinate"), Action(kind="start_work", title=title, objective=title))
        return service.claim("work")

    def finish(claim, body, category=None):
        verification = None
        if category is not None:
            verification = {"report": "partial", "execution": "completed", "data": "insufficient",
                            "status": "incomplete", "findings": [{"category": category, "message": body}]}
        service.finish(claim, Action(kind="finish_work", text=body), degraded=verification is not None,
                       verification=verification)

    partial = start("集中度核对")
    finish(partial, "分钟行情已过期，集中度暂不可核实。可用现金仍可查。", "data")
    failed = start("分析审阅")
    finish(failed, "事实审阅尚未完成。", "review")
    old = start("旧报告")
    finish(old, "已保存旧报告。")

    update = start("重新核对集中度")
    finish(update, "前次缺报价。", "review")
    work = update["work"]
    resumed = browser.post(f"/mobile/v1/bots/{bot}/control", headers=HEADERS, json={
        "action": "resume_work", "target_id": work["id"], "expected_revision": work["revision"],
        "request_id": uuid4().hex,
    })
    assert resumed.status_code == 200
    finish(service.claim("work", work_id=work["id"]), "新行情已核实。")

    reopened = TestClient(create_mobile_app(config, DeviceStore(config.data_dir / "mobile"), identity), base_url=ORIGIN)
    reopened.cookies.set(COOKIE, browser.cookies.get(COOKIE))
    desktop_view = desktop.get(f"/api/bots/{bot}").json()
    phone_view = reopened.get(f"/mobile/v1/bots/{bot}", headers=HEADERS).json()
    assert desktop_view["work"] == phone_view["work"] and desktop_view["messages"] == phone_view["messages"]
    records = {row["id"]: row for row in phone_view["work"]}
    assert records[partial["work"]["id"]]["state"] == "completed"
    assert records[partial["work"]["id"]]["evidence_state"] == "partial"
    assert "分钟行情已过期" in records[partial["work"]["id"]]["outcome"]
    assert records[failed["work"]["id"]]["state"] == "failed"
    assert all("evidence_state" not in records[item["work"]["id"]] for item in (failed, old, update))
    assert records[work["id"]]["outcome"] == "新行情已核实。"


def test_browser_pairing_cookie_history_restart_and_revoke(pwa):
    config, identity, devices, browser, local = pwa
    assert browser.get('/phone/').status_code == 200
    manifest = browser.get('/phone/manifest.webmanifest').json()
    assert manifest['name'] == manifest['short_name'] == 'Norel'
    assert manifest['id'] == manifest['scope'] == './'
    assert manifest['display'] == 'standalone'
    assert manifest['start_url'] == './'
    assert browser.get('/phone/sw.js').headers['cache-control'] == 'no-store'
    assert local.get('/api/mobile/status').json()['pwa_url'] == ORIGIN + '/mobile/'
    assert browser.get('/mobile/').content == browser.get('/phone/').content
    assert browser.get('/mobile/manifest.webmanifest').json() == manifest
    assert browser.get('/mobile/sw.js').headers['cache-control'] == 'no-store'
    assert browser.get('/mobile/', headers={'Host': 'evil.example'}).status_code == 403
    assert browser.get('/mobile/v1/push').status_code == 401
    assert browser.get('/api/config').status_code == 404
    invite = local.post('/api/mobile/pairing/invitations').json()
    response = browser.post('/mobile/v1/browser/claim', headers=HEADERS,
                            json={'invitation': invite['invitation'], 'name': 'iPhone'})
    cookie = response.headers['set-cookie']
    assert all(flag in cookie for flag in ('HttpOnly', 'Secure', 'SameSite=strict', 'Path=/'))
    secret = browser.cookies.get(COOKIE)
    assert secret not in response.text
    assert browser.get('/mobile/v1/sessions').status_code == 403
    assert 'verification_code' not in response.json()
    device = next(d for d in local.get('/api/mobile/devices').json()['devices'] if d['device_id'] == response.json()['device_id'])
    local.post(f"/api/mobile/devices/{device['device_id']}/approve",
               json={'verification_code': device['verification_code']})
    session = SessionStore(config.data_dir / 'agent_sessions').create()
    SessionStore(config.data_dir / 'agent_sessions').append(session, SessionMessageRecord(role='user', content='同一份原始会话'))
    endpoint = f'/agent/sessions/{session.session_id}/messages'
    assert browser.get('/mobile/v1/sessions/' + session.session_id + '/messages').json() == local.get('/api' + endpoint).json()
    restored = TestClient(create_mobile_app(config, DeviceStore(config.data_dir / 'mobile'), identity), base_url=ORIGIN)
    restored.cookies.update(browser.cookies)
    assert restored.get('/mobile/v1/browser/connection').json()['connected'] is True
    assert restored.get('/mobile/v1/sessions').status_code == 200
    assert restored.get('/mobile/v1/push').status_code == 200
    local.delete(f"/api/mobile/devices/{device['device_id']}")
    assert restored.get('/mobile/v1/sessions').status_code == 401
    assert secret.encode() not in devices.path.read_bytes()


def test_cookie_csrf_host_and_unapproved_push_boundaries(pwa):
    _, _, devices, browser, _ = pwa
    invite = devices.create_invitation()
    body = {'invitation': invite['invitation'], 'name': 'Browser'}
    assert browser.post('/mobile/v1/browser/claim', json=body).status_code == 403
    assert browser.post('/mobile/v1/browser/claim', json=body,
                        headers={**HEADERS, 'Origin': 'https://evil.example'}).status_code == 403
    assert browser.post('/mobile/v1/browser/claim', json=body,
                        headers={**HEADERS, 'Host': 'evil.example'}).status_code == 403
    assert browser.post('/mobile/v1/browser/claim', json=body, headers=HEADERS).status_code == 202
    assert browser.post('/mobile/v1/push/test', headers=HEADERS).status_code == 403
    assert browser.post('/mobile/v1/push/tasks', headers=HEADERS, json={'enabled': True}).status_code == 403
    assert browser.post('/mobile/v1/browser/forget').status_code == 403
    assert browser.get('/mobile/v1/sessions', headers={'Host': 'evil.example'}).status_code == 403
    assert browser.get('/mobile/v1/sessions', headers={'Sec-Fetch-Site': 'cross-site'}).status_code == 403
    assert browser.post('/mobile/v1/browser/forget', headers=HEADERS).status_code == 200
    assert browser.get('/mobile/v1/browser/connection').json()['connected'] is False


def test_task_reminders_need_explicit_authorized_opt_in(pwa):
    _, _, _, browser, local = pwa
    pair_browser(pwa)
    assert browser.post('/mobile/v1/push/tasks', headers=HEADERS, json={'enabled': True}).status_code == 409
    browser.post('/mobile/v1/push/subscription', headers=HEADERS, json=subscription()[2])
    assert browser.get('/mobile/v1/push').json()['tasks_enabled'] is False
    assert browser.post('/mobile/v1/push/tasks', json={'enabled': True}).status_code == 403
    assert browser.post('/mobile/v1/push/tasks', headers=HEADERS, json={'enabled': True}).json()['tasks_enabled']
    assert local.get('/api/mobile/devices').json()['devices'][0]['push']['tasks_enabled'] is True
    assert browser.post('/mobile/v1/push/tasks', headers=HEADERS, json={'enabled': False}).json()['tasks_enabled'] is False
    assert browser.get('/mobile/v1/push').json()['subscribed'] is True
    browser.post('/mobile/v1/push/tasks', headers=HEADERS, json={'enabled': True})
    browser.post('/mobile/v1/push/unsubscribe', headers=HEADERS)
    assert browser.get('/mobile/v1/push').json()['tasks_enabled'] is False


def test_real_webpush_encryption_acceptance_ack_and_revocation(pwa, monkeypatch):
    config, _, _, browser, local = pwa
    device = pair_browser(pwa)
    private, auth, data = subscription()
    assert browser.post('/mobile/v1/push/subscription', json=data, headers=HEADERS).status_code == 200
    sent = []
    def post(_session, url, **kwargs):
        assert url == data['endpoint']
        assert kwargs['allow_redirects'] is False
        assert kwargs['timeout'] == 10
        assert kwargs['headers']['Authorization'].startswith('vapid ')
        assert kwargs['headers']['Content-Encoding'] == 'aes128gcm'
        payload = http_ece.decrypt(kwargs['data'], private_key=private, auth_secret=auth, version='aes128gcm')
        sent.append(json.loads(payload))
        response = requests.Response()
        response.status_code = 201
        return response
    monkeypatch.setattr(requests.Session, 'post', post)
    endpoint = f"/api/mobile/devices/{device['device_id']}/push/test"
    response = local.post(endpoint)
    assert response.json()['status'] == 'accepted'
    assert len(sent) == 1
    assert sent[0]['title'] == 'Norel 连接测试'
    state = browser.get('/mobile/v1/push').json()
    assert state['last_test']['received_at'] is None
    assert browser.post('/mobile/v1/push/received', json={'id': sent[0]['id']}, headers=HEADERS).status_code == 200
    assert browser.get('/mobile/v1/push').json()['last_test']['received_at'] is not None
    assert local.post(endpoint).status_code == 429
    restored = PushStore(config.data_dir / 'mobile', ORIGIN)
    assert restored.public_key == state['public_key']
    assert restored.status(device['device_id'])['subscribed'] is True
    assert restored.path.stat().st_mode & 0o777 == 0o600
    assert restored.key_path.stat().st_mode & 0o777 == 0o600
    other = config.data_dir / 'other-computer'
    other.mkdir()
    assert restored.public_key != PushStore(other, ORIGIN).public_key
    local.delete(f"/api/mobile/devices/{device['device_id']}")
    assert local.post(endpoint).status_code == 403
    assert browser.post('/mobile/v1/push/test', headers=HEADERS).status_code == 401
    assert len(sent) == 1


@pytest.mark.parametrize('endpoint', ['http://web.push.apple.com/x', 'https://127.0.0.1/x',
    'https://web.push.apple.com.evil.com/x', 'https://web.push.apple.com:8443/x',
    'https://user:password@web.push.apple.com/x', 'https://web.push.apple.com/x#fragment'])
def test_push_subscription_rejects_nonvendor_targets(endpoint):
    from fastapi import HTTPException
    _, _, data = subscription()
    with pytest.raises(HTTPException):
        validate_subscription({**data, 'endpoint': endpoint})


def test_push_expired_subscription_is_removed_without_leaking_provider_response(pwa, monkeypatch):
    _, _, _, browser, local = pwa
    device = pair_browser(pwa)
    _, _, data = subscription()
    browser.post('/mobile/v1/push/subscription', json=data, headers=HEADERS)
    def post(*args, **kwargs):
        response = requests.Response()
        response.status_code = 410
        response._content = b'private vendor diagnostic'
        return response
    monkeypatch.setattr(requests.Session, 'post', post)
    response = local.post(f"/api/mobile/devices/{device['device_id']}/push/test")
    assert response.json()['status'] == 'expired'
    assert 'private' not in response.text
    assert browser.get('/mobile/v1/push').json()['subscribed'] is False


def test_external_tls_requires_complete_matching_valid_configuration(tmp_path):
    identity = load_or_create_identity(tmp_path / 'mobile')
    private = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'computer.example')])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(private.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1)).add_extension(x509.SubjectAlternativeName([
            x509.DNSName('computer.example')]), critical=False).sign(private, hashes.SHA256()))
    certfile, keyfile = tmp_path / 'cert.pem', tmp_path / 'key.pem'
    certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile.write_bytes(private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                             serialization.NoEncryption()))
    config = MobileConfig(True, '127.0.0.1', 19705, ORIGIN, str(certfile), str(keyfile))
    current, _ = browser_tls(config, identity)
    assert current.computer_id == identity.computer_id
    assert current.certificate_sha256 != identity.certificate_sha256
    for invalid in [replace(config, tls_keyfile=''), replace(config, public_origin='http://computer.example:19705'),
                    replace(config, public_origin='https://other.example:19705'),
                    replace(config, public_origin='https://computer.example:443')]:
        with pytest.raises(ValueError):
            browser_tls(invalid, identity)
    relay = replace(config, public_origin='https://computer.example', tls_relay=True)
    relayed, _ = browser_tls(relay, identity)
    assert relayed.computer_id == identity.computer_id
    assert relayed.certificate_sha256 == current.certificate_sha256
    for invalid in [replace(relay, host='0.0.0.0'), replace(relay, host='192.0.2.1'),
                    replace(relay, tls_keyfile=''), replace(relay, public_origin='https://other.example'),
                    replace(relay, public_origin='http://computer.example'),
                    replace(relay, public_origin='https://computer.example:8443'),
                    MobileConfig(tls_relay=True, host='127.0.0.1')]:
        with pytest.raises(ValueError):
            browser_tls(invalid, identity)


def claim_for_code(pwa):
    _, _, _, browser, local = pwa
    invite = local.post('/api/mobile/pairing/invitations').json()
    assert 'verification_code' not in invite
    result = browser.post('/mobile/v1/browser/claim', headers=HEADERS,
                          json={'invitation': invite['invitation'], 'name': '我的手机'})
    assert result.status_code == 202
    assert 'verification_code' not in result.json()
    phone_status = browser.get('/mobile/v1/pairing/status').json()
    assert 'verification_code' not in phone_status
    assert phone_status['status'] == 'pending'
    device = next(d for d in local.get('/api/mobile/devices').json()['devices']
                  if d['device_id'] == result.json()['device_id'])
    return device


def test_phone_enters_private_desktop_code_and_continues_original_history(pwa):
    config, _, _, browser, local = pwa
    device = claim_for_code(pwa)
    code = device['verification_code']
    secret = browser.cookies.get(COOKIE)
    store = SessionStore(config.data_dir / 'agent_sessions')
    session = store.create()
    store.append(session, SessionMessageRecord(role='user', content='配对前的原始会话'))
    body = {'verification_code': code}
    assert browser.get('/mobile/v1/sessions').status_code == 403
    assert browser.post('/mobile/v1/pairing/verify', json=body).status_code == 403
    assert browser.post('/mobile/v1/pairing/verify', headers={**HEADERS, 'Origin': 'https://evil.example'}, json=body).status_code == 403
    assert browser.post('/mobile/v1/pairing/verify', headers=HEADERS, json={**body, 'device_id': 'another-phone'}).status_code == 422
    wrong = f'{(int(code) + 1) % 1_000_000:06d}'
    assert browser.post('/mobile/v1/pairing/verify', headers=HEADERS, json={'verification_code': wrong}).status_code == 409
    assert browser.get('/mobile/v1/sessions').status_code == 403
    assert browser.post('/mobile/v1/pairing/verify', headers=HEADERS, json=body).json() == {'status': 'approved'}
    assert browser.post('/mobile/v1/pairing/verify', headers=HEADERS, json=body).status_code == 200
    assert 'verification_code' not in browser.get('/mobile/v1/pairing/status').json()
    assert browser.cookies.get(COOKIE) == secret
    path = f'/sessions/{session.session_id}/messages'
    assert browser.get('/mobile/v1' + path).json() == local.get('/api/agent' + path).json()
    assert local.get('/api/mobile/devices').json()['devices'][0]['status'] == 'approved'
    local.delete(f"/api/mobile/devices/{device['device_id']}")
    assert browser.post('/mobile/v1/pairing/verify', headers=HEADERS, json=body).status_code == 401


def test_wrong_code_limit_survives_restart_and_cannot_be_reset_by_refresh(pwa):
    config, identity, _, browser, local = pwa
    device = claim_for_code(pwa)
    wrong = f"{(int(device['verification_code']) + 1) % 1_000_000:06d}"
    for remaining in [4, 3]:
        response = browser.post('/mobile/v1/pairing/verify', headers=HEADERS, json={'verification_code': wrong})
        assert response.status_code == 409 and str(remaining) in response.json()['detail']
    restored = TestClient(create_mobile_app(config, DeviceStore(config.data_dir / 'mobile'), identity), base_url=ORIGIN)
    restored.cookies.update(browser.cookies)
    for remaining in [2, 1]:
        assert restored.get('/mobile/v1/pairing/status').json()['status'] == 'pending'
        response = restored.post('/mobile/v1/pairing/verify', headers=HEADERS, json={'verification_code': wrong})
        assert response.status_code == 409 and str(remaining) in response.json()['detail']
    assert '次数过多' in restored.post('/mobile/v1/pairing/verify', headers=HEADERS, json={'verification_code': wrong}).json()['detail']
    assert restored.post('/mobile/v1/pairing/verify', headers=HEADERS, json={'verification_code': device['verification_code']}).status_code == 401
    assert restored.get('/mobile/v1/sessions').status_code == 401
    assert local.get('/api/mobile/devices').json()['devices'][0]['status'] == 'revoked'


def test_expired_and_legacy_pending_codes_cannot_self_approve(pwa, monkeypatch):
    import sqlite3
    config, _, devices, browser, local = pwa
    device = claim_for_code(pwa)
    with sqlite3.connect(devices.path) as conn:
        # Emulate a pre-upgrade pending row, whose code was sent to the phone.
        conn.execute('DELETE FROM pairing_attempts WHERE device_id = ?', (device['device_id'],))
    restored = DeviceStore(config.data_dir / 'mobile')
    response = browser.post('/mobile/v1/pairing/verify', headers=HEADERS, json={'verification_code': device['verification_code']})
    assert response.status_code == 409
    assert restored.list_devices()[0]['status'] == 'pending'
    # The original desktop-only approval contract remains available for old clients.
    assert local.post(f"/api/mobile/devices/{device['device_id']}/approve", json={'verification_code': device['verification_code']}).status_code == 200
    assert browser.get('/mobile/v1/sessions').status_code == 200
    browser.post('/mobile/v1/browser/forget', headers=HEADERS)
    next_device = claim_for_code(pwa)
    monkeypatch.setattr('trade_compass_agent.mobile.pairing.time.time', lambda: next_device['expires_at'] + 1)
    assert browser.post('/mobile/v1/pairing/verify', headers=HEADERS, json={'verification_code': next_device['verification_code']}).status_code == 401


def test_concurrent_guesses_do_not_bypass_attempt_limit(pwa):
    from concurrent.futures import ThreadPoolExecutor
    from trade_compass_agent.mobile.pairing import PairingError
    _, _, devices, _, _ = pwa
    device = claim_for_code(pwa)
    wrong = f"{(int(device['verification_code']) + 1) % 1_000_000:06d}"
    def guess(_):
        with pytest.raises(PairingError):
            devices.verify(device['device_id'], wrong)
    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(guess, range(8)))
    assert devices.list_devices()[0]['status'] == 'revoked'
    with pytest.raises(PairingError):
        devices.verify(device['device_id'], device['verification_code'])


def test_browser_creation_requires_same_origin_and_approved_device(pwa):
    config, _, _, browser, local = pwa
    assert browser.post('/mobile/v1/sessions', headers=HEADERS).status_code == 401
    pair_browser(pwa)
    assert browser.post('/mobile/v1/sessions').status_code == 403
    assert browser.post('/mobile/v1/sessions', headers={**HEADERS, 'Origin': 'https://evil.example'}).status_code == 403
    assert not list((config.data_dir / 'agent_sessions').glob('*.jsonl'))
    created = browser.post('/mobile/v1/sessions', headers=HEADERS)
    assert created.status_code == 200
    sid = created.json()['session_id']
    assert local.get(f'/api/agent/sessions/{sid}/messages').json()['messages'] == []
