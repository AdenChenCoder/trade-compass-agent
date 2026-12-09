from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from trade_compass_agent.bots import announcement_observations, observations, risk_observations, runtime, store
from trade_compass_agent.bots.decisions import DecisionCreateInput
from trade_compass_agent.bots.models import AccountDrawdownTrigger, Action, MessageInput, ResolveAttentionInput
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.config import AppConfig
from trade_compass_agent.data.announcements import Announcement
from trade_compass_agent.domain import AccountKind, Bar, PaperTrade
from trade_compass_agent.portfolio import JsonPaperPortfolio
from trade_compass_agent.portfolio.accounts import AccountStore
from trade_compass_agent.web import bots_api


@pytest.fixture
def scene(tmp_path, monkeypatch):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    clock = SimpleNamespace(at=datetime(2026, 12, 2, 2, tzinfo=timezone.utc), prices={}, quote_ages={}, calls=[], source="fixture")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.at.astimezone(tz)

    def bar(symbol, **_kwargs):
        clock.calls.append(symbol)
        price = clock.prices.get(symbol)
        stamp = clock.at - timedelta(seconds=clock.quote_ages.get(symbol, 0))
        return [] if price is None else [Bar(symbol, stamp, price, price, price, price, 100, source=clock.source)]

    for module in (observations, risk_observations, runtime, store):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(risk_observations.MarketStack, "from_config", lambda _: SimpleNamespace(provider=SimpleNamespace(get_bars=bar)))
    monkeypatch.setattr(risk_observations, "load_app_config", lambda: config)
    service = BotService(config.data_dir, config.memory_dir)
    monkeypatch.setattr(bots_api, "service", lambda: service)
    accounts = AccountStore(config.data_dir / "accounts.json")
    return service, service.ensure_primary_bot(), config, clock, accounts


def propose(service, bot, trigger, content="请持续观察这个模拟账户的风控条件"):
    previous = {card["id"] for card in service.snapshot(bot)["attentions"]}
    service.send(bot, MessageInput(request_id=uuid4().hex, content=content))
    service.finish(service.claim("coordinate"), Action(kind="create_responsibility", responsibility={
        "objective": "账户风险", "trigger": trigger,
    }))
    created, = [card for card in service.snapshot(bot)["attentions"] if card["id"] not in previous]
    assert created["kind"] == "responsibility" and created["state"] == "open"
    return created


def approve(service, bot, card):
    return service.resolve(bot, card["id"], ResolveAttentionInput(
        request_id=uuid4().hex, expected_revision=card["revision"], decision="approve",
    ), actor="web")


def test_distinct_proposals_suppressed_by_one_decision_each_have_a_trace(scene, client):
    service, bot, config, clock, _ = scene
    trade(config, clock, "000001", "short_stock", 100)
    service.create_decision(DecisionCreateInput(
        request_id=uuid4().hex, kind="do_not_do", scope_type="action_category",
        scope_value="responsibility", user_quote="暂不增加任何新的跟进职责。",
    ))
    service.send(bot, MessageInput(request_id=uuid4().hex, content="观察持仓公告和短线账户回撤 5%。"))
    claim = service.claim("coordinate")
    action = Action(kind="create_responsibility", responsibility={
        "objective": "观察持仓公告", "trigger": {"kind": "holding_announcements"},
    })
    drawdown = AccountDrawdownTrigger(kind="account_drawdown", account="short_stock", threshold_pct=5)
    service.finish(claim, action, paired_drawdown=drawdown)
    with pytest.raises(BotError) as stale:
        service.finish(claim, action, paired_drawdown=drawdown)
    assert stale.value.code == "stale_run"
    assert service.snapshot(bot)["attentions"] == []
    skipped = [row for row in service.events(bot) if row["kind"] == "attention_suppressed"]
    assert {row["payload"]["title"] for row in skipped} == {"确认观察持仓公告", "确认观察账户风控"}
    assert len(skipped) == 2
    for row in skipped:
        trace = client.get(f"/api/bots/{bot}/why", params={"event": row["id"]}).json()["trace"]
        event, = [item for item in trace["events"] if item["kind"] == "attention_suppressed"]
        assert event["id"] == row["id"] and event["proposal_question"]
        assert [run["run_id"] for run in trace["runs"]] == [claim["run_id"]]
        assert not trace["attentions"]


