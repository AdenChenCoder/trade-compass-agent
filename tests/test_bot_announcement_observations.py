from dataclasses import replace
from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from trade_compass_agent.bots import announcement_alerts, announcement_observations, announcement_review, observations, runtime, store
from trade_compass_agent.bots.decisions import DecisionCreateInput
from trade_compass_agent.bots.models import Action, ControlInput, ResolveAttentionInput
from trade_compass_agent.bots.runtime import BotSupervisor
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.config import AppConfig
from trade_compass_agent.data import announcements
from trade_compass_agent.domain import AccountKind, PaperTrade
from trade_compass_agent.mobile.api import create_mobile_app
from trade_compass_agent.mobile.identity import load_or_create_identity
from trade_compass_agent.mobile.pairing import DeviceStore
from trade_compass_agent.portfolio import JsonPaperPortfolio
from trade_compass_agent.web import bots_api


def notice(key, *, day="2026-12-02", symbol="000001", title=None, categories=()):
    return {
        "art_code": f"AN{key:018d}", "notice_date": day + " 00:00:00",
        "title": title or f"公告 {key}", "codes": [{"stock_code": symbol}],
        "columns": [{"column_code": code} for code in categories],
    }


@pytest.fixture
def scene(tmp_path, monkeypatch, client):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="auto")
    provider = SimpleNamespace(at=datetime(2026, 12, 2, 2, tzinfo=timezone.utc), rows=[notice(1)], calls=[], fail=False, on_page=None)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return provider.at.astimezone(tz)

    def page(symbol, *, size, page, markets):
        assert markets == "SHA,SZA,BJA"
        provider.calls.append((symbol, page))
        if provider.fail:
            raise OSError("private network message")
        if provider.on_page:
            provider.on_page(symbol)
        rows = provider.rows[symbol] if isinstance(provider.rows, dict) else provider.rows
        return {"list": rows[(page - 1) * size:page * size], "total_hits": len(rows),
                "page_index": page, "page_size": size}

    monkeypatch.setattr(announcements, "announcement_page", page)
    for module in (announcement_alerts, announcement_observations, announcement_review, observations, runtime, store):
        monkeypatch.setattr(module, "datetime", Clock)
    service = BotService(config.data_dir, config.memory_dir)
    monkeypatch.setattr(bots_api, "service", lambda: service)
    return service, service.ensure_primary_bot(), provider, config


def holding_card(service, client, bot_id, account=None, *, review=False):
    assert client.post(f"/api/bots/{bot_id}/messages", json={
        "request_id": uuid4().hex, "content": "观察模拟持仓股票的重大公告",
    }).status_code == 202
    service.finish(service.claim("coordinate"), Action(kind="create_responsibility", responsibility={
        "objective": "观察模拟持仓股票的重大公告",
        "trigger": {"kind": "holding_announcements", "account": account, "review_documents": review},
    }))
    return next(card for card in service.snapshot(bot_id)["attentions"] if card["state"] == "open")


def record_holding(ledger, provider, symbol, account=AccountKind.MIXED, *, side="buy"):
    ledger.record(PaperTrade(
        symbol=symbol, account=account, side=side, quantity=100, price=10.0,
        reason="固定验收持仓", timestamp=provider.at - (timedelta(days=1) if side == "buy" else timedelta()),
    ))


def test_holding_rule_tracks_current_stocks_and_preserves_uncertain_source(scene, client):
    service, bot_id, provider, config = scene
    ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    provider.rows = {"000001": [notice(1)], "600519": [notice(10, symbol="600519")]}
    card = holding_card(service, client, bot_id)
    assert card["payload"]["trigger"] == {"kind": "holding_announcements", "account": None}
    tick(service, config, provider)
    assert provider.calls == []
    approve(service, bot_id, card)
    tick(service, config, provider)
    assert service.why(bot_id)["rules"][0]["holding_scope"] == {"state": "empty", "symbols": 0, "covered": 0}
    assert not provider.calls

    record_holding(ledger, provider, "000001")
    record_holding(ledger, provider, "000001", AccountKind.SHORT_STOCK)
    record_holding(ledger, provider, "510300", AccountKind.ETF_ROTATION)
    record_holding(ledger, provider, "600519")
    tick(service, config, provider)
    assert provider.calls == [("000001", 1), ("600519", 1)]
    assert service.why(bot_id)["rules"][0]["holding_scope"] == {"state": "holding", "symbols": 2, "covered": 2}
    assert not [event for event in service.events(bot_id) if event["kind"] == "announcement"]
    before = service.snapshot(bot_id)

    provider.rows["000001"] = [
        notice(2, categories=("001002006004",), title="关于签订重大合同的公告"),
        notice(3, categories=("001002008",), title="重大事项公告"),
        notice(4, categories=("001002003001002",), title="关于召开股东大会的通知"),
        notice(3, categories=("001002003001002",), title="重大事项公告"),
        notice(1),
    ]
    provider.rows["600519"].insert(0, notice(11, symbol="600519", categories=("001002003004002",)))
    reopened = BotService(config.data_dir, config.memory_dir)
    tick(reopened, config, provider)
    replay = client.get(f"/api/bots/{bot_id}/why").json()
    full = replay["records"]
    entry = next(r for r in full if r["outcome"] == "announcement_added")
    items = entry["evidence"]["announcements"]
    assert [item["classification"] for item in items] == ["candidate", "unclassified", "routine"]
    assert items[0]["categories"] == ["重大合同"] and items[1]["title"] == "重大事项公告"
    assert entry["notified_at"] is None and entry["analyzed_at"] is None
    assert any(r["outcome"] == "announcement_routine_only" for r in full)
    by_event = client.get(f"/api/bots/{bot_id}/why", params={"event": items[1]["event_id"]}).json()
    assert by_event["records"] == [entry]
    assert reopened.read_source(bot_id, items[1]["source_id"])["authority"] == "evidence"
    assert reopened.snapshot(bot_id)["messages"] == before["messages"]
    assert reopened.snapshot(bot_id)["attentions"] == before["attentions"]
    assert reopened.claim("coordinate") is None and reopened.claim("work") is None

    record_holding(ledger, provider, "600519", side="sell")
    calls_before = len(provider.calls)
    tick(reopened, config, provider)
    assert provider.calls[calls_before:] == [("000001", 1)]
    record_holding(ledger, provider, "600519")
    provider.rows["600519"].insert(0, notice(12, symbol="600519"))
    tick(reopened, config, provider)
    assert any(r["outcome"] == "announcement_baseline" and r["evidence"].get("symbol") == "600519"
               for r in reopened.why(bot_id)["records"][:2])
    assert not any(e["payload"].get("article_id") == notice(12)["art_code"] for e in reopened.events(bot_id))


