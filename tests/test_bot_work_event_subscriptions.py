from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from trade_compass_agent.bots import announcement_observations, observations, store
from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.labs import create_lab, lab_ledger_path
from trade_compass_agent.bots.models import Action, ControlInput, MessageInput, ResolveAttentionInput
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.config import AppConfig
from trade_compass_agent.data.announcements import Announcement
from trade_compass_agent.domain import AccountKind, PaperTrade
from trade_compass_agent.portfolio import JsonPaperPortfolio
from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog, verification_result
from trade_compass_agent.web import bots_api


@pytest.fixture
def scene(tmp_path, monkeypatch):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="auto")
    market = SimpleNamespace(at=datetime(2026, 12, 2, 2, tzinfo=timezone.utc), price=9.9, announcements={"000001": [1], "600519": [2]})

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return market.at.astimezone(tz)

    def listings(symbol, **_):
        return [Announcement(f"AN{key:018d}", market.at.date(), f"原始公告 {key}") for key in market.announcements[symbol]]

    def minute_bar(_, symbol, **_opts):
        from trade_compass_agent.domain import Bar

        p = market.price
        return Bar(symbol, market.at, p, p, p, p, 1000, source="fixture")

    monkeypatch.setattr(announcement_observations, "recent_announcements", listings)
    monkeypatch.setattr(observations, "read_verified_minute_bar", minute_bar)
    monkeypatch.setattr(observations.MarketStack, "from_config", lambda *_: object())
    for module in (store, observations, announcement_observations):
        monkeypatch.setattr(module, "datetime", Clock)
    service = BotService(config.data_dir, config.memory_dir)
    monkeypatch.setattr(bots_api, "service", lambda: service)
    return service, service.ensure_primary_bot(), market, config


def submit(service, bot_id, action):
    service.send(bot_id, MessageInput(request_id=uuid4().hex, content="请在我的授权范围内办理。"))
    service.finish(service.claim("coordinate"), action)


def work(service, bot_id, *, lab=False, wait="wait"):
    submit(service, bot_id, Action(kind="start_work", title="原有策略跟踪", objective="核对该策略的观测事件"))
    claim = service.claim("work")
    assert claim
    created = create_lab(service, claim, {"name": "跟踪实验仓", "hypothesis": "固定验收"}) if lab else None
    action = Action(kind=wait, text="等待后续资料", question="请确认研究口径" if wait == "ask_user" else "")
    service.finish(claim, action)
    return claim["work"]["id"], created


def propose(service, bot_id, trigger):
    submit(service, bot_id, Action(kind="create_responsibility", responsibility={"objective": "观察并接续已有事项", "trigger": trigger}))
    return next(card for card in service.snapshot(bot_id)["attentions"] if card["state"] == "open" and card["kind"] == "responsibility")


def approve(service, bot_id, card):
    service.resolve(bot_id, card["id"], ResolveAttentionInput(
        request_id=uuid4().hex, expected_revision=card["revision"], decision="approve",
    ))
    return next(a for a in service.snapshot(bot_id)["attentions"] if a["id"] == card["id"])["resolution"]["applied"]["responsibility_id"]


def observe(service, config):
    observations.maintain_price_observers(service, config=config)
    announcement_observations.maintain_announcement_observers(service, config=config)


def turn_clock(market, minutes=15):
    market.at += timedelta(minutes=minutes)


def watch(service, bot_id, *, price=True):
    if price:
        approve(service, bot_id, propose(service, bot_id, {
            "kind": "price_condition", "symbol": "000001", "comparison": "price_above", "threshold": 10,
        }))
    for symbol in ("000001", "600519"):
        approve(service, bot_id, propose(service, bot_id, {"kind": "announcement", "symbol": symbol}))


def subscribe(service, bot_id, work_id, **scope):
    return approve(service, bot_id, propose(service, bot_id, {"kind": "work_events", "work_id": work_id, **scope}))