def trade(config, clock, symbol, account, price, *, quantity=100, side="buy"):
    JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl", costs=config.trading_costs).record(PaperTrade(
        symbol=symbol, account=AccountKind(account), side=side, quantity=quantity, price=price,
        timestamp=clock.at - timedelta(hours=1), reason="隔离验收",
    ))


def tick(service, config, clock, *, minutes=1, flush=True):
    risk_observations.maintain_risk_observers(service, config=config)
    if flush:
        service.flush_outbox()
    clock.at += timedelta(minutes=minutes)


def test_risk_replay_marks_the_later_trading_session_after_the_lunch_boundary(scene, client):
    service, bot, config, clock, _ = scene
    clock.at = clock.at.replace(hour=3, minute=30)
    card = propose(service, bot, {"kind": "account_drawdown", "account": "short_stock", "threshold_pct": 5})
    approve(service, bot, card)
    tick(service, config, clock)
    clock.at = clock.at.replace(hour=7, minute=30)
    tick(BotService(config.data_dir, config.memory_dir), config, clock)
    result = client.get(f"/api/bots/{bot}/why", params={"date": "2026-12-02"})
    assert result.status_code == 200, result.text
    (gap,) = [event for event in result.json()["events"] if event.get("reason") == "missed_check"]
    assert gap["trading_gaps"] == [{"starts_at": "2026-12-02T13:00:00+08:00", "ends_at": "2026-12-02T15:00:00+08:00"}]
    assert not clock.calls


def test_drawdown_is_fee_adjusted_nav_and_keeps_baseline_when_quotes_are_unavailable(scene, client):
    service, bot, config, clock, accounts = scene
    route = f"/api/bots/{bot}"
    condition = {"kind": "account_drawdown", "account": "short_stock", "threshold_pct": 5}
    card = propose(service, bot, condition)
    assert card["payload"]["risk_scope"]["account_id"] == "short_stock"
    tick(service, config, clock)
    assert client.get(f"{route}/why").json()["rules"] == [] and clock.calls == []
    approve(service, bot, card)
    tick(service, config, clock)
    first, = client.get(f"{route}/why").json()["records"]
    assert first["outcome"] == "risk_baseline" and first["evidence"]["equity"] == 300000
    trade(config, clock, "000001", "short_stock", 50, quantity=1000)
    trade(config, clock, "600519", "short_stock", 100)
    trade(config, clock, "600000", "mid_term", 12)
    clock.at += timedelta(days=1)
    clock.prices.update({"000001": 50, "600519": 100})
    ledger_before = (config.data_dir / "paper_trades.jsonl").read_bytes()
    tick(service, config, clock)
    result = client.get(f"{route}/why").json()["records"][0]
    assert result["outcome"] == "not_matched" and result["evidence"]["available_cash"] < 240000
    assert 299900 < result["evidence"]["equity"] < 300000 and result["evidence"]["drawdown_pct"] < 0.05
    assert {mark["symbol"] for mark in result["evidence"]["marks"]} == {"000001", "600519"}
    assert "600000" not in clock.calls and "600000" not in str(result)
    reopened = BotService(config.data_dir, config.memory_dir)
    clock.prices.update({"000001": 25, "600519": None})
    tick(reopened, config, clock)
    gap = reopened.why(bot)["records"][0]
    assert gap["outcome"] == "observation_gap" and "equity" not in gap["evidence"]
    clock.prices["600519"] = 100
    tick(reopened, config, clock)
    hit = reopened.why(bot)["records"][0]
    assert hit["outcome"] == "would_notify" and hit["evidence"]["peak_equity"] == 300000
    assert hit["evidence"]["drawdown_pct"] > 8 and hit["notified_at"] is None
    accounts.update("short_stock", capital=200000)
    tick(reopened, config, clock)
    rebased = reopened.why(bot)["records"][0]
    assert rebased["outcome"] == "risk_rebased" and rebased["evidence"]["drawdown_pct"] == 0
    assert rebased["evidence"]["equity"] == rebased["evidence"]["peak_equity"]
    assert client.get(f"{route}/why?event={hit['event_id']}").json()["records"] == [hit]
    assert (config.data_dir / "paper_trades.jsonl").read_bytes() == ledger_before
    assert reopened.claim("coordinate") is None and reopened.claim("work") is None