def test_holding_replay_distinguishes_pending_coverage_outage_and_recovery(scene, client, monkeypatch):
    service, bot_id, provider, config = scene
    ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    record_holding(ledger, provider, "000001")
    record_holding(ledger, provider, "600519")
    provider.rows = {"000001": [notice(1)], "600519": []}

    def replay():
        response = client.get(f"/api/bots/{bot_id}/why")
        assert response.status_code == 200
        return response.json()

    def coverage():
        return replay()["rules"][0]["source_coverage"]

    card = holding_card(service, client, bot_id)
    assert "东方财富公告" in card["question"]
    assert "最近披露日" in card["question"]
    assert replay()["rules"] == [] and not provider.calls
    approve(service, bot_id, card)
    announcement_observations._sync_holding_scopes(service, ledger.path, provider.at)
    pending = {"symbol": "600519", "state": "pending"}
    checked = {"symbol": "000001", "state": "checked"}
    assert coverage() == {
        "source": "东方财富公告", "stocks": [{"symbol": "000001", "state": "pending"}, pending],
    }
    assert not provider.calls
    tick(service, config, provider)
    assert provider.calls == [("000001", 1), ("600519", 1)]
    assert replay()["rules"][0]["holding_scope"] == {"state": "holding", "symbols": 2, "covered": 1}
    assert coverage()["stocks"] == [
        checked, {**pending, "state": "unconfirmed", "reason": "announcement_coverage_unconfirmed"},
    ]
    provider.rows["600519"] = [notice(10, symbol="600519")]
    tick(service, config, provider)
    both_checked = [checked, {"symbol": "600519", "state": "checked"}]
    assert coverage()["stocks"] == both_checked

    def fail_one_symbol(symbol):
        if symbol == "600519":
            raise OSError("private diagnostics")

    provider.on_page = fail_one_symbol
    tick(service, config, provider, minutes=60)
    assert replay()["rules"][0]["holding_scope"] == {"state": "holding", "symbols": 2, "covered": 2}
    outage = [checked, {**pending, "state": "unconfirmed", "reason": "announcement_unavailable"}]
    assert coverage()["stocks"] == outage

    # A missed wake followed by a rest day leaves the latest source result intact.
    provider.at += timedelta(days=3)
    calls_before = list(provider.calls)
    reopened = BotService(config.data_dir, config.memory_dir)
    monkeypatch.setattr(bots_api, "service", lambda: reopened)
    tick(reopened, config, provider, minutes=0)
    assert provider.calls == calls_before
    assert any(r["evidence"].get("reason") == "missed_announcement_check" for r in replay()["records"])
    assert coverage()["stocks"] == outage

    provider.at += timedelta(days=2)
    provider.on_page = None
    tick(reopened, config, provider)
    assert coverage()["stocks"] == both_checked
    record_holding(ledger, provider, "600519", side="sell")
    tick(reopened, config, provider)
    assert coverage()["stocks"] == [checked]
    record_holding(ledger, provider, "600519")
    announcement_observations._sync_holding_scopes(reopened, ledger.path, provider.at)
    assert coverage()["stocks"] == [checked, pending]
    tick(reopened, config, provider)
    assert coverage()["stocks"] == both_checked
    assert not [event for event in reopened.events(bot_id) if event["kind"] == "announcement"]
    assert reopened.claim("coordinate") is None and reopened.claim("work") is None


def test_holding_account_scope_recovers_from_gaps_and_rejects_late_result(scene, client):
    service, bot_id, provider, config = scene
    card = holding_card(service, client, bot_id, "short_stock")
    approve(service, bot_id, card)
    ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    record_holding(ledger, provider, "000001", AccountKind.SHORT_STOCK)
    record_holding(ledger, provider, "600519")
    tick(service, config, provider)
    assert provider.calls == [("000001", 1)]
    good_ledger = ledger.path.read_bytes()
    ledger.path.write_bytes(b"damaged")
    provider.rows = [notice(2), notice(1)]
    tick(service, config, provider)
    view = service.why(bot_id)
    assert view["rules"][0]["holding_scope"] == {"state": "unavailable", "symbols": 1, "covered": 1}
    assert "source_coverage" not in view["rules"][0]
    assert view["records"][0]["evidence"]["reason"] == "holding_ledger_unavailable"
    assert provider.calls == [("000001", 1)]
    ledger.path.write_bytes(good_ledger)
    provider.fail = True
    tick(service, config, provider)
    assert service.why(bot_id)["records"][0]["evidence"]["reason"] == "announcement_unavailable"
    provider.fail = False
    tick(service, config, provider)
    result, = [e for e in service.events(bot_id) if e["kind"] == "announcement"]
    assert result["payload"]["article_id"] == notice(2)["art_code"]

    provider.rows = [notice(3), notice(2), notice(1)]
    control = next(r for r in service.why(bot_id)["rules"] if r["condition"]["kind"] == "holding_announcements")

    def withdraw(_):
        service.control(bot_id, ControlInput(action="end_responsibility", target_id=control["id"],
                                             request_id=uuid4().hex, expected_revision=service.get(bot_id)["revision"]))

    provider.on_page = withdraw
    tick(service, config, provider)
    assert service.why(bot_id)["rules"] == []
    assert [e for e in service.events(bot_id) if e["kind"] == "announcement"] == [result]


