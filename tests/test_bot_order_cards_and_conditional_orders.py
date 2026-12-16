"""Bot proposals, authenticated approvals and authoritative paper ledger recovery."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_mobile_pwa import HEADERS, pair_browser, pwa as pwa

from trade_compass_agent.bots import orders, store
from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.models import Action, ControlInput, MessageInput, ResolveAttentionInput
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.config import AppConfig
from trade_compass_agent.data.suspensions import SuspensionGap, SuspensionListing, SuspensionNotice
from trade_compass_agent.domain import Bar
from trade_compass_agent.portfolio import JsonPaperPortfolio
from trade_compass_agent.portfolio.trading_policy import AutonomousTradingStore
from trade_compass_agent.runtime.market_stack import MarketStack
from trade_compass_agent.runtime.tools import portfolio


@pytest.fixture
def scene(tmp_path, monkeypatch):
    instant = datetime(2030, 6, 3, 2, 5, tzinfo=timezone.utc)
    clock = SimpleNamespace(value=instant, price=10.0, previous_close=10.0, source="fixture")

    class OrderClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.value.astimezone(tz)

    def bars(symbol, timeframe, **_):
        when = clock.value.astimezone(orders.SHANGHAI).replace(tzinfo=None)
        price = clock.price
        if timeframe == "1d":
            when -= timedelta(days=3)
            price = clock.previous_close
        return [Bar(symbol, when, price, price, price, price, 100, source=clock.source)]

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    stack = SimpleNamespace(config=config, provider=SimpleNamespace(get_bars=bars))
    monkeypatch.setattr(MarketStack, "from_config", lambda *a: stack)
    monkeypatch.setattr(orders, "datetime", OrderClock)
    monkeypatch.setattr(portfolio, "_market_now", lambda: clock.value.astimezone(orders.SHANGHAI).replace(tzinfo=None))
    monkeypatch.setattr(portfolio, "_update_signal_tracker", lambda *_: None)
    monkeypatch.setattr(portfolio, "_sync_decision_journal", lambda *_: None)
    service = BotService(config.data_dir, config.memory_dir)
    return service, config, service.ensure_primary_bot(), clock


def propose(scene, kind="short_stock", *, symbol="000001", band=(9.9, 10.1)):
    service, config, bot_id, _ = scene
    service.send(bot_id, MessageInput(request_id=uuid4().hex, content="核查模拟账户"))
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="模拟方案", objective="核查模拟账户"))
    worker = service.claim("work")
    interval = {"price_min": band[0], "price_max": band[1]} if band is not None else {}
    service.finish(worker, Action(kind="propose_order", order={
        "symbol": symbol, "side": "buy", "account": kind,
        "quantity": 100, "rationale": "固定验收场景", **interval,
    }), config=config)
    return service.snapshot(bot_id)["attentions"][0]


def resolve(scene, card, decision="approve", **fields):
    service, config, bot_id, _ = scene
    return service.resolve(bot_id, card["id"], ResolveAttentionInput(
        request_id=fields.pop("request_id", uuid4().hex), expected_revision=card["revision"], decision=decision, **fields,
    ), config=config, actor="web")


def ledger(config):
    return JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl").trades


@pytest.mark.parametrize(("hour", "minute", "kind", "expiry"), [
    (10, 0, "short_stock", (11, 0)),
    (11, 5, "short_stock", (11, 30)),
    (14, 50, "short_stock", (15, 0)),
    (10, 0, "mid_term", (15, 0)),
    (11, 5, "etf_rotation", (15, 0)),
])
def test_same_day_defaults(hour, minute, kind, expiry):
    local = datetime(2030, 6, 3, hour, minute, tzinfo=orders.SHANGHAI)
    deadline = orders.default_order_expiry(kind, local).astimezone(orders.SHANGHAI)
    assert deadline.date() == local.date()
    assert (deadline.hour, deadline.minute) == expiry
    with pytest.raises(ValueError, match="跨交易日"):
        orders.validate_same_day_expiry(deadline + timedelta(days=1), local)


def test_approval_uses_live_price_and_cannot_execute_twice(scene):
    service, config, bot_id, clock = scene
    card = propose(scene)
    clock.price = 10.08
    assert service.order_quote(bot_id, card["id"], config=config)["in_band"]
    request_id = uuid4().hex
    result = resolve(scene, card, request_id=request_id)
    assert result["executed_price"] == 10.08
    assert result == resolve(scene, card, request_id=request_id)
    with pytest.raises(BotError):
        resolve(scene, card)
    assert [(row.price, row.quantity) for row in ledger(config)] == [(10.08, 100)]
    linked, = service.why(bot_id, work_id=card["work_id"])["trace"]["attentions"]
    assert linked["id"] == card["id"] and linked["order"]["quantity"] == 100
    assert linked["resolution"]["actor"] == "web" and linked["resolution"]["executed_price"] == 10.08
    assert linked["execution"]["trade_id"] == ledger(config)[0].trade_id


@pytest.mark.parametrize("change", ["already_expired", "expires_during_read", "withdrawn_during_read"])
def test_order_quote_only_describes_actions_for_the_current_card(scene, pwa, monkeypatch, change):
    service, config, bot, clock = scene
    card = propose(scene)
    monkeypatch.setattr(store, "now", lambda: clock.value.isoformat())
    if change == "withdrawn_during_read":
        clock.price = 10.2
        assert resolve(scene, card)["attention_state"] == "waiting_price"
        card, = service.snapshot(bot)["attentions"]

    clock.price = 10
    expiry = datetime.fromisoformat(card["expires_at"])
    _, _, _, phone, desktop = pwa
    pair_browser(pwa)
    path = f"/bots/{bot}/attentions/{card['id']}/quote"
    before = desktop.get(f"/api{path}")
    assert before.status_code == 200 and before.json()["in_band"]

    looked_up = []
    read = orders.live_quote_status

    def read_then_change(*args):
        result = read(*args)
        looked_up.append(result)
        if change == "expires_during_read":
            clock.value = expiry
        elif change == "withdrawn_during_read":
            assert resolve(scene, card, "withdraw")["attention_state"] == "withdrawn"
        return result

    monkeypatch.setattr(orders, "live_quote_status", read_then_change)
    if change == "already_expired":
        clock.value = expiry
    after = phone.get(f"/mobile/v1{path}", headers=HEADERS)
    assert after.status_code == 200
    quote = after.json()
    assert quote["available"] is False and quote["current_price"] is None
    assert quote["actionable"] is False and "同意后" not in quote["status_text"]
    assert len(looked_up) == (0 if change == "already_expired" else 1)
    again = desktop.get(f"/api{path}")
    assert again.status_code == 200 and again.json()["actionable"] is False
    assert again.json()["state"] == ("withdrawn" if change == "withdrawn_during_read" else "open")
    assert len(looked_up) == (0 if change == "already_expired" else 1)
    web_card, = desktop.get(f"/api/bots/{bot}").json()["attentions"]
    phone_card, = phone.get(f"/mobile/v1/bots/{bot}", headers=HEADERS).json()["attentions"]
    assert web_card == phone_card and web_card["id"] == card["id"]
    if change != "withdrawn_during_read":
        assert web_card["deadline_reached"] is True and web_card["revision"] == card["revision"]
    assert not ledger(config)


def test_switch_enabled_during_quotes_pauses_the_proposal_and_keeps_an_existing_card(scene, monkeypatch):
    service, config, bot, _ = scene
    existing = propose(scene, kind="mid_term")
    switch = AutonomousTradingStore(config.data_dir)
    request = orders._reference_quote

    def reference_with_switch(*args, **kwargs):
        quote = request(*args, **kwargs)
        switch.set_enabled(True)
        return quote

    with monkeypatch.context() as capture:
        capture.setattr(orders, "_reference_quote", reference_with_switch)
        propose(scene)

    reopened = BotService(config.data_dir, config.memory_dir)
    snapshot = reopened.snapshot(bot)
    saved, = snapshot["attentions"]
    assert saved["id"] == existing["id"] and saved["state"] == "open"
    assert saved["payload_sha256"] == existing["payload_sha256"]
    paused, = [work for work in snapshot["work"] if work["state"] == "paused"]
    assert "已开启" in paused["outcome"]
    assert any(message["content"] == paused["outcome"] for message in snapshot["messages"])
    assert reopened.claim("work", work_id=paused["id"]) is None and ledger(config) == []
    receipt = resolve((reopened, config, bot, scene[3]), saved)
    assert receipt["attention_state"] == "resolved" and receipt["executed_price"] == 10.0
    assert len(ledger(config)) == 1
    assert reopened.snapshot(bot)["execution"]["retry_after"] is None

    switch.set_enabled(False)
    reopened.control(bot, ControlInput(action="resume_work", target_id=paused["id"],
                                       request_id=uuid4().hex, expected_revision=paused["revision"]))
    resumed = reopened.claim("work", work_id=paused["id"])
    assert resumed["work"]["id"] == paused["id"]
    reopened.finish(resumed, Action(kind="propose_order", order={
        "symbol": "000001", "side": "buy", "account": "short_stock", "quantity": 100,
        "rationale": "继续原拟单", "price_min": 9.9, "price_max": 10.1,
    }), config=config)
    card, = [item for item in reopened.snapshot(bot)["attentions"] if item["state"] == "open"]
    assert card["work_id"] == paused["id"] and len(ledger(config)) == 1


def test_enabled_switch_offers_research_without_proposing_a_card(scene):
    service, config, bot, _ = scene
    switch = AutonomousTradingStore(config.data_dir)
    switch.set_enabled(True)
    service.send(bot, MessageInput(request_id=uuid4().hex, content="核查模拟账户"))
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="模拟方案", objective="核查模拟账户"))
    worker = service.claim("work")

    def actions():
        context = BotRuntimeContext(service, worker)
        assert "bot_read_portfolio_snapshot" in context.allowed_tools
        assert "place_paper_trade" not in context.allowed_tools
        decide = next(item["function"] for item in context.schemas if item["function"]["name"] == "bot_decide")
        return decide["parameters"]["properties"]["kind"]["enum"]

    assert "finish_work" in actions() and "propose_order" not in actions()
    switch.set_enabled(False)
    assert "propose_order" in actions()
    switch.path.write_text("{broken}")
    assert "finish_work" in actions() and "propose_order" not in actions()


@pytest.mark.parametrize("reference", [8.5, 11.5])
def test_default_band_with_no_overlap_does_not_create_an_order_card(scene, reference):
    service, config, bot, clock = scene
    clock.price = reference

    with pytest.raises(BotError, match="没有交集") as error:
        propose(scene, band=None)

    assert error.value.code == "invalid_order_card"
    assert service.snapshot(bot)["attentions"] == []
    assert ledger(config) == []


def test_default_band_near_the_limit_clips_and_can_be_approved_after_restart(scene):
    service, config, bot, clock = scene
    clock.price = 10.95
    card = propose(scene, band=None)
    assert (card["payload"]["price_min"], card["payload"]["price_max"]) == (10.84, 11.0)
    assert ledger(config) == []

    reopened = BotService(config.data_dir, config.memory_dir)
    saved, = reopened.snapshot(bot)["attentions"]
    assert saved["id"] == card["id"] and saved["payload_sha256"] == card["payload_sha256"]
    clock.price = 10.97
    result = resolve((reopened, config, bot, clock), saved)
    assert result["executed_price"] == 10.97
    assert [(row.price, row.quantity) for row in ledger(config)] == [(10.97, 100)]


def test_rejecting_order_recovers_decision_without_executing_trade(scene, monkeypatch):
    service, config, bot, _ = scene
    card = propose(scene)
    request_id = uuid4().hex
    decision = {"kind": "do_not_do", "scope_type": "attention_key",
                "scope_value": card["dedupe_key"], "user_quote": "不下这一类模拟订单"}
    def interrupted(*args, **kwargs):
        raise OSError("local interruption")

    with monkeypatch.context() as fault:
        fault.setattr(service, "_publish", interrupted)
        with pytest.raises(OSError, match="local interruption"):
            resolve(scene, card, "reject", record_decision=decision, request_id=request_id)
    assert service.snapshot(bot)["attentions"][0]["state"] == "open"
    assert service.decisions.list_records() == [] and ledger(config) == []
    result = resolve(scene, card, "reject", record_decision=decision, request_id=request_id)
    assert result["attention_state"] == "resolved"
    reopened = BotService(config.data_dir, config.memory_dir)
    assert reopened.decisions.list_records() == [result["decision_record"]]
    assert reopened.snapshot(bot)["attentions"][0]["resolution"]["decision"] == "reject" and ledger(config) == []


def use_suspension(scene, *, starts_at, ends_at=None):
    _, config, _, _ = scene
    url = "https://www.szse.cn/disclosure/memo/index.html"

    def exchange(venue, day, *, symbol, since):
        assert venue == "sz" and symbol == "000001" and since < day
        return SuspensionListing(venue, day, url, (SuspensionNotice(venue, symbol, starts_at, ends_at, day, url),), ())

    MarketStack.from_config(config).suspension_reader = exchange


def test_fresh_quote_does_not_override_a_confirmed_halt_at_approval(scene):
    service, config, bot, clock = scene
    card = propose(scene)
    assert service.order_quote(bot, card["id"], config=config)["in_band"]
    starts_at = clock.value + timedelta(seconds=10)
    use_suspension(scene, starts_at=starts_at)
    stack = MarketStack.from_config(config)
    bars = stack.provider.get_bars

    def prior_execution_quote(*args, **kwargs):
        previous = bars(*args, **kwargs)
        clock.value = starts_at
        return previous

    stack.provider.get_bars = prior_execution_quote
    order = resolve(scene, card)
    assert order["attention_state"] == "rejected_execution" and order["code"] == "security_suspended"
    assert order["suspension"]["starts_at"] == starts_at.isoformat()
    assert ledger(config) == []
    quote = service.order_quote(bot, card["id"], config=config)
    assert not quote["available"] and not quote["actionable"] and quote["code"] == "security_suspended"
    assert quote["suspension"] == order["suspension"]
    trace, = service.why(bot, work_id=card["work_id"])["trace"]["attentions"]
    assert trace["resolution"]["suspension"] == order["suspension"]


@pytest.mark.parametrize("symbol", ["601091", "001381", "920229"])
def test_intraday_bulletin_blocks_order_approval_until_its_exact_resume_time(scene, monkeypatch, symbol):
    from test_exchange_suspension_listings import (
        bse_source, bulletin, bulletin_body, bulletin_page, sh_page, sz_bulletin, sz_bulletin_page, sz_page,
    )
    from trade_compass_agent.data import suspensions

    service, config, bot, clock = scene
    clock.value = datetime(2026, 12, 2, 2, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(store, "now", lambda: clock.value.isoformat())
    monkeypatch.setattr(suspensions, "rate_limit_domain", lambda url: None)
    if symbol == "920229":
        bse_source(monkeypatch, ("10时06分10秒", "10时16分10秒"))
        link_end = "/2026-12-02/1.HTML"
    elif symbol == "601091":
        notice = bulletin(1)
        reports = {"GW_PL_JYTS_TFPXX": sh_page(), "SSE_PZLSTP_LBYCX": bulletin_page(notice),
                   "SSE_PZLSTP_ZW": bulletin_body(notice, "10时06分10秒", "10时16分10秒")}
        monkeypatch.setattr(suspensions.requests, "get", lambda _url, *, params, **_kw: SimpleNamespace(
            status_code=200, json=lambda: reports[params["sqlId"]]))
        link_end = f"?id={notice['id']}"
    else:
        notice = sz_bulletin(623683, "10时06分10秒", "10时16分10秒")
        monkeypatch.setattr(suspensions.requests, "get", lambda *_a, **_kw: SimpleNamespace(status_code=200, json=sz_page))
        monkeypatch.setattr(suspensions.requests, "post", lambda *_a, **_kw: SimpleNamespace(
            status_code=200, json=lambda: sz_bulletin_page(notice)))
        link_end = "_623683.html"
    MarketStack.from_config(config).suspension_reader = suspensions.read_market_suspensions

    blocked = propose(scene, symbol=symbol)
    clock.value = clock.value.replace(minute=6, second=10)
    result = resolve(scene, blocked)
    assert result["attention_state"] == "rejected_execution" and result["code"] == "security_suspended"
    assert result["suspension"]["source_url"].endswith(link_end) and ledger(config) == []
    trace, = service.why(bot, work_id=blocked["work_id"])["trace"]["attentions"]
    assert trace["resolution"]["suspension"] == result["suspension"]

    propose(scene, symbol=symbol)
    resumed, = [card for card in service.snapshot(bot)["attentions"] if card["state"] == "open"]
    clock.value = clock.value.replace(minute=16, second=10)
    assert resolve(scene, resumed)["attention_state"] == "resolved"
    assert len(ledger(config)) == 1 and ledger(config)[0].symbol == symbol


@pytest.mark.parametrize("next_step", ["resume", "withdraw", "expire"])
def test_condition_waits_through_confirmed_halt_without_losing_its_original_validity(scene, monkeypatch, next_step):
    service, config, bot, clock = scene
    card = propose(scene, "mid_term")
    monkeypatch.setattr(store, "now", lambda: clock.value.isoformat())
    clock.price = 10.2
    assert resolve(scene, card)["attention_state"] == "waiting_price"
    clock.value += timedelta(minutes=1)
    clock.price = 10.0
    resumed_at = clock.value + timedelta(minutes=10)
    use_suspension(scene, starts_at=clock.value, ends_at=resumed_at)
    reopened = BotService(config.data_dir, config.memory_dir)
    reopened.maintain(config=config)
    waiting, = reopened.snapshot(bot)["attentions"]
    assert waiting["state"] == "waiting_price" and not ledger(config)
    trace, = reopened.why(bot, work_id=card["work_id"])["trace"]["attentions"]
    assert "停牌" in trace["execution"]["error"] and trace["execution"]["state"] == "waiting_price"
    if next_step == "withdraw":
        assert resolve((reopened, config, bot, clock), waiting, "withdraw")["attention_state"] == "withdrawn"
    clock.value = datetime.fromisoformat(card["expires_at"]) if next_step == "expire" else resumed_at
    reopened.maintain(config=config)
    reopened.maintain(config=config)
    outcome, = reopened.snapshot(bot)["attentions"]
    assert outcome["state"] == {"resume": "resolved", "withdraw": "withdrawn", "expire": "expired"}[next_step]
    assert len(ledger(config)) == (1 if next_step == "resume" else 0)


@pytest.mark.parametrize("gap", [False, True])
def test_empty_or_unavailable_suspension_source_does_not_replace_quote_validation(scene, gap):
    _, config, _, _ = scene
    card = propose(scene)

    def uncovered(venue, day, **kwargs):
        if gap:
            raise SuspensionGap("source_unavailable")
        return SuspensionListing(venue, day, "https://www.szse.cn/disclosure/memo/index.html", (), ())

    MarketStack.from_config(config).suspension_reader = uncovered
    assert resolve(scene, card)["attention_state"] == "resolved"
    assert len(ledger(config)) == 1


@pytest.mark.parametrize("withdraw", [False, True])
def test_approved_outside_band_survives_restart(scene, withdraw):
    service, config, bot_id, clock = scene
    card = propose(scene, "mid_term")
    clock.price = 10.20
    assert resolve(scene, card)["attention_state"] == "waiting_price"
    assert not ledger(config)
    reopened = BotService(config.data_dir, config.memory_dir)
    waiting = reopened.snapshot(bot_id)["attentions"][0]
    assert waiting["state"] == "waiting_price"
    if withdraw:
        assert resolve((reopened, config, bot_id, clock), waiting, "withdraw")["attention_state"] == "withdrawn"
    clock.price = 10.01
    reopened.maintain(config=config)
    final = reopened.snapshot(bot_id)["attentions"][0]
    assert final["state"] == ("withdrawn" if withdraw else "resolved")
    assert len(ledger(config)) == (0 if withdraw else 1)


@pytest.mark.parametrize("past_deadline", [False, True])
def test_interrupted_commit_recovers_fill_before_honoring_withdrawal(scene, monkeypatch, past_deadline):
    service, config, bot_id, clock = scene
    card = propose(scene)
    with monkeypatch.context() as interruption:
        def stop(*args, **kwargs):
            raise OSError("lost acknowledgement after ledger write")
        interruption.setattr(service, "_record_order_fill", stop)
        with pytest.raises(OSError):
            resolve(scene, card)
    assert len(ledger(config)) == 1
    reopened = BotService(config.data_dir, config.memory_dir)
    waiting = reopened.snapshot(bot_id)["attentions"][0]
    assert waiting["state"] == "waiting_price"
    if past_deadline:
        monkeypatch.setattr(store, "now", lambda: card["expires_at"])
    recovered = resolve((reopened, config, bot_id, clock), waiting, "withdraw")
    assert recovered["attention_state"] == "resolved"
    assert len(ledger(config)) == 1


def test_concurrent_trigger_and_withdraw_leave_one_outcome(scene):
    service, config, bot_id, clock = scene
    card = propose(scene)
    clock.price = 10.20
    resolve(scene, card)
    waiting = service.snapshot(bot_id)["attentions"][0]
    clock.price = 10.01

    def cancel():
        try:
            resolve(scene, waiting, "withdraw")
        except BotError:
            pass

    with ThreadPoolExecutor(2) as pool:
        monitor = pool.submit(service.maintain, config=config)
        withdrawal = pool.submit(cancel)
        monitor.result(timeout=10)
        withdrawal.result(timeout=10)
    final = service.snapshot(bot_id)["attentions"][0]
    assert (final["state"], len(ledger(config))) in {("withdrawn", 0), ("resolved", 1)}


@pytest.mark.parametrize("reason", ["tampered", "expired", "sample"])
def test_invalid_card_or_quote_never_mutates_ledger(scene, monkeypatch, reason):
    service, config, bot_id, clock = scene
    card = propose(scene)
    if reason == "tampered":
        with service.connect(write=True) as db:
            db.execute("UPDATE bot_attentions SET payload=? WHERE id=?", (store.encode({**card["payload"], "quantity": 200}), card["id"]))
    elif reason == "expired":
        monkeypatch.setattr(store, "now", lambda: (datetime.fromisoformat(card["expires_at"]) + timedelta(seconds=1)).isoformat())
    else:
        clock.source = "sample"
    if reason == "sample":
        assert resolve(scene, card)["code"] == "sample_quote"
    else:
        with pytest.raises(BotError, match="校验失败" if reason == "tampered" else "有效期"):
            resolve(scene, card)
    assert not ledger(config)


@pytest.mark.parametrize(("surface", "decision", "previously_approved"), [
    ("web", "approve", False),
    ("web", "modify", False),
    ("web", "reject", False),
    ("mobile", "withdraw", False),
    ("mobile", "withdraw", True),
])
def test_overdue_order_action_settles_card_without_waiting_for_supervisor(
    scene, pwa, monkeypatch, surface, decision, previously_approved,
):
    service, config, bot, clock = scene
    original = propose(scene)
    monkeypatch.setattr(store, "now", lambda: clock.value.isoformat())
    approval_id = uuid4().hex
    if previously_approved:
        clock.price = 10.2
        assert resolve(scene, original, request_id=approval_id)["attention_state"] == "waiting_price"
    card, = service.snapshot(bot)["attentions"]
    clock.value = datetime.fromisoformat(card["expires_at"])
    clock.price = 10
    body = {"request_id": uuid4().hex, "expected_revision": card["revision"], "decision": decision}
    if decision == "modify":
        body["quantity"] = 200
    _, _, _, phone, desktop = pwa
    suffix = f"/bots/{bot}/attentions/{card['id']}/resolve"
    if surface == "mobile":
        assert phone.post(f"/mobile/v1{suffix}", headers=HEADERS, json=body).status_code in {401, 403}
        assert service.snapshot(bot)["attentions"] == [{**card, "deadline_reached": True}]
        pair_browser(pwa)
        response = phone.post(f"/mobile/v1{suffix}", headers=HEADERS, json=body)
    else:
        response = desktop.post(f"/api{suffix}", json=body)
    assert response.status_code == 409
    if surface == "mobile":
        assert response.json()["detail"] == "订单已过截止时间"
    else:
        assert response.json()["detail"]["code"] == "attention_expired"
    snapshot = desktop.get(f"/api/bots/{bot}").json()
    expired, = snapshot["attentions"]
    assert expired["id"] == card["id"] and expired["state"] == "expired"
    assert expired["revision"] == card["revision"] + 1
    assert expired["payload"] == card["payload"] and expired["expires_at"] == card["expires_at"]
    assert [msg["content"] for msg in snapshot["messages"] if "已过期" in msg["content"]]
    if surface == "mobile":
        phone_view = phone.get(f"/mobile/v1/bots/{bot}", headers=HEADERS).json()
        assert phone_view["attentions"] == [expired]
    if previously_approved:
        trace, = service.why(bot, work_id=card["work_id"])["trace"]["attentions"]
        assert trace["execution"]["state"] == "expired"
        assert resolve(scene, original, request_id=approval_id)["attention_state"] == "expired"
    reopened = BotService(config.data_dir, config.memory_dir)
    reopened.maintain(automatic=False, config=config)
    after = reopened.snapshot(bot)
    assert after["attentions"] == [expired] and after["messages"] == snapshot["messages"]
    assert not ledger(config)


def test_edited_waiting_order_keeps_deduplication_and_approval_updates_on_withdrawal(scene):
    service, config, bot_id, clock = scene
    card = propose(scene)
    clock.price = 10.20
    command_id = uuid4().hex
    first = resolve(scene, card, "modify", request_id=command_id, quantity=200)
    assert first["attention_state"] == "waiting_price"
    propose(scene)
    cards = service.snapshot(bot_id)["attentions"]
    assert len(cards) == 2
    assert {item["dedupe_key"] for item in cards} == {card["dedupe_key"]}
    assert {item["state"] for item in cards} == {"modified_superseded", "waiting_price"}
    next_card = next(item for item in cards if item["state"] == "waiting_price")
    resolve(scene, next_card, "withdraw")
    assert resolve(scene, card, "modify", request_id=command_id, quantity=200)["attention_state"] == "withdrawn"
    assert not ledger(config)


@pytest.mark.parametrize("surface", ["web", "mobile"])
def test_quantity_only_edit_accepts_the_original_rounded_price_limit(scene, pwa, monkeypatch, surface):
    service, config, bot, clock = scene
    clock.previous_close = 9.96
    clock.price = 10.95
    card = propose(scene, band=None)
    monkeypatch.setattr(store, "now", lambda: clock.value.isoformat())
    assert (card["payload"]["price_min"], card["payload"]["price_max"]) == (10.84, 10.96)
    assert not ledger(config)

    _, _, _, phone, desktop = pwa
    pair_browser(pwa)
    route = f"/bots/{bot}/attentions/{card['id']}/resolve"
    fields = {"request_id": uuid4().hex, "expected_revision": card["revision"], "decision": "modify", "quantity": 200}
    if surface == "mobile":
        result = phone.post(f"/mobile/v1{route}", headers=HEADERS, json=fields)
    else:
        result = desktop.post(f"/api{route}", json=fields)
    assert result.status_code == 200, result.text
    receipt = result.json()
    assert receipt["attention_state"] == "resolved" and receipt["executed_price"] == 10.95

    saved = desktop.get(f"/api/bots/{bot}").json()["attentions"]
    assert phone.get(f"/mobile/v1/bots/{bot}", headers=HEADERS).json()["attentions"] == saved
    by_id = {item["id"]: item for item in saved}
    original, replacement = by_id[card["id"]], by_id[receipt["attention_id"]]
    assert original["state"] == "modified_superseded" and original["payload"] == card["payload"]
    assert replacement["payload"] == {**card["payload"], "quantity": 200, "supersedes_attention_id": card["id"]}
    assert [(row.price, row.quantity) for row in ledger(config)] == [(10.95, 200)]
    reopened = BotService(config.data_dir, config.memory_dir)
    reopened.maintain(automatic=False, config=config)
    assert reopened.snapshot(bot)["attentions"] == saved
    assert len(ledger(config)) == 1


@pytest.mark.parametrize(("rejected_band", "corrected_band", "quote"), [
    ((10.931, 10.934), (10.92, 10.93), 10.93),
    ((8.946, 8.949), (8.95, 8.96), 8.95),
])
def test_edited_band_outside_rounded_limits_does_not_supersede_original(
    scene, pwa, monkeypatch, rejected_band, corrected_band, quote,
):
    service, config, bot, clock = scene
    clock.previous_close = 9.94
    clock.price = quote
    card = propose(scene, band=None)
    monkeypatch.setattr(store, "now", lambda: clock.value.isoformat())
    _, _, _, phone, desktop = pwa
    pair_browser(pwa)
    route = f"/bots/{bot}/attentions/{card['id']}/resolve"
    fields = {"request_id": uuid4().hex, "expected_revision": card["revision"], "decision": "modify",
              "price_min": rejected_band[0], "price_max": rejected_band[1]}

    invalid = phone.post(f"/mobile/v1{route}", headers=HEADERS, json=fields)
    assert invalid.status_code == 422, invalid.text
    assert "[8.95, 10.93]" in invalid.json()["detail"]
    reopened = BotService(config.data_dir, config.memory_dir)
    assert reopened.snapshot(bot)["attentions"] == [card]
    assert not ledger(config)

    fixed = desktop.post(f"/api{route}", json={
        **fields, "request_id": uuid4().hex, "price_min": corrected_band[0], "price_max": corrected_band[1],
    })
    assert fixed.status_code == 200 and fixed.json()["attention_state"] == "resolved", fixed.text
    assert [(row.price, row.quantity) for row in ledger(config)] == [(quote, 100)]


@pytest.mark.parametrize(("symbol", "account", "previous", "reference", "limit", "outside"), [
    ("000001", "short_stock", 10.35, 11.39, 11.39, 11.4),
    ("510300", "etf_rotation", 1.193, 1.311, 1.312, 1.313),
])
@pytest.mark.parametrize("valid_quote", [True, False])
def test_card_and_paper_execution_share_price_limits(
    scene, symbol, account, previous, reference, limit, outside, valid_quote,
):
    service, config, bot, clock = scene
    clock.previous_close, clock.price = previous, reference
    card = propose(scene, account, symbol=symbol, band=None)
    assert card["payload"]["price_max"] == limit
    clock.price = reference if valid_quote else outside
    assert service.order_quote(bot, card["id"], config=config)["in_band"] is valid_quote

    result = resolve(scene, card)
    if valid_quote:
        assert result["attention_state"] == "resolved"
        assert [(row.price, row.quantity) for row in ledger(config)] == [(reference, 100)]
    else:
        assert result["attention_state"] == "rejected_execution"
        assert "超过涨停价" in result["error"]
        assert not ledger(config)


def test_lot_feedback_survives_restart_and_never_authorizes_an_order(scene):
    import json
    from trade_compass_agent.bots.runtime import build_prompt

    service, config, bot, _ = scene
    service.send(bot, MessageInput(request_id=uuid4().hex, content="拟一张买入100股的模拟订单"))
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="拟单", objective="核对数量"))
    claim = service.claim("work")
    context = BotRuntimeContext(service, claim)
    proposal = {"kind": "propose_order", "order": {
        "symbol": "000001", "side": "buy", "quantity": 99, "rationale": "数量检查",
    }}
    stack = MarketStack.from_config(config)
    raw = context.execute("bot_decide", proposal, stack)
    assert not (config.data_dir / "accounts.json").exists()
    assert json.loads(raw)["execution"] == "not_applied" and context.action is None
    assert not service.snapshot(bot)["attentions"] and not ledger(config)
    service.checkpoint(claim, [("bot_decide", raw)])
    reopened = BotService(config.data_dir, config.memory_dir)
    resumed = reopened.claim("work")
    context = BotRuntimeContext(reopened, resumed)
    assert "invalid_order_card" in build_prompt(context, reopened.execution_checkpoint(resumed))
    misdirected = {**proposal, "work_id": uuid4().hex, "order": {**proposal["order"], "quantity": 100}}
    conflict = context.execute("bot_decide", misdirected, stack)
    assert json.loads(conflict)["code"] == "scope_violation" and context.action is None
    reopened.checkpoint(resumed, [("bot_decide", raw), ("bot_decide", conflict)])
    reopened = BotService(config.data_dir, config.memory_dir)
    resumed = reopened.claim("work")
    context = BotRuntimeContext(reopened, resumed)
    for change in ({"symbol": "600519"}, {"side": "sell"}, {"account": "mid_term"}):
        changed = {**proposal, "order": {**proposal["order"], "quantity": 100, **change}}
        assert json.loads(context.execute("bot_decide", changed, stack))["code"] == "order_identity_changed"
        assert context.action is None
    proposal["order"]["quantity"] = 100
    assert json.loads(context.execute("bot_decide", proposal, stack))["state"] == "proposed"
    reopened.finish(resumed, context.action, config=config, prepared_order=context.prepared_order)
    card, = reopened.snapshot(bot)["attentions"]
    assert card["state"] == "open" and card["payload"]["quantity"] == 100 and not ledger(config)


@pytest.mark.parametrize("symbol", ["600000", "000001", "920001"])
def test_default_stack_checks_exchange_before_execution_quote(tmp_path, monkeypatch, symbol):
    from trade_compass_agent.data import suspensions

    now = datetime(2030, 6, 3, 10, 5)
    monkeypatch.setattr(portfolio, "_market_now", lambda: now)
    source = "https://exchange.example/notice"
    calls = []

    def exchange(venue, day, *, symbol, since):
        calls.append((venue, symbol))
        assert venue == suspensions.stock_exchange(symbol)
        assert day == now.date()
        start = now.replace(tzinfo=orders.SHANGHAI)
        notice = SuspensionNotice(venue, symbol, start, start + timedelta(minutes=1), day, source)
        return SuspensionListing(venue, day, source, (notice,), ())

    monkeypatch.setattr(suspensions, "read_market_suspensions", exchange)
    def stack(provider):
        return MarketStack.from_config(AppConfig(data_dir=tmp_path, memory_dir=tmp_path / "memory", data_provider=provider))

    assert stack("sample").suspension_reader is None
    market = stack("auto")
    monkeypatch.setattr(market.provider, "get_bars", lambda *a, **kw: [Bar(symbol, now, 10, 11, 9, 10, 100, source="fixture")])
    with pytest.raises(portfolio.TradeRejected) as error:
        portfolio.read_execution_quote(market, symbol)
    assert error.value.payload["code"] == "security_suspended"
    monkeypatch.setattr(portfolio, "_market_now", lambda: now + timedelta(minutes=1))
    assert portfolio.read_execution_quote(market, symbol)[0] == 10
    assert calls == [(suspensions.stock_exchange(symbol), symbol)] * 2


@pytest.mark.parametrize("defect", ["different_work", "study"])
def test_order_proposal_rejects_foreign_targets_and_study_before_preparing_a_card(scene, defect):
    import json
    from trade_compass_agent.runtime.tools.registry import ToolRegistry

    service, config, bot, _ = scene
    request = "请先准备一张模拟订单卡，等我确认。"
    sent = service.send(bot, MessageInput(request_id=uuid4().hex, content=request))
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="模拟方案", objective=request))
    worker = service.claim("work")
    context = BotRuntimeContext(service, worker)
    registry = ToolRegistry(MarketStack.from_config(config), bot_context=context, memory_actor="bot")
    order = dict(symbol="000001", quantity=100, side="buy", account="short_stock", rationale="模拟核对",
                 price_min=9.9, price_max=10.1)
    action = dict(kind="propose_order", order=order, work_id=worker["work"]["id"])
    if defect == "different_work":
        invalid = {**action, "work_id": uuid4().hex}
        code = "scope_violation"
    else:
        item = dict(id="claim", statement=request, quote=request, source_id=sent["source_ids"][0],
                    testability="source_check", assessment="insufficient", reason="缺少数据")
        invalid = {**action, "study": dict(title="笔记", claims=[item])}
        code = "invalid_order_card"
    result = json.loads(registry.execute("bot_decide", invalid))
    assert result["code"] == code and result["execution"] == "not_applied" and context.action is None
    assert not service.snapshot(bot)["attentions"] and not service.snapshot(bot)["artifacts"]
    assert json.loads(registry.execute("bot_decide", action))["state"] == "proposed"
    service.finish(worker, context.action, config=config, prepared_order=context.prepared_order)
    view = BotService(config.data_dir, config.memory_dir).snapshot(bot)
    card, = view["attentions"]
    assert card["state"] == "open" and card["work_id"] == worker["work"]["id"]
    assert not view["artifacts"] and not ledger(config)


@pytest.mark.parametrize(("change", "reason"), [
    ("band", "涨跌停"), ("expired", "截止时间"), ("sample", "参考行情"),
])
def test_order_rejection_reaches_worker_after_restart_without_replaying_the_proposal(scene, monkeypatch, change, reason):
    import json
    from trade_compass_agent.bots.context import BotCheckpoint
    from trade_compass_agent.bots.runtime import AgentLoop, BotExecutor
    from trade_compass_agent.runtime.tools.registry import ToolRegistry

    service, config, bot, clock = scene
    request = "请拟一张短线账户模拟买入 000001 的订单卡，100 股，价格 9.9 至 10.1 元，等待我确认。"
    service.send(bot, MessageInput(request_id=uuid4().hex, content=request))
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="拟单", objective=request))
    worker = service.claim("work")
    order = dict(symbol="000001", quantity=100, side="buy", account="short_stock", rationale="模拟核对",
                 price_min=9.9, price_max=10.1)
    invalid = dict(order)
    if change == "band":
        invalid.update(price_min=20, price_max=21)
    elif change == "expired":
        invalid.update(expires_at="2030-06-03T09:58:00+08:00")
    else:
        clock.source = "sample"
    calls, responses, prompts = [], [], []
    build = orders.build_order_card_payload

    def trace(*args, **kwargs):
        calls.append(kwargs["work_id"])
        return build(*args, **kwargs)

    class Loop:
        def __init__(self, context):
            self.context = context

        def run_turn(self, prompt, **kwargs):
            prompts.append(prompt)
            registry = ToolRegistry(MarketStack.from_config(config), bot_context=self.context, memory_actor="bot")
            proposal = invalid if not responses else order
            raw = registry.execute("bot_decide", {"kind": "propose_order", "order": proposal})
            responses.append(json.loads(raw))
            raise BotCheckpoint([("bot_decide", raw)], self.context.action)

    monkeypatch.setattr(orders, "build_order_card_payload", trace)
    monkeypatch.setattr(AgentLoop, "from_config", lambda *args, **kwargs: Loop(kwargs["bot_context"]))
    BotExecutor(config, service).execute(worker)
    rejected, = responses
    assert rejected["code"] == "invalid_order_card" and rejected["execution"] == "not_applied"
    assert reason in rejected["error"] and rejected["order"]["symbol"] == "000001"
    assert not service.snapshot(bot)["attentions"] and not ledger(config)
    assert calls == [worker["work"]["id"]]

    resumed = BotService(config.data_dir, config.memory_dir)
    claim = resumed.claim("work")
    assert BotRuntimeContext(resumed, claim).rejected_order == rejected["order"]
    clock.source = "fixture"
    BotExecutor(config, resumed).execute(claim)
    assert reason in prompts[1] and responses[1]["state"] == "proposed"
    assert calls == [worker["work"]["id"]] * 2
    card, = resumed.snapshot(bot)["attentions"]
    assert card["state"] == "open" and card["work_id"] == worker["work"]["id"]
    assert card["payload"]["quantity"] == 100 and card["payload"]["price_max"] == 10.1
    assert not ledger(config)


@pytest.mark.parametrize("change", ["switch", "quantity", "run", "authority"])
def test_prepared_order_is_bound_to_one_unchanged_authorized_proposal(scene, change):
    from dataclasses import replace

    service, config, bot, _ = scene
    service.send(bot, MessageInput(request_id=uuid4().hex, content="准备一张待确认的模拟订单卡"))
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="拟单", objective="核对数量"))
    claim = service.claim("work")
    context = BotRuntimeContext(service, claim)
    proposal = {"kind": "propose_order", "order": {
        "symbol": "600000", "side": "buy", "quantity": 100, "rationale": "模拟核对",
    }}
    context.execute("bot_decide", proposal, MarketStack.from_config(config))
    prepared = context.prepared_order
    assert prepared is not None and not service.snapshot(bot)["attentions"]
    if change == "switch":
        AutonomousTradingStore(config.data_dir).set_enabled(True)
        service.finish(claim, context.action, config=config, prepared_order=prepared)
        assert service.snapshot(bot)["work"][0]["state"] == "paused"
    else:
        if change == "quantity":
            context.action.order.quantity = 200
        elif change == "run":
            prepared = replace(prepared, run_id=uuid4().hex)
        else:
            claim["taint"] = "external"
        with pytest.raises(BotError) as caught:
            service.finish(claim, context.action, config=config, prepared_order=prepared)
        assert caught.value.code == ("external_taint" if change == "authority" else "stale_order_proposal")
    assert not BotService(config.data_dir, config.memory_dir).snapshot(bot)["attentions"]
    assert not ledger(config)