def test_risk_replay_displays_stock_and_etf_units_without_changing_the_mark(scene, client):
    service, bot, config, clock, _ = scene
    card = propose(service, bot, {"kind": "account_drawdown", "account": "short_stock", "threshold_pct": 5})
    approve(service, bot, card)
    trade(config, clock, "000001", "short_stock", 10)
    trade(config, clock, "510300", "short_stock", 1.311)
    clock.prices.update({"000001": 10, "510300": 1.311})
    ledger_path = config.data_dir / "paper_trades.jsonl"
    ledger_before = ledger_path.read_bytes()
    tick(service, config, clock)

    path = f"/api/bots/{bot}/why"
    record, = client.get(path).json()["records"]
    assert record["outcome"] == "risk_baseline"
    marks = record["evidence"]["marks"]
    assert {mark["symbol"]: (mark["quantity"], mark["price"], mark["quantity_unit"]) for mark in marks} == {
        "000001": (100, 10, "股"), "510300": (100, 1.311, "份"),
    }
    event_id = record["event_id"]
    raw, = [row["payload"] for row in service.events(bot) if row["id"] == event_id]
    assert raw["marks"] == [{key: value for key, value in mark.items() if key != "quantity_unit"} for mark in marks]
    trace = client.get(path, params={"event": event_id}).json()["trace"]
    assert trace["dispositions"][0]["evidence"]["marks"] == marks
    assert BotService(config.data_dir, config.memory_dir).why(bot, event_id=event_id)["trace"] == trace
    assert ledger_path.read_bytes() == ledger_before


@pytest.mark.parametrize("disposition", ["delivered", "expired", "withdrawn"])
def test_stop_alert_needs_observation_and_separate_human_approval(scene, client, disposition):
    service, bot, config, clock, _ = scene
    route = f"/api/bots/{bot}"
    clock.prices["000001"] = 8
    trade(config, clock, "000001", "short_stock", 10)
    condition = {"kind": "holding_stop", "account": "mid_term", "symbol": "000001", "stop_price": 9}
    card = propose(service, bot, condition)
    approve(service, bot, card)
    tick(service, config, clock)
    assert service.why(bot)["records"][0]["outcome"] == "risk_no_position" and clock.calls == []
    rule, = service.why(bot)["rules"]
    endpoint = f"{route}/responsibilities/{rule['id']}/alerts"
    def change(action, revision):
        return client.post(endpoint, json={"request_id": uuid4().hex, "action": action, "expected_revision": revision})

    assert change("request", 1).status_code == 409
    trade(config, clock, "000001", "mid_term", 10)
    tick(service, config, clock)
    assert service.why(bot)["records"][0]["outcome"] == "would_notify"
    clock.at += timedelta(days=7)
    tick(service, config, clock)
    pending = change("request", 1)
    assert pending.status_code == 200 and pending.json()["state"] == "awaiting_approval"
    risk_card = next(card for card in service.snapshot(bot)["attentions"] if card["id"] == pending.json()["attention_id"])
    assert risk_card["payload"]["condition"] == condition
    approve(service, bot, risk_card)
    tick(service, config, clock)
    assert not any(m["metadata"].get("risk_alert_event") for m in service.snapshot(bot)["messages"])
    clock.prices["000001"] = 10
    tick(service, config, clock)
    clock.prices["000001"] = 9
    tick(service, config, clock, flush=False)
    latest = service.why(bot)["records"][0]
    assert latest["outcome"] == "alert_queued" and latest["evidence"]["approval_id"] == risk_card["id"]
    reopened = BotService(config.data_dir, config.memory_dir)
    if disposition == "expired":
        clock.at += timedelta(minutes=3)
    elif disposition == "withdrawn":
        assert change("revoke", 2).status_code == 200
    reopened.flush_outbox()
    reopened.flush_outbox()
    result = reopened.why(bot, event_id=latest["event_id"])["records"][0]
    assert result["outcome"] == ("alert_delivered" if disposition == "delivered" else f"risk_alert_{disposition}")
    alerts = [m for m in reopened.snapshot(bot)["messages"] if m["metadata"].get("risk_alert_event")]
    assert bool(result["notified_at"]) == bool(alerts) == (disposition == "delivered")
    assert len(alerts) <= 1 and all(not m["metadata"].get("notify") for m in alerts)