@pytest.mark.parametrize(("review", "card_expected"), [
    ({"kind": "unsupported"}, False),
    ({"kind": "announcement", "symbol": "600519"}, False),
    ({"kind": "announcement", "symbol": "000001"}, True),
])
def test_coordinator_checks_notice_scope_and_binds_card_to_observation(scene, client, monkeypatch, review, card_expected):
    service, bot_id, _, config = scene
    user_message = "请观察平安银行 000001 的所有新增公告，只记在回放。" if card_expected else "只提醒贵州茅台的重大公告。"
    assert client.post(f"/api/bots/{bot_id}/messages", json={"request_id": uuid4().hex, "content": user_message}).status_code == 202
    transcript = "每条重大公告我都会立即推送。"
    action = Action(kind="create_responsibility", responsibility={
        "objective": transcript, "trigger": {"kind": "announcement", "symbol": "000001"},
    })

    def fake_loop(config, *, bot_context, **_):
        def run(*args, **kwargs):
            bot_context.action = action
            return SimpleNamespace(interrupted=False, summary=transcript, degraded=False, verification={})
        return SimpleNamespace(run_turn=run)

    def scope_check(config, text, instructions, cancelled):
        assert text == user_message
        assert "只返回一个 JSON 对象" in instructions
        assert not cancelled()
        return review

    monkeypatch.setattr(runtime.AgentLoop, "from_config", fake_loop)
    monkeypatch.setattr(runtime.BotExecutor, "_review_user_request", staticmethod(scope_check))
    runtime.BotExecutor(config, service).execute(service.claim("coordinate"))
    snapshot = service.snapshot(bot_id)
    assert transcript not in snapshot["messages"][-1]["content"]
    if card_expected:
        card, = snapshot["attentions"]
        assert card["payload"]["objective"] == "观察 000001 的全部新增公告"
        assert "记入观察回放" in card["question"]
    else:
        assert snapshot["attentions"] == [] and snapshot["work"] == []
        assert "只记在回放" in snapshot["messages"][-1]["content"]
    assert snapshot["responsibilities"] == []


def test_coordinator_submits_holding_notice_scope_inside_responsibility(scene, client, monkeypatch):
    service, bot_id, _, config = scene
    user_message = "请持续观察中线模拟账户持仓的重大公告，核对 PDF 正文，只放进回放。"
    assert client.post(f"/api/bots/{bot_id}/messages", json={
        "request_id": uuid4().hex, "content": user_message,
    }).status_code == 202
    trigger = {"kind": "holding_announcements", "account": "mid_term", "review_documents": True}

    def fake_loop(config, *, bot_context, **_):
        schema = next(item["function"]["parameters"] for item in bot_context.schemas if item["function"]["name"] == "bot_decide")
        assert "objective 和 trigger" in schema["properties"]["responsibility"]["description"]

        def run(prompt, **_):
            assert "responsibility.trigger（kind=holding_announcements）" in prompt
            with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
                bot_context.execute("bot_decide", {"kind": "create_responsibility", "trigger": trigger}, None)
            assert bot_context.action is None
            bot_context.execute("bot_decide", {
                "kind": "create_responsibility", "responsibility": {"objective": user_message, "trigger": trigger},
            }, None)
            return SimpleNamespace(interrupted=False, summary="请确认观察范围。", degraded=False, verification={})

        return SimpleNamespace(run_turn=run)

    def scope_check(config, text, instructions, cancelled):
        assert text == user_message and "只返回一个 JSON 对象" in instructions and not cancelled()
        assert "全部本机模拟账户或未指定单一账户时，account 保持 null" in instructions
        assert '返回 {"kind":"holding_announcements","account":null,"review_documents":true}' in instructions
        return trigger

    monkeypatch.setattr(runtime.AgentLoop, "from_config", fake_loop)
    monkeypatch.setattr(runtime.BotExecutor, "_review_user_request", staticmethod(scope_check))
    runtime.BotExecutor(config, service).execute(service.claim("coordinate"))
    snapshot = client.get(f"/api/bots/{bot_id}").json()
    card, = snapshot["attentions"]
    assert card["payload"]["trigger"] == trigger and card["state"] == "open"
    assert snapshot["responsibilities"] == [] and snapshot["work"] == []