def test_cross_source_batch_waits_for_approval_and_resumes_same_work_after_restart(scene, client):
    service, bot_id, market, config = scene
    work_id, _ = work(service, bot_id)
    watch(service, bot_id)
    observe(service, config)
    turn_clock(market)
    market.announcements["000001"] = [3, 1]
    observe(service, config)
    card = propose(service, bot_id, {"kind": "work_events", "work_id": work_id, "symbols": ["000001"]})
    service.maintain(config=config)
    assert service.claim("work") is None
    assert card["title"] == "确认订阅观察事件" and "原有策略跟踪" in card["question"]
    approve(service, bot_id, card)
    turn_clock(market)
    market.price = 10.5
    market.announcements.update({"000001": [4, 3, 1], "600519": [5, 2]})
    observe(service, config)
    with ThreadPoolExecutor(max_workers=2) as pool:
        for result in [pool.submit(service.maintain, config=config) for _ in range(2)]:
            result.result(timeout=10)
    assert service.claim("work") is None  # The same-symbol merge window is open.
    turn_clock(market, 1)
    reopened = BotService(config.data_dir, config.memory_dir)
    claim = reopened.claim("work")
    assert claim["work"]["id"] == work_id and claim["taint"] == "external"
    assert reopened.claim("coordinate") is None
    context = BotRuntimeContext(reopened, claim)
    assert "bot_trade_lab" not in context.allowed_tools and "bot_use_tool" not in context.allowed_tools
    result = json.loads(context.execute("bot_read_work_events", {}, None))
    assert [e["kind"] for e in result["events"]] == ["price_observation", "announcement"]
    assert {e["symbol"] for e in result["events"]} == {"000001"}
    notice = result["events"][1]
    assert "原始公告 4" in context.read_source(notice["source_id"])["content"]
    for record in reopened.why(bot_id)["records"]:
        for entry in record["evidence"].get("announcements", []):
            if entry["event_id"] != notice["event_id"]:
                with pytest.raises(BotError, match="不属于"):
                    context.read_source(entry["source_id"])
    facts = EvidenceCatalog.build([("bot_read_work_events", json.dumps(result))], run_scope="subscription")
    assert {(f.metric, f.value) for f in facts.facts.values()} == {
        ("observed_price", "10.5"), ("disclosure_date", market.at.date().isoformat()),
    }
    messages = reopened.snapshot(bot_id)["messages"]
    reopened.checkpoint(claim, [("bot_read_work_events", json.dumps(result))])
    restarted = BotService(config.data_dir, config.memory_dir)
    next_claim = restarted.claim("work")
    assert next_claim["event_batch"] == claim["event_batch"]
    received = restarted.execution_checkpoint(next_claim)["evidence"]
    source = BotRuntimeContext(restarted, next_claim).read_source(notice["source_id"])
    restarted.checkpoint(next_claim, [*received, ("bot_read_source", json.dumps(source))])
    # A source read and the event read can be checkpointed at the same clock tick.
    # Reopening in that tick must use the later receipt.
    last_claim = restarted.claim("work")
    assert [name for name, _ in restarted.execution_checkpoint(last_claim)["evidence"]] == ["bot_read_work_events", "bot_read_source"]
    restarted.finish(last_claim, Action(kind="finish_work", text="已核对报价和原公告。"), verification=verification_result([]))
    assert restarted.snapshot(bot_id)["messages"] == messages
    assert restarted.snapshot(bot_id)["work"][0]["state"] == "waiting_source"
    replay = client.get(f"/api/bots/{bot_id}/why", params={"event": notice["event_id"]}).json()
    route, = replay["records"][0]["work_routes"]
    assert route["batch_state"] == "analyzed" and route["analyzed_at"]
    assert route["result_run_id"] == last_claim["run_id"]
    full = restarted.why(bot_id)
    price = next(r for r in full["records"] if r["outcome"] == "would_notify")
    assert price["analyzed_at"] == route["analyzed_at"] and price["notified_at"] is None
    assert price["work_routes"][0]["batch_id"] == route["batch_id"]
    assert restarted.claim("work") is None