def approve_risk_alert(client, service, bot):
    rule, = service.why(bot)["rules"]
    path = f"/api/bots/{bot}"
    request = client.post(f"{path}/responsibilities/{rule['id']}/alerts", json={
        "request_id": uuid4().hex, "expected_revision": rule["revision"], "action": "request",
    })
    request.raise_for_status()
    card = request.json()["attention_id"]
    response = client.post(f"{path}/attentions/{card}/resolve", json={
        "request_id": uuid4().hex, "expected_revision": 1, "decision": "approve",
    })
    response.raise_for_status()
    return card


@pytest.mark.parametrize(("source", "quote_age"), [("fixture", 30), ("fixture", 60), ("tencent", -20)])
def test_stop_alert_keeps_quotes_at_or_before_approval_in_replay(scene, client, monkeypatch, source, quote_age):
    service, bot, config, clock, _ = scene
    trade(config, clock, "000001", "short_stock", 10)
    ledger = config.data_dir / "paper_trades.jsonl"
    before = ledger.read_bytes()
    clock.prices["000001"] = 10
    approve(service, bot, propose(service, bot, {
        "kind": "holding_stop", "account": "short_stock", "symbol": "000001", "stop_price": 9,
    }))
    tick(service, config, clock)
    clock.at += timedelta(days=7)
    tick(service, config, clock)
    clock.source = source
    if source != "fixture":
        clock.at += timedelta(seconds=10)
    approval_id = approve_risk_alert(client, service, bot)
    granted_at = clock.at
    clock.at += timedelta(seconds=30)
    clock.prices["000001"], clock.quote_ages["000001"] = 8.5, quote_age
    tick(service, config, clock)
    path = f"/api/bots/{bot}"
    old = client.get(f"{path}/why").json()["records"][0]
    quoted_at = datetime.fromisoformat(old["evidence"]["price_as_of"])
    assert granted_at < datetime.fromisoformat(old["observed_at"])
    if source == "fixture":
        assert quoted_at <= granted_at
    else:
        assert quoted_at - timedelta(minutes=1) <= granted_at < quoted_at
    assert old["outcome"] == "would_notify" and old["notified_at"] is None
    assert "approval_id" not in old["evidence"]

    reopened = BotService(config.data_dir, config.memory_dir)
    monkeypatch.setattr(bots_api, "service", lambda: reopened)
    reopened.flush_outbox()
    clock.quote_ages["000001"] = 0
    tick(reopened, config, clock)
    assert not [m for m in client.get(path).json()["messages"] if m["metadata"].get("risk_alert_event")]
    clock.prices["000001"] = 9.9
    tick(reopened, config, clock)
    clock.prices["000001"] = 8.8
    tick(reopened, config, clock)
    reopened.flush_outbox()
    notice, = [m for m in client.get(path).json()["messages"] if m["metadata"].get("risk_alert_event")]
    event = notice["metadata"]["risk_alert_event"]
    newest, = client.get(f"{path}/why", params={"event": event}).json()["records"]
    assert newest["outcome"] == "alert_delivered" and newest["notified_at"]
    assert newest["evidence"]["approval_id"] == approval_id and event != old["event_id"]
    assert ledger.read_bytes() == before