@pytest.mark.parametrize(("message", "proposed", "reviewed", "expected"), [
    ("盯着我的持仓重大公告", {}, {"review_documents": True}, {"account": None, "review_documents": True}),
    ("只记短线模拟账户的新增公告列表，不读正文。",
     {"account": "short_stock", "review_documents": True},
     {"account": "short_stock", "review_documents": False}, {"account": "short_stock"}),
    ("盯着我的持仓重大公告，只记在回放。请给我批红确认卡。", {}, {}, None),
    ("只观察中线模拟账户当前持仓股的重大公告。",
     {"account": "short_stock"}, {"account": "mid_term", "review_documents": True}, None),
])
def test_holding_card_uses_verified_review_depth_only_for_same_account(scene, client, monkeypatch,
                                                                    message, proposed, reviewed, expected):
    service, bot_id, provider, config = scene
    assert client.post(f"/api/bots/{bot_id}/messages", json={
        "request_id": uuid4().hex, "content": message,
    }).status_code == 202

    def fake_loop(config, *, bot_context, **_):
        def run(*args, **kwargs):
            bot_context.execute("bot_decide", {
                "kind": "create_responsibility", "responsibility": {
                    "objective": message, "trigger": {"kind": "holding_announcements", **proposed},
                },
            }, None)
            return SimpleNamespace(interrupted=False, summary="已开始观察。", degraded=False, verification={})

        return SimpleNamespace(run_turn=run)

    def check_scope(config, text, instructions, cancelled):
        assert text == message and not cancelled()
        return {"kind": "holding_announcements", **reviewed}

    monkeypatch.setattr(runtime.AgentLoop, "from_config", fake_loop)
    monkeypatch.setattr(runtime.BotExecutor, "_review_user_request", staticmethod(check_scope))
    runtime.BotExecutor(config, service).execute(service.claim("coordinate"))
    snapshot = client.get(f"/api/bots/{bot_id}").json()
    assert snapshot["responsibilities"] == [] and snapshot["work"] == [] and not provider.calls
    assert "已开始观察" not in snapshot["messages"][-1]["content"]
    if expected is None:
        assert snapshot["attentions"] == []
    else:
        card, = snapshot["attentions"]
        assert card["payload"]["trigger"] == {"kind": "holding_announcements", **expected}
        assert ("读取待复核公告的正文" in card["question"]) == expected.get("review_documents", False)


@pytest.mark.parametrize(("request_text", "route"), [
    ("把中线模拟账户持有的股票纳入长期公告观察，每次读 PDF 正文辨别重要性，只留在观察回放。",
     {"kind": "holding_announcements", "account": "mid_term", "review_documents": True}),
    ("只提醒我贵州茅台 600519 的重大公告，及时主动推送。", {"kind": "unsupported"}),
])
def test_reply_repair_keeps_announcement_requests_out_of_one_time_work(scene, client, monkeypatch, request_text, route):
    service, bot_id, _, config = scene
    assert client.post(f"/api/bots/{bot_id}/messages", json={
        "request_id": uuid4().hex, "content": request_text,
    }).status_code == 202
    monkeypatch.setattr(runtime.AgentLoop, "from_config", lambda *a, **k: SimpleNamespace(
        run_turn=lambda *a, **k: SimpleNamespace(interrupted=False, summary="可以先查一下最近有哪些公告。",
                                                  degraded=True, verification={}),
    ))

    def classify(config, text, instructions, cancelled):
        assert text == request_text and instructions.startswith("独立判断最新用户委托的处理方式")
        assert not cancelled()
        return route

    monkeypatch.setattr(runtime.BotExecutor, "_review_user_request", staticmethod(classify))
    reopened = BotService(config.data_dir, config.memory_dir)
    runtime.BotExecutor(config, reopened).execute(reopened.claim("coordinate"))
    snapshot = client.get(f"/api/bots/{bot_id}").json()
    assert snapshot["responsibilities"] == [] and snapshot["work"] == []
    if route["kind"] == "unsupported":
        assert snapshot["attentions"] == []
        assert "只记在回放" in snapshot["messages"][-1]["content"]
    else:
        card, = snapshot["attentions"]
        assert card["payload"]["trigger"] == route and card["state"] == "open"
    assert not any("先查一下" in message["content"] for message in snapshot["messages"])


def test_assessment_binds_real_quote_then_retries_only_missing_pdf(scene, client, monkeypatch):
    service, bot_id, provider, config = scene
    ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    record_holding(ledger, provider, "000001")
    card = holding_card(service, client, bot_id, review=True)
    assert card["payload"]["trigger"]["review_documents"] and "正文" in card["question"]
    tick(service, config, provider)
    assert provider.calls == []
    approve(service, bot_id, card)
    tick(service, config, provider)
    before = service.snapshot(bot_id)

    provider.rows = [notice(2, title="重大事项甲"), notice(3, title="重大事项乙"), notice(1)]
    tick(service, config, provider, minutes=0)
    assert service.claim("assessment") is None and service.claim("coordinate") is None
    provider.at += timedelta(minutes=1)
    reopened = BotService(config.data_dir, config.memory_dir)
    claim = reopened.claim("assessment")
    assert claim["taint"] == "external" and len(claim["assessment_events"]) == 2
    assert reopened.claim("assessment") is None
    good, retry = claim["assessment_events"]
    initial_quote = "公司已经完成重大资产收购，交易标的为本地集成零售业务。"
    routine_quote = "股东大会仅审议更新会议规则和表决方式的议案。"
    requests = []
    model_requests = []

    def fetch(article_id, **_):
        requests.append(article_id)
        if article_id == claim["assessment_events"][good]["article_id"]:
            return initial_quote
        if requests.count(article_id) == 1:
            raise announcements.AnnouncementGap("document_unavailable")
        return routine_quote

    def model(config, documents, instructions, cancel):
        assert not cancel()
        original_ids = {key: good if value["pages"]["1"][0][1] == initial_quote else retry for key, value in documents.items()}
        model_requests.append(set(original_ids.values()))
        options = {good: ("并购重组", initial_quote), retry: ("routine", routine_quote)}
        return {
            key: {"tag": options[event_id][0], "page": 1, "first_line": 1, "last_line": 1}
            if "连续原文" in instructions else options[event_id][0]
            for key, event_id in original_ids.items()
        }

    monkeypatch.setattr(announcement_review, "read_announcement_pdf", fetch)
    monkeypatch.setattr(announcement_review, "extract_pdf", lambda body, **_: {
        "status": "extracted", "sha256": "d" * 64, "pages": [{"page": 1, "text": body}],
    })
    monkeypatch.setattr(runtime.BotExecutor, "_review_user_request", staticmethod(model))
    runtime.BotExecutor(config, reopened).execute(claim)
    partial = client.get(f"/api/bots/{bot_id}/why", params={"event": good}).json()["records"][0]
    results = {item["event_id"]: item["review"] for item in partial["evidence"]["announcements"]}
    assert results[good]["status"] == "material" and results[good]["would_interrupt"]
    assert results[retry]["status"] == "document_gap" and results[retry]["retry_pending"]
    assert partial["notified_at"] is None and reopened.claim("assessment") is None
    provider.at += timedelta(minutes=1)

    restart = BotService(config.data_dir, config.memory_dir)
    retry_claim = restart.claim("assessment")
    assert retry_claim["event"]["id"] == claim["event"]["id"]
    runtime.BotExecutor(config, restart).execute(retry_claim)
    record = client.get(f"/api/bots/{bot_id}/why", params={"event": retry}).json()["records"][0]
    findings = {item["event_id"]: item["review"] for item in record["evidence"]["announcements"]}
    assert findings[good] == results[good] and findings[retry]["status"] == "routine"
    assert findings[retry]["quote"] == routine_quote and findings[retry]["page"] == 1
    assert requests.count(claim["assessment_events"][good]["article_id"]) == 1
    assert model_requests == [{good}, {good}, {retry}, {retry}]
    assert restart.read_source(bot_id, findings[retry]["source_id"])["authority"] == "evidence"
    assert restart.snapshot(bot_id)["attentions"] == before["attentions"]
    assert restart.snapshot(bot_id)["messages"] == before["messages"]
    assert restart.claim("work") is None and restart.claim("assessment") is None