def test_owner_cancellation_and_invalid_delivery_do_not_mark_analyzed(scene):
    service, bot_id, market, config = scene
    work_id, _ = work(service, bot_id)
    watch(service, bot_id)
    observe(service, config)
    grant = subscribe(service, bot_id, work_id, symbols=["000001"])
    turn_clock(market)
    market.price = 10.5
    observe(service, config)
    service.maintain(config=config)
    turn_clock(market, 1)
    claim = service.claim("work")
    assert claim["taint"] == "internal"
    with service.connect() as db, pytest.raises(BotError, match="继续原工作"):
        service.require_internal_authority(db, {**claim, "event_batch": None})
    with pytest.raises(BotError, match="仅能读取"):
        service.finish(claim, Action(kind="ask_user", question="批准无关要求？"))
    service.finish(claim, Action(kind="finish_work", text="没有执行读取"), verification=verification_result([]))
    assert service.snapshot(bot_id)["work"][0]["state"] == "failed"
    observation = next(row for row in service.why(bot_id)["records"] if row["outcome"] == "would_notify")
    assert observation["analyzed_at"] is None
    service.control(bot_id, ControlInput(action="resume_work", target_id=work_id, request_id=uuid4().hex,
                                         expected_revision=service.get(bot_id)["revision"]))
    retry = service.claim("work")
    assert retry["event_batch"] == claim["event_batch"]
    service.read_work_events(retry)
    service.control(bot_id, ControlInput(action="end_responsibility", target_id=grant, request_id=uuid4().hex,
                                         expected_revision=service.get(bot_id)["revision"]))
    with pytest.raises(BotError, match="旧结果"):
        service.finish(retry, Action(kind="finish_work", text="前一个租约的答复"), verification=verification_result([]))
    assert service.claim("work") is None
    assert service.why(bot_id, event_id=observation["event_id"])["records"][0]["work_routes"][0]["batch_state"] == "withdrawn"


def test_lab_scope_uses_actual_holdings_and_leaves_waiting_approval_alone(scene):
    service, bot_id, market, config = scene
    work_id, lab = work(service, bot_id, lab=True, wait="ask_user")
    ledger = lab_ledger_path(service.data_dir, bot_id, lab["lab_id"])
    holding = JsonPaperPortfolio(ledger)
    holding.record(PaperTrade(
        symbol="600519", account=AccountKind.MIXED, side="buy", quantity=100, price=10.0,
        reason="固定回归持仓", timestamp=market.at - timedelta(days=1),
    ))
    watch(service, bot_id, price=False)
    observe(service, config)
    subscription = subscribe(service, bot_id, work_id, lab_id=lab["lab_id"])
    turn_clock(market)
    market.announcements.update({"000001": [3, 1], "600519": [4, 2]})
    observe(service, config)
    valid_ledger = ledger.read_text()
    ledger.write_text("invalid fixture\n")
    service.maintain(config=config)
    snapshot = service.snapshot(bot_id)
    assert snapshot["unavailable_labs"][0]["id"] == lab["lab_id"]
    assert snapshot["unavailable_labs"][0]["work_id"] == work_id
    assert next(row for row in snapshot["responsibilities"] if row["id"] == subscription)["subscription_problem"] == "lab_ledger_unavailable"
    assert all("work_routes" not in row for row in service.why(bot_id)["records"])
    ledger.write_text(valid_ledger)
    service.maintain(config=config)
    turn_clock(market, 1)
    assert service.claim("work") is None
    rows = service.why(bot_id)["records"]
    routed, = [r for r in rows if r.get("work_routes")]
    assert routed["evidence"]["condition"]["symbol"] == "600519"
    assert routed["work_routes"][0]["work_state"] == "waiting_input"
    service.control(bot_id, ControlInput(action="archive_lab", target_id=lab["lab_id"], request_id=uuid4().hex,
                                         expected_revision=service.get(bot_id)["revision"]))
    assert service.why(bot_id, event_id=routed["event_id"])["records"][0]["work_routes"][0]["batch_state"] == "withdrawn"
    assert service.snapshot(bot_id)["work"][0]["state"] == "waiting_input"
    assert not (config.data_dir / "paper_trades.jsonl").exists()