@pytest.mark.parametrize("already_published", [False, True])
@pytest.mark.parametrize("minute_end", [False, True])
def test_restart_only_keeps_a_prior_stop_reminder_that_reached_the_conversation(scene, client, monkeypatch, already_published, minute_end):
    service, bot, config, clock, _ = scene
    trade(config, clock, "000001", "short_stock", 10)
    clock.prices["000001"] = 10
    approve(service, bot, propose(service, bot, {
        "kind": "holding_stop", "account": "short_stock", "symbol": "000001", "stop_price": 9,
    }))
    tick(service, config, clock)
    clock.at += timedelta(days=7)
    tick(service, config, clock)
    if minute_end:
        clock.at += timedelta(seconds=10)
        clock.source = "tencent"
    card = approve_risk_alert(client, service, bot)
    clock.at += timedelta(seconds=30)
    clock.prices["000001"], clock.quote_ages["000001"] = 8.5, -20 if minute_end else 60

    with monkeypatch.context() as legacy:
        legacy.setattr(risk_observations, "_quote_authorized", lambda *_: True)
        risk_observations.maintain_risk_observers(service, config=config)
        record = service.why(bot)["records"][0]
        assert record["outcome"] == "alert_queued"
        if already_published:
            materialize = service._materialize_publication

            def write_before_interruption(*args):
                materialize(*args)
                raise OSError("interrupted after saving the conversation")

            legacy.setattr(service, "_materialize_publication", write_before_interruption)
            service.flush_outbox()
            assert service.why(bot)["records"][0]["notified_at"] is None

    clock.at += timedelta(seconds=10)
    reopened = BotService(config.data_dir, config.memory_dir)
    reopened.flush_outbox()
    reopened.flush_outbox()
    event_id = record["event_id"]
    (recovered,) = reopened.why(bot, event_id=event_id)["records"]
    assert recovered["outcome"] == ("alert_delivered" if already_published else "would_notify")
    assert recovered["evidence"]["approval_id"] == card
    notices = [m for m in reopened.snapshot(bot)["messages"] if m["metadata"].get("risk_alert_event")]
    assert len(notices) == int(already_published)
    if already_published:
        assert notices[0]["message_id"] == f"risk-alert:{event_id}"


def test_drawdown_alert_uses_the_complete_current_account_valuation(scene, client):
    service, bot, config, clock, _ = scene
    trade(config, clock, "000001", "short_stock", 50, quantity=1000)
    trade(config, clock, "600519", "short_stock", 100)
    clock.prices.update({"000001": 50, "600519": 100})
    approve(service, bot, propose(service, bot, {
        "kind": "account_drawdown", "account": "short_stock", "threshold_pct": 5,
    }))
    tick(service, config, clock)
    clock.at += timedelta(days=7)
    tick(service, config, clock)
    card = approve_risk_alert(client, service, bot)
    granted_at = clock.at
    clock.at += timedelta(seconds=30)
    clock.prices["000001"], clock.quote_ages["600519"] = 25, 60
    tick(service, config, clock)
    row = client.get(f"/api/bots/{bot}/why").json()["records"][0]
    assert row["outcome"] == "alert_delivered" and row["evidence"]["approval_id"] == card
    assert row["evidence"]["drawdown_pct"] > 5
    by_symbol = {mark["symbol"]: datetime.fromisoformat(mark["price_as_of"]) for mark in row["evidence"]["marks"]}
    assert by_symbol["600519"] < granted_at < by_symbol["000001"]


def test_recreated_account_cannot_inherit_binding_and_sample_quote_is_not_valid(scene, client):
    service, bot, config, clock, accounts = scene
    condition = {"kind": "holding_stop", "account": "mid_term", "symbol": "000001", "stop_price": 10}
    card = propose(service, bot, condition)
    assert accounts.delete("mid_term")
    replacement = accounts.create("mid_term", "新账户", capital=10000)
    assert replacement.id != card["payload"]["risk_scope"]["account_id"]
    response = client.post(f"/api/bots/{bot}/attentions/{card['id']}/resolve", json={
        "request_id": uuid4().hex, "expected_revision": card["revision"], "decision": "approve",
    })
    assert response.status_code == 409 and response.json()["detail"]["code"] == "risk_account_changed"
    assert service.why(bot)["rules"] == []
    fresh = propose(service, bot, condition)
    assert fresh["payload"]["risk_scope"]["account_id"] == replacement.id
    assert next(item for item in service.snapshot(bot)["attentions"] if item["id"] == card["id"])["state"] == "superseded"
    approve(service, bot, fresh)
    trade(config, clock, "000001", "mid_term", 10)
    clock.prices["000001"], clock.source = 8, "sample"
    tick(service, config, clock)
    latest = service.why(bot)["records"][0]
    assert latest["outcome"] == "observation_gap" and latest["evidence"]["reason"] == "sample_quote"
    assert latest["observed_at"] is None and "price" not in latest["evidence"]