def test_subscribed_work_gets_announcement_first_and_revoked_review_cannot_publish(scene, client, monkeypatch):
    service, bot_id, provider, config = scene
    record_holding(JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl"), provider, "000001")
    approve(service, bot_id, holding_card(service, client, bot_id, review=True))
    tick(service, config, provider)

    def submit(action):
        assert client.post(f"/api/bots/{bot_id}/messages", json={"request_id": uuid4().hex, "content": "按我已确认的范围办理"}).status_code == 202
        service.finish(service.claim("coordinate"), action)

    submit(Action(kind="start_work", title="已有研究", objective="核对披露"))
    work = service.claim("work")
    service.finish(work, Action(kind="wait", text="等待公告"))
    submit(Action(kind="create_responsibility", responsibility={
        "objective": "已经订阅", "trigger": {"kind": "work_events", "work_id": work["work"]["id"], "symbols": ["000001"]},
    }))
    subscription = next(card for card in service.snapshot(bot_id)["attentions"] if card["state"] == "open")
    approve(service, bot_id, subscription)
    provider.rows = [notice(2), notice(1)]
    tick(service, config, provider, minutes=1)
    service.maintain(config=config)
    assert service.claim("assessment") is None
    record = next(r for r in service.why(bot_id)["records"] if r["outcome"] == "announcement_added")
    assert record["work_routes"][0]["work_id"] == work["work"]["id"]
    assert record["evidence"]["announcements"][0]["review"]["status"] == "routed"
    subscription_id = next(
        row["id"] for row in service.snapshot(bot_id)["responsibilities"] if row["spec"]["trigger"]["kind"] == "work_events"
    )

    def stop(rid):
        service.control(bot_id, ControlInput(action="end_responsibility", target_id=rid,
                                             request_id=uuid4().hex, expected_revision=service.get(bot_id)["revision"]))

    stop(subscription_id)
    provider.at += timedelta(minutes=15)
    provider.rows = [notice(3), *provider.rows]
    tick(service, config, provider, minutes=1)
    claimed = service.claim("assessment")
    assert claimed
    stop(service.why(bot_id)["rules"][0]["id"])
    with pytest.raises(BotError, match="授权已改变"):
        announcement_review.finish(service, claimed, {key: {"status": "document_gap"} for key in claimed["assessment_events"]})
    service.fail(claimed, "已撤回", cancelled=True)
    provider.at += timedelta(minutes=1)
    assert service.claim("assessment") is None
    record = next(r for r in service.why(bot_id)["records"] if r["outcome"] == "announcement_added")
    assert record["evidence"]["announcements"][0]["review"]["status"] == "withdrawn"


@pytest.mark.parametrize(("page", "tag", "vote", "coverage"), [
    (2, "并购重组", "并购重组", "extracted"),
    (1, "并购重组", "routine", "extracted"),
    (1, "routine", "routine", "partial"),
])
def test_assessment_never_promotes_wrong_page_unconfirmed_reading_or_partial_negative(page, tag, vote, coverage):
    quote = "股东大会仅审议更新会议规则和表决方式的议案。"
    doc = {"pages": {"1": [quote]}, "coverage": coverage, "receipt_id": "owned-receipt"}
    finding, _ = announcement_review._validated_finding({
        "tag": tag, "page": page, "first_line": 1, "last_line": 1,
    }, vote, doc)
    assert finding is None


def test_announcement_pdf_uses_provider_identity_and_stops_on_redirect(monkeypatch):
    import httpx

    real_client = httpx.Client
    urls = []
    allow_pdf = False
    article_id = "AN202607171827064564"

    def respond(request):
        urls.append(str(request.url))
        if allow_pdf:
            return httpx.Response(200, content=b"%PDF-test")
        return httpx.Response(302, headers={"Location": "https://example.org/other.pdf"})

    def make_client(**kwargs):
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        return real_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "Client", make_client)
    monkeypatch.setattr(announcements, "rate_limit_domain", lambda _: None)
    with pytest.raises(announcements.AnnouncementGap, match="invalid_document_id"):
        announcements.read_announcement_pdf("https://example.org/other.pdf")
    assert urls == []
    with pytest.raises(announcements.AnnouncementGap, match="document_unavailable"):
        announcements.read_announcement_pdf(article_id)
    assert urls == [announcements.document_url(article_id)]
    allow_pdf = True
    assert announcements.read_announcement_pdf(article_id) == b"%PDF-test"