def test_subscription_keeps_the_same_batch_past_retired_limit(scene):
    service, bot_id, market, config = scene
    work_id, _ = work(service, bot_id)
    watch(service, bot_id)
    observe(service, config)
    subscribe(service, bot_id, work_id, symbols=["000001"])
    turn_clock(market)
    market.price = 10.5
    observe(service, config)
    service.maintain(config=config)
    turn_clock(market, 1)
    messages = service.snapshot(bot_id)["messages"]
    limit = service.get(bot_id)["spec"]["budget"]["continuation_limit"]
    batch_ids = set()
    for _ in range(limit + 1):
        claim = service.claim("work")
        batch_ids.add(claim["event_batch"])
        service.checkpoint(claim, [("bot_read_work_events", '{"error":"固定测试读取失败"}')])
    assert len(batch_ids) == 1
    view = service.snapshot(bot_id)
    assert view["messages"] == messages
    assert view["work"][0]["state"] == "queued"
    route = next(row["work_routes"][0] for row in service.why(bot_id)["records"] if row.get("work_routes"))
    assert route["analyzed_at"] is None and route["work_state"] == "queued"
    resumed = service.claim("work")
    assert resumed["event_batch"] in batch_ids and service.execution_checkpoint(resumed)["stage"] == "tools"
    events = service.read_work_events(resumed)["events"]
    assert len(events) == 1 and events[0]["price"] == 10.5
    service.finish(resumed, Action(kind="finish_work", text="已核对本批价格。"), verification=verification_result([]))
    assert service.snapshot(bot_id)["work"][0]["state"] == "waiting_source"


def assert_rejected_proposal(service, bot, trigger, code):
    before = service.snapshot(bot)["attentions"]
    service.send(bot, MessageInput(request_id=uuid4().hex, content="请安排复查"))
    claim = service.claim("coordinate")
    context = BotRuntimeContext(service, claim)
    result = json.loads(context.execute("bot_decide", {
        "kind": "create_responsibility",
        "responsibility": {"objective": "复查", "trigger": trigger},
    }, None))
    assert result["execution"] == "not_applied" and result["code"] == code
    assert context.action is None
    service.finish(claim, Action(kind="reply", text=result["error"]))
    assert service.snapshot(bot)["attentions"] == before


def test_once_checks_both_proposal_and_approval_but_keeps_authorized_catchup(scene):
    service, bot, market, config = scene
    trigger = {"kind": "once", "at": market.at.isoformat()}
    assert_rejected_proposal(service, bot, trigger, "schedule_expired")
    trigger["at"] = (market.at + timedelta(minutes=1)).isoformat()
    card = propose(service, bot, trigger)
    turn_clock(market)
    with pytest.raises(BotError, match="时间已过"):
        approve(service, bot, card)
    assert not service.snapshot(bot)["responsibilities"]
    trigger["at"] = (market.at + timedelta(minutes=1)).isoformat()
    approve(service, bot, propose(service, bot, trigger))
    service.maintain(config=config)
    assert not service.claim("coordinate")
    turn_clock(market)
    restarted = BotService(config.data_dir, config.memory_dir)
    restarted.maintain(config=config)
    assert restarted.claim("coordinate")["event"]["kind"] == "trigger"


@pytest.mark.parametrize("completed", [False, True])
def test_invalid_event_subscriptions_never_offer_approval(scene, completed):
    service, bot, _, _ = scene
    target, _ = work(service, bot, wait="finish_work" if completed else "wait")
    if not completed:
        subscribe(service, bot, target, symbols=["600036"])
    assert_rejected_proposal(service, bot, {"kind": "work_events", "work_id": target, "symbols": ["000002"]},
                             "work_not_subscribable" if completed else "work_already_subscribed")