def test_model_scope_disagreement_keeps_the_rule_unapproved(scene, monkeypatch):
    service, bot, config, _, _ = scene
    first = {"kind": "account_drawdown", "account": "short_stock", "threshold_pct": 7}
    service.send(bot, MessageInput(request_id=uuid4().hex, content="仅观察短线账户自首次估值开始回撤 5%"))

    class Loop:
        def run_turn(self, _prompt, **_kwargs):
            self.context.action = Action(kind="create_responsibility", responsibility={"objective": "观察风险", "trigger": first})
            return SimpleNamespace(summary="请确认", interrupted=False, degraded=False, verification=None)

    loop = Loop()
    def from_config(_config, *, bot_context, **_kwargs):
        loop.context = bot_context
        return loop

    monkeypatch.setattr(runtime.AgentLoop, "from_config", from_config)
    monkeypatch.setattr(runtime.BotExecutor, "_review_user_request", staticmethod(lambda *_: {**first, "threshold_pct": 5}))
    runtime.BotExecutor(config, service).execute(service.claim("coordinate", config=config))
    view = service.snapshot(bot)
    assert view["attentions"] == view["responsibilities"] == []
    assert "请指定一个模拟账户" in view["messages"][-1]["content"]


@pytest.mark.parametrize("strategy", ["both", "missing", "missing_account", "missing_threshold", "disagrees", "once"])
def test_combined_announcement_and_drawdown_preserves_both_scopes(scene, monkeypatch, strategy):
    service, bot, config, clock, _ = scene
    config = replace(config, data_provider="auto")
    condition = {"kind": "account_drawdown", "account": "short_stock", "threshold_pct": 5}
    announcement = {"kind": "holding_announcements", "account": None, "review_documents": True}
    content = (
        "先持续核对全部模拟账户的持仓股披露，还请只观察短线账户净值较本次观察以来的峰值下跌 5% 的情况。"
        if strategy in {"both", "disagrees"} else
        "盯着持仓股重大公告和账户净值回撤 5%，先观察。" if strategy == "missing_account" else
        "盯着持仓股重大公告，也留意短线账户的回撤线，先观察。" if strategy == "missing_threshold" else
        "盯着持仓股重大公告和回撤线，先观察。" if strategy == "missing" else
        "只核对一次今天的持仓股公告和账户回撤情况，查完就结束。"
    )
    trade(config, clock, "000001", "short_stock", 100)
    trade(config, clock, "600519", "mid_term", 100)
    clock.prices.update({"000001": 100, "600519": 100})
    monkeypatch.setattr(announcement_observations, "datetime", store.datetime)
    fetched = []

    def recent(symbol, **_kwargs):
        fetched.append(symbol)
        return [Announcement(f"AN20261202{int(symbol):010d}", clock.at.date(), "公告已有基线")]

    def interpret(_config, original, instructions, _cancelled):
        if "明确要求现在开始实际工作" in instructions:
            assert strategy == "once" and original["本轮用户原话"] == content
            return {"kind": "once", "quote": "只核对一次今天的持仓股公告和账户回撤情况"}
        assert original == content
        if "holdings_and_drawdown" in instructions:
            if strategy == "once":
                return {"kind": "other"}
            return {"kind": "holdings_and_drawdown", "announcement_account": None, "review_documents": True,
                    "drawdown_account": None if strategy in {"missing", "missing_account"} else condition["account"],
                    "drawdown_pct": None if strategy in {"missing", "missing_threshold"} else condition["threshold_pct"]}
        assert "独立核对用户明确委托的账户风控" in instructions
        return {**condition, "threshold_pct": 7} if strategy == "disagrees" else condition

    def coordinator(_config, *, bot_context, **_kwargs):
        assert strategy == "once"

        def execute(_prompt, **_inputs):
            bot_context.action = Action(kind="start_work", title="一次性核对", objective=content)
            return SimpleNamespace(summary="会核对本次资料。", interrupted=False, degraded=False, verification=None)

        return SimpleNamespace(run_turn=execute)

    monkeypatch.setattr(announcement_observations, "recent_announcements", recent)
    monkeypatch.setattr(runtime.BotExecutor, "_review_user_request", staticmethod(interpret))
    monkeypatch.setattr(runtime.AgentLoop, "from_config", coordinator)
    message = MessageInput(request_id=uuid4().hex, content=content)
    receipt = service.send(bot, message)
    runtime.BotExecutor(config, service).execute(service.claim("coordinate", config=config))
    service.flush_outbox()
    assert service.send(bot, message) == receipt
    view = service.snapshot(bot)
    assert view["responsibilities"] == [] and fetched == [] and clock.calls == []
    cards = {card["payload"]["trigger"]["kind"]: card for card in view["attentions"]}
    if strategy == "once":
        assert cards == {} and len(view["work"]) == 1
        return
    assert view["work"] == []
    assert {m["metadata"]["attention_id"] for m in view["messages"] if m.get("metadata", {}).get("attention_id")} == {
        c["id"] for c in cards.values()
    }
    assert cards["holding_announcements"]["payload"]["trigger"] == announcement
    if strategy != "both":
        assert set(cards) == {"holding_announcements"}
        question = {"missing_account": "请指定要观察回撤的模拟账户", "missing_threshold": "请补充这个模拟账户的净值回撤百分比"}
        assert question.get(strategy, "请补充要观察的模拟账户和回撤百分比") in view["messages"][-1]["content"]
        return
    assert cards["account_drawdown"]["payload"]["trigger"] == condition
    assert cards["account_drawdown"]["payload"]["risk_scope"]["account_id"]
    approve(service, bot, cards["holding_announcements"])
    service = BotService(config.data_dir, config.memory_dir)
    announcement_observations.maintain_announcement_observers(service, config=config)
    risk_observations.maintain_risk_observers(service, config=config)
    assert set(fetched) == {"000001", "600519"} and clock.calls == []
    assert {r["spec"]["trigger"]["kind"] for r in service.snapshot(bot)["responsibilities"]} == {"holding_announcements"}
    approve(service, bot, cards["account_drawdown"])
    risk_observations.maintain_risk_observers(service, config=config)
    assert clock.calls == ["000001"]
    view = service.snapshot(bot)
    assert {r["spec"]["trigger"]["kind"] for r in view["responsibilities"]} == set(cards)
    records = service.why(bot)["records"]
    assert {r["outcome"] for r in records} == {"announcement_baseline", "risk_baseline"}
    assert all(r["notified_at"] is None for r in records)


def test_change_during_quote_fetch_has_no_valuation_until_next_observation(scene, monkeypatch):
    service, bot, config, clock, _ = scene
    condition = {"kind": "account_drawdown", "account": "short_stock", "threshold_pct": 5}
    approve(service, bot, propose(service, bot, condition))
    trade(config, clock, "000001", "short_stock", 25)
    clock.prices["000001"] = 25
    original = risk_observations.read_verified_minute_bar

    def during_read(*args, **kwargs):
        quote = original(*args, **kwargs)
        trade(config, clock, "000001", "short_stock", 25)
        return quote

    with monkeypatch.context() as patches:
        patches.setattr(risk_observations, "read_verified_minute_bar", during_read)
        tick(service, config, clock)
    gap, = service.why(bot)["records"]
    assert gap["outcome"] == "observation_gap" and gap["evidence"]["reason"] == "risk_ledger_changed"
    assert "equity" not in gap["evidence"]
    tick(service, config, clock)
    effective = service.why(bot)["records"][0]
    assert effective["outcome"] == "risk_baseline" and effective["evidence"]["marks"][0]["quantity"] == 200