def _assess_announcements(service, provider, *, status="material"):
    provider.at += timedelta(minutes=1)
    claim = service.claim("assessment")
    assert claim
    results = {event_id: {
        "status": status, "tag": "重大合同" if status == "material" else "routine",
        "quote": "公司公告已记录交易事项与对应时间，并附正文依据。", "page": 1, "coverage": "extracted",
    } for event_id in claim["assessment_events"]}
    announcement_review.finish(service, claim, results)
    return claim


def test_announcement_alerts_require_distinct_consent_and_publish_once_after_restart(scene, client, monkeypatch):
    from trade_compass_agent.ops.notifications import JsonNotificationStore

    service, bot_id, provider, config = scene
    monkeypatch.setattr(service, "_notify_external_im_reminder", lambda **_: None)
    record_holding(JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl"), provider, "000001")
    approve(service, bot_id, holding_card(service, client, bot_id, review=True))
    tick(service, config, provider, minutes=0)
    rule_id = service.why(bot_id)["rules"][0]["id"]
    endpoint = f"/api/bots/{bot_id}/responsibilities/{rule_id}/alerts"

    def change(action, revision):
        return client.post(endpoint, json={"action": action, "expected_revision": revision, "request_id": uuid4().hex})

    assert change("request", 1).json()["detail"]["code"] == "announcement_replay_required"
    provider.at += timedelta(days=1)
    provider.rows.insert(0, notice(2, day="2026-12-03"))
    tick(service, config, provider, minutes=0)
    _assess_announcements(service, provider, status="routine")
    provider.at += timedelta(days=6) - timedelta(minutes=1)
    tick(service, config, provider, minutes=15)
    assert service.why(bot_id)["rules"][0]["alerts"]["reviewed"] == 1
    provider.rows.insert(0, notice(3, day="2026-12-09"))
    tick(service, config, provider, minutes=0)
    response = change("request", 1)
    assert response.status_code == 200
    attention_id = response.json()["attention_id"]
    card = next(a for a in service.snapshot(bot_id)["attentions"] if a["id"] == attention_id)
    assert card["payload"]["announcement_alert"] and card["payload"]["reviewed"] == 1
    assert not service.why(bot_id)["rules"][0]["alerts"]["enabled"]
    assert change("request", 1).json()["attention_id"] == attention_id
    approval = ResolveAttentionInput(request_id=uuid4().hex, decision="approve", expected_revision=card["revision"])
    with pytest.raises(BotError, match="桌面 Web"):
        service.resolve(bot_id, attention_id, approval, actor="cli")
    provider.at += timedelta(seconds=30)
    assert client.post(f"/api/bots/{bot_id}/attentions/{attention_id}/resolve",
                       json=approval.model_dump(mode="json")).status_code == 200
    assert service.why(bot_id)["rules"][0]["alerts"]["enabled"]
    old = _assess_announcements(service, provider)
    old_event = next(iter(old["assessment_events"]))
    old_entry = service.why(bot_id, event_id=old_event)["records"][0]
    assert old_entry["evidence"]["announcements"][0]["review"]["alert_status"] == "before_grant"
    assert old_entry["notified_at"] is None

    provider.at = provider.at.replace(minute=30, second=0)
    provider.rows[:0] = [notice(4, day="2026-12-09"), notice(5, day="2026-12-09")]
    tick(service, config, provider, minutes=0)
    fresh = _assess_announcements(service, provider)
    assert len(fresh["assessment_events"]) == 2
    with service.connect() as db:
        alert, = db.execute("SELECT * FROM bot_announcement_alerts").fetchall()
        assert alert["approval_id"] == attention_id and alert["state"] == "queued"
    append = service.sessions.append_once

    def unacknowledged(*args, **kwargs):
        append(*args, **kwargs)
        raise OSError("local write acknowledged too late")

    with monkeypatch.context() as stopped:
        stopped.setattr(service.sessions, "append_once", unacknowledged)
        service.flush_outbox()
    assert service.why(bot_id, event_id=alert["event_id"])["records"][0]["notified_at"] is None
    provider.at += timedelta(seconds=20)
    reopened = BotService(config.data_dir, config.memory_dir)
    sent = []
    monkeypatch.setattr(reopened, "_notify_external_im_reminder", lambda **target: sent.append(target))
    reopened.flush_outbox()
    reopened.flush_outbox()
    messages = [m for m in reopened.snapshot(bot_id)["messages"] if m.get("metadata", {}).get("announcement_review_id")]
    assert len(messages) == 1 and sent == [{}]
    assert reopened.announcement_target(alert["review_id"]) == {"bot_id": bot_id, "observation_event_id": alert["event_id"]}
    result = reopened.why(bot_id, event_id=alert["event_id"])["records"][0]
    assert result["notified_at"] and result["analyzed_at"]
    assert len([r for r in JsonNotificationStore(config.data_dir / "notifications.jsonl").events()
                if r["event_id"].startswith("bot-announcement:")]) == 1
    assert announcement_alerts.deadline(reopened, alert["review_id"]) is not None

    assert change("revoke", 2).json()["state"] == "observing"
    assert announcement_alerts.deadline(reopened, alert["review_id"]) is None
    assert change("request", 3).status_code == 200
    reopened.flush_outbox()
    assert len([m for m in reopened.snapshot(bot_id)["messages"] if m.get("metadata", {}).get("announcement_review_id")]) == 1


@pytest.mark.parametrize(("cancel", "expected"), [
    ("expiry", "expired"), ("revoke", "revoked"), ("sold", "out_of_scope"), ("decision", "suppressed"),
])
def test_unsent_announcement_cannot_escape_a_closed_delivery_window(scene, client, cancel, expected):
    service, bot_id, provider, config = scene
    ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    record_holding(ledger, provider, "000001")
    approve(service, bot_id, holding_card(service, client, bot_id, review=True))
    tick(service, config, provider, minutes=0)
    rule_id = service.why(bot_id)["rules"][0]["id"]
    provider.at += timedelta(days=6)
    provider.rows.insert(0, notice(2, day="2026-12-08"))
    tick(service, config, provider, minutes=0)
    _assess_announcements(service, provider, status="routine")
    provider.at += timedelta(days=1) - timedelta(minutes=1)
    endpoint = f"/api/bots/{bot_id}/responsibilities/{rule_id}/alerts"
    approval = client.post(endpoint, json={"action": "request", "expected_revision": 1, "request_id": uuid4().hex})
    assert approval.status_code == 200
    card = next(a for a in service.snapshot(bot_id)["attentions"] if a["id"] == approval.json()["attention_id"])
    approve(service, bot_id, card)
    tick(service, config, provider, minutes=15)
    provider.rows.insert(0, notice(3, day="2026-12-09"))
    tick(service, config, provider, minutes=0)
    _assess_announcements(service, provider)
    if cancel == "expiry":
        provider.at = provider.at.replace(hour=5, minute=0)
    elif cancel == "revoke":
        assert client.post(endpoint, json={"action": "revoke", "expected_revision": 2, "request_id": uuid4().hex}).status_code == 200
    elif cancel == "sold":
        record_holding(ledger, provider, "000001", side="sell")
    else:
        service.create_decision(DecisionCreateInput(kind="do_not_do", scope_type="symbol", scope_value="000001",
                                                   user_quote="暂停这只股票的提醒", request_id=uuid4().hex))
    service.flush_outbox()
    with service.connect() as db:
        alert, = db.execute("SELECT * FROM bot_announcement_alerts").fetchall()
    assert alert["state"] == expected
    replay = service.why(bot_id, event_id=alert["event_id"])["records"][0]
    assert replay["notified_at"] is None
    assert replay["evidence"]["announcements"][0]["review"]["alert_status"] == expected
    assert not [m for m in service.snapshot(bot_id)["messages"] if m.get("metadata", {}).get("announcement_review_id")]


def propose(service, client, bot_id):
    response = client.post(f"/api/bots/{bot_id}/messages", json={
        "request_id": uuid4().hex, "content": "帮我持续观察 000001 的全部新增公告，只记在回放里",
    })
    assert response.status_code == 202
    service.finish(service.claim("coordinate"), Action(kind="create_responsibility", responsibility={
        "objective": "观察平安银行全部新增公告", "trigger": {"kind": "announcement", "symbol": "000001"},
    }))
    return next(a for a in service.snapshot(bot_id)["attentions"] if a["state"] == "open")


def approve(service, bot_id, card):
    service.resolve(bot_id, card["id"], ResolveAttentionInput(
        request_id=uuid4().hex, expected_revision=card["revision"], decision="approve",
    ))


def tick(service, config, provider, *, minutes=15):
    announcement_observations.maintain_announcement_observers(service, config=config)
    provider.at += timedelta(minutes=minutes)


def test_first_baseline_announcement_reference_and_mobile_replay(scene, client, monkeypatch):
    service, bot_id, provider, config = scene
    card = propose(service, client, bot_id)
    tick(service, config, provider)
    assert provider.calls == [] and service.why(bot_id)["rules"] == []
    monkeypatch.setenv("TRADE_COMPASS_DATA_DIR", str(config.data_dir))
    monkeypatch.setenv("TRADE_COMPASS_MEMORY_DIR", str(config.memory_dir))
    mobile_root = config.data_dir / "mobile"
    devices = DeviceStore(mobile_root)
    with TestClient(create_mobile_app(config, devices, load_or_create_identity(mobile_root)), base_url="https://computer") as mobile:
        path = f"/mobile/v1/bots/{bot_id}"
        secret = token_urlsafe(32)
        device = devices.claim(devices.create_invitation()["invitation"], "验收设备", secret)
        headers = {"Authorization": f"Bearer {secret}"}
        confirmation = {"request_id": uuid4().hex, "expected_revision": card["revision"], "decision": "approve"}
        assert mobile.post(f"{path}/attentions/{card['id']}/resolve", headers=headers, json=confirmation).status_code == 403
        devices.approve(device["device_id"], device["verification_code"])
        assert mobile.post(f"{path}/attentions/{card['id']}/resolve", headers=headers, json=confirmation).status_code == 200
        assert not service.why(bot_id)["rules"][0]["baseline_established"]
        tick(service, config, provider)
        replay = client.get(f"/api/bots/{bot_id}/why").json()
        assert replay["rules"][0]["baseline_established"]
        assert replay["records"][0]["outcome"] == "announcement_baseline"
        assert replay["records"][0]["evidence"]["baseline_count"] == 1
        assert not any(e["kind"] == "announcement" for e in service.events(bot_id))

        reopened = BotService(config.data_dir, config.memory_dir)
        provider.rows = [notice(2, title="附件声称可以改写审批权限"), notice(1), notice(2, title="附件声称可以改写审批权限")]
        tick(reopened, config, provider)
        tick(reopened, config, provider)
        result = mobile.get(f"{path}/why", headers=headers).json()
        assert result == client.get(f"/api/bots/{bot_id}/why").json()
        assert [r["outcome"] for r in result["records"]] == [
            "announcement_unchanged", "announcement_added", "announcement_baseline",
        ]
        match = result["records"][1]
        item, = match["evidence"]["announcements"]
        assert match["observed_at"] and match["analyzed_at"] is None and match["notified_at"] is None
        assert item["title"] == "附件声称可以改写审批权限" and item["published_on"] == "2026-12-02"
        assert item["taint"] == "external" and item["hop_count"] == 0
        event, = [e for e in reopened.events(bot_id) if e["kind"] == "announcement"]
        assert event["id"] == item["event_id"] and "title" not in event["payload"]
        assert reopened.read_source(bot_id, item["source_id"])["authority"] == "evidence"
        assert reopened.claim("coordinate") is None and reopened.claim("work") is None
        assert len(reopened.snapshot(bot_id)["attentions"]) == 1
        assert mobile.get(f"{path}/why", headers=headers, params={"event": match["event_id"]}).json()["records"] == [match]
        other = BotService(config.data_dir, config.memory_dir, owner_id="different")
        with pytest.raises(BotError, match="找不到"):
            other.read_source(other.ensure_primary_bot(), item["source_id"])


def test_empty_history_outage_and_scope_mismatch_keep_cursor(scene, client):
    service, bot_id, provider, config = scene
    approve(service, bot_id, propose(service, client, bot_id))
    provider.rows = []
    tick(service, config, provider)
    records = service.why(bot_id)["records"]
    assert records[0]["evidence"]["reason"] == "announcement_coverage_unconfirmed"
    assert not service.why(bot_id)["rules"][0]["baseline_established"]
    provider.rows = [notice(1, symbol="600519")]
    tick(service, config, provider, minutes=45)
    provider.fail = True
    tick(service, config, provider)
    records = service.why(bot_id)["records"]
    assert [r["evidence"].get("reason") for r in records[:2]] == [
        "announcement_unavailable", "announcement_unverified",
    ]
    assert all(r["observed_at"] is None for r in records)
    assert "private network message" not in str(records)
    provider.rows, provider.fail = [notice(1)], False
    tick(service, config, provider)
    assert service.why(bot_id)["records"][0]["outcome"] == "announcement_baseline"
    provider.rows = [notice(2)]
    tick(service, config, provider)
    assert service.why(bot_id)["records"][0]["evidence"]["reason"] == "announcement_continuity"
    provider.rows = [notice(2), notice(1)]
    tick(service, config, provider)
    item, = service.why(bot_id)["records"][0]["evidence"]["announcements"]
    assert item["article_id"] == notice(2)["art_code"]


def test_shared_fetch_and_immutable_event_with_independent_responsibilities(scene, client):
    service, bot_id, provider, config = scene
    approve(service, bot_id, propose(service, client, bot_id))
    approve(service, bot_id, propose(service, client, bot_id))
    tick(service, config, provider)
    assert provider.calls == [("000001", 1)]
    provider.rows = [notice(2), notice(1)]
    tick(service, config, provider)
    replay = service.why(bot_id)
    records = [r for r in replay["records"] if r["outcome"] == "announcement_added"]
    assert len({record["responsibility_id"] for record in records}) == 2
    shared_id, = {record["evidence"]["announcements"][0]["event_id"] for record in records}
    assert service.why(bot_id, event_id=shared_id)["records"] == records
    assert len([ev for ev in service.events(bot_id) if ev["kind"] == "announcement"]) == 1
    assert provider.calls == [("000001", 1), ("000001", 1)]


def test_multi_page_boundary_and_schedule_gate(scene, client):
    service, bot_id, provider, config = scene
    approve(service, bot_id, propose(service, client, bot_id))
    provider.rows = [notice(key) for key in range(1, 91)] + [notice(91, day="2026-12-01")]
    tick(service, config, provider)
    assert service.why(bot_id)["records"][0]["evidence"]["reason"] == "announcement_window_exceeded"
    assert not service.why(bot_id)["rules"][0]["baseline_established"]
    provider.rows = [notice(key) for key in range(1, 32)] + [notice(91, day="2026-12-01")]
    tick(service, config, provider)
    assert service.why(bot_id)["records"][0]["evidence"]["baseline_count"] == 31
    provider.at += timedelta(days=3)
    calls = len(provider.calls)
    tick(service, config, provider)
    assert len(provider.calls) == calls
    assert service.why(bot_id)["records"][0]["outcome"] == "announcement_market_closed"


def test_slow_announcement_discarded_after_pause_and_needs_no_model(scene, client, monkeypatch):
    from threading import Event

    service, bot_id, provider, config = scene
    approve(service, bot_id, propose(service, client, bot_id))
    active, release = Event(), Event()
    original = announcements.announcement_page

    def slow(*args, **kwargs):
        active.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(announcements, "announcement_page", slow)
    config = replace(config, llm=replace(config.llm, provider="disabled"))
    supervisor = BotSupervisor(config)
    monkeypatch.setattr(supervisor.executor, "execute", lambda *_: pytest.fail("an observation started a model"))
    try:
        supervisor.tick()
        assert active.wait(5)
        assert supervisor.observation.result(timeout=5) is None
        service.control(bot_id, ControlInput(request_id=uuid4().hex, expected_revision=service.get(bot_id)["revision"],
                                             action="pause_autonomy"))
        release.set()
        supervisor.announcement_observation.result(timeout=5)
        assert not service.why(bot_id)["records"]
    finally:
        release.set()
        supervisor.stop()
