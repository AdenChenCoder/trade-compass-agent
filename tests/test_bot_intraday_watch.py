import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from trade_compass_agent.bots import intraday_watch, store
from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.models import Action, ControlInput
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.config import AppConfig
from trade_compass_agent.domain import Bar
from trade_compass_agent.runtime.market_stack import MarketStack
from trade_compass_agent.web import bots_api


@pytest.fixture
def scene(tmp_path, monkeypatch, client):
    cfg = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    service = BotService(cfg.data_dir, cfg.memory_dir)
    market = SimpleNamespace(at=datetime(2026, 12, 7, 9, 58, tzinfo=intraday_watch.SHANGHAI), bars=[], symbols=[])
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return market.at.astimezone(tz)

    monkeypatch.setattr(store, "datetime", Clock)
    monkeypatch.setattr("trade_compass_agent.bots.runtime.datetime", Clock)
    monkeypatch.setattr(store, "now", lambda: market.at.astimezone(timezone.utc).isoformat())
    monkeypatch.setattr(intraday_watch, "now", store.now)
    monkeypatch.setattr(bots_api, "service", lambda: service)
    monkeypatch.setattr(store.BotService, "_notify_external_im_reminder", lambda *args, **kwargs: None)

    def read_bars(symbol, *, timeframe, limit):
        assert timeframe == "1m"
        market.symbols.append(symbol)
        return [bar for bar in market.bars if bar.symbol == symbol][-limit:]

    monkeypatch.setattr(MarketStack, "from_config", lambda config: SimpleNamespace(config=config, provider=SimpleNamespace(get_bars=read_bars)))
    return service, service.ensure_primary_bot(), cfg, market, client


def _send(client, bot, text, **fields):
    answer = client.post(f"/api/bots/{bot}/messages", json={"request_id": uuid4().hex, "content": text, **fields})
    assert answer.status_code == 202, answer.text


def _plan(text, symbol="518880"):
    return {
        "kind": "watch_intraday",
        "intraday_watch": {"symbol": symbol, "user_quote": text, "rules": [
            {"kind": "pullback", "floor": 7.17, "ceiling": 7.20},
            {"kind": "breakout", "threshold": 7.662, "min_volume_ratio": 1.5},
        ]},
    }


def _submit(service, claim, proposal):
    context = BotRuntimeContext(service, claim)
    decision = next(tool["function"] for tool in context.schemas if tool["function"]["name"] == "bot_decide")
    assert "watch_intraday" in decision["parameters"]["properties"]["kind"]["enum"]
    result = json.loads(context.execute("bot_decide", proposal, None))
    if claim["purpose"] == "coordinate":
        assert result["state"] == "registered" and context.action is None
        service.finish(claim, Action(kind="reply", text=result["message"]))
    else:
        assert result["state"] == "proposed"
        service.finish(claim, context.action)


def _watch_events(service, bot):
    return [e["payload"] for e in service.events(bot) if e["kind"] == intraday_watch.WATCH_EVENT]


def _notice(service, bot):
    return [m for m in service.snapshot(bot)["messages"] if m["message_id"].startswith("intraday:")]


def _minute(market, at, close, *, symbol="518880", opening=None, low=None, volume=100, source="fixture"):
    at = datetime.fromisoformat("2026-12-07T" + at).replace(tzinfo=intraday_watch.SHANGHAI)
    opening = close if opening is None else opening
    market.bars.append(Bar(symbol, at, opening, max(close, opening), low if low is not None else min(close, opening),
                           close, volume, source=source))
    return at


def _tick(service, cfg, market, bar_time, *, flush=True):
    market.at = bar_time + timedelta(seconds=10)
    intraday_watch.maintain(service, config=cfg, at=market.at)
    if flush:
        service.flush_outbox()


def test_original_answer_enables_a_persisted_watch_and_resumes_the_same_work(scene):
    service, bot, cfg, market, client = scene
    _send(client, bot, "查一下黄金走势")
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="黄金融盘", objective="查看黄金"))
    work = service.claim("work")
    work_id = work["work"]["id"]
    service.finish(work, Action(kind="ask_user", question="想采取哪一种跟进方式？"))
    question = next(card for card in service.snapshot(bot)["attentions"] if card["state"] == "open")
    text = "以 518880 为标的，只做盯盘提醒（回踩7.17-7.20不破 或 站上7.662放量时报我），暂不下单"
    _send(client, bot, text, reply_to_question={"attention_id": question["id"], "expected_revision": question["revision"]})
    assert service.claim("coordinate") is None
    _submit(service, service.claim("work"), _plan(text))
    info = client.get(f"/api/bots/{bot}").json()
    assert len(info["work"]) == 1 and info["work"][0]["id"] == work_id
    assert info["work"][0]["intraday_watch_status"] == "awaiting_data"
    assert "已登记518880" in info["messages"][-1]["content"]
    assert not info["responsibilities"]
    with service.connect() as db:
        assert db.execute("SELECT count(*) FROM bot_triggers").fetchone()[0] == 0

    _tick(service, cfg, market, _minute(market, "09:59:00", 7.25))
    _tick(service, cfg, market, _minute(market, "10:00:00", 7.195, opening=7.25, low=7.185))
    assert [event["status"] for event in _watch_events(service, bot)] == ["candidate"]
    assert not _notice(service, bot)
    service = BotService(cfg.data_dir, cfg.memory_dir)
    _tick(service, cfg, market, _minute(market, "10:01:00", 7.23, low=7.19))
    notice, = _notice(service, bot)
    assert "回踩 7.17–7.2 后回稳" in notice["content"]
    assert notice["metadata"]["work_id"] == work_id
    assert len([e for e in _watch_events(service, bot) if e["status"] == "confirmed"]) == 1
    intraday_watch.maintain(service, config=cfg, at=market.at)
    service.flush_outbox()
    assert _notice(service, bot) == [notice]
    assert not (cfg.data_dir / "paper_trades.jsonl").exists()


def test_other_symbol_holds_on_missing_volume_and_requires_fresh_comparable_volume(scene):
    service, bot, cfg, market, client = scene
    symbol = "159934"
    text = "159934 盯着站上 7.662 放量的情况，达标给我消息；回踩 7.17~7.20 守稳也提醒。"
    _send(client, bot, text)
    _submit(service, service.claim("coordinate"), _plan(text, symbol))
    _tick(service, cfg, market, _minute(market, "09:59:00", 7.63, symbol=symbol))
    _tick(service, cfg, market, _minute(market, "10:00:00", 7.68, symbol=symbol, volume=200))
    _tick(service, cfg, market, _minute(market, "10:01:00", 7.68, symbol=symbol, volume=600))
    assert not _notice(service, bot)
    assert service.snapshot(bot)["work"][0]["intraday_watch_status"] == "volume_gap"

    for day in (2, 3, 4):
        for minute in (2, 3):
            at = market.at.replace(day=day, minute=minute, second=0)
            market.bars.append(Bar(symbol, at, 7.65, 7.65, 7.65, 7.65, 100, source="fixture"))
    _tick(service, cfg, market, _minute(market, "10:02:00", 7.68, symbol=symbol, volume=120))
    assert not _notice(service, bot)
    _tick(service, cfg, market, _minute(market, "10:03:00", 7.69, symbol=symbol, volume=170))
    notice, = _notice(service, bot)
    assert "1.70 倍" in notice["content"]
    assert set(market.symbols) == {symbol}


@pytest.mark.parametrize("gap", [False, True])
def test_broken_floor_and_missing_intermediate_bar_do_not_notify(scene, gap):
    service, bot, cfg, market, client = scene
    text = "518880 观察回踩 7.17–7.20 不破，守稳通知；站上 7.662 放量也提醒。"
    _send(client, bot, text)
    _submit(service, service.claim("coordinate"), _plan(text))
    _tick(service, cfg, market, _minute(market, "09:59:00", 7.25))
    _tick(service, cfg, market, _minute(market, "10:00:00", 7.195, opening=7.25, low=7.185))
    if not gap:
        _tick(service, cfg, market, _minute(market, "10:01:00", 7.198, low=7.16))
    _tick(service, cfg, market, _minute(market, "10:02:00", 7.23))
    assert not _notice(service, bot)


def test_stop_between_evidence_and_publication_withdraws_queued_notice(scene):
    service, bot, cfg, market, client = scene
    text = "盯盘提醒 518880 回踩7.17–7.20守稳，或者站上7.662放量。"
    _send(client, bot, text)
    _submit(service, service.claim("coordinate"), _plan(text))
    _tick(service, cfg, market, _minute(market, "09:59:00", 7.24))
    _tick(service, cfg, market, _minute(market, "10:00:00", 7.192, opening=7.24))
    _tick(service, cfg, market, _minute(market, "10:01:00", 7.23), flush=False)
    snap = service.snapshot(bot)
    service.control(bot, ControlInput(action="stop_work", target_id=snap["work"][0]["id"],
                                     expected_revision=snap["bot"]["revision"], request_id=uuid4().hex))
    service.flush_outbox()
    assert not _notice(service, bot)
    assert any(event["status"] == "confirmed" for event in _watch_events(service, bot))
    with service.connect() as db:
        assert db.execute("SELECT state FROM bot_outbox WHERE id LIKE 'intraday:%'").fetchone()[0] == "withdrawn"


def test_unauthorized_symbol_or_price_cannot_activate_a_watch(scene):
    service, bot, _, _, client = scene
    text = "以 518880 为标的，只做盯盘提醒（回踩7.17-7.20不破 或 站上7.662放量时报我）"
    _send(client, bot, text)
    claim = service.claim("coordinate")
    context = BotRuntimeContext(service, claim)
    for plan in (_plan(text, symbol="510300"), _plan("示例 518880 回踩 7.17-7.20 或站上 7.662")):
        with pytest.raises(BotError) as error:
            context.execute("bot_decide", plan, None)
        assert error.value.code == "watch_scope"
        assert context.action is None
        assert not service.snapshot(bot)["work"]
    _submit(service, claim, _plan(text))
    assert service.snapshot(bot)["work"][0]["intraday_watch_status"] == "awaiting_data"


def test_registration_survives_a_new_coordinator_and_delivers_remaining_reply(scene, monkeypatch):
    from trade_compass_agent.bots.runtime import BotExecutor
    from trade_compass_agent.llm.providers import ChatCompletion

    service, bot, cfg, _, client = scene
    text = "518880 回踩7.17-7.20或站上7.662放量时提醒我，另请核对资料。"
    _send(client, bot, text)
    claim = service.claim("coordinate")
    receipt = json.loads(BotRuntimeContext(service, claim).execute("bot_decide", _plan(text), None))
    assert receipt["state"] == "registered"
    service.interrupt_for_shutdown(claim)
    reopened = BotService(cfg.data_dir, cfg.memory_dir)
    resumed = reopened.claim("coordinate", config=cfg)
    assert resumed["event"]["id"] == claim["event"]["id"]

    assert json.loads(BotRuntimeContext(reopened, resumed).execute("bot_decide", _plan(text), None)) == receipt

    def complete(messages, **_):
        assert any(receipt["work_id"] in (m.content or "") for m in messages if m.role == "user")
        return ChatCompletion(content="提醒已登记，另一项核对标记 Z17。", tool_calls=[])

    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client",
                        lambda _: SimpleNamespace(stream_complete=complete))
    monkeypatch.setattr(BotExecutor, "_review_coordination_reply",
                        lambda *_args, **_kwargs: pytest.fail("已有登记回执，不能重新分类请求"))
    BotExecutor(cfg, reopened).execute(resumed)
    view = client.get(f"/api/bots/{bot}").json()
    assert [work["id"] for work in view["work"]] == [receipt["work_id"]]
    assert "Z17" in view["messages"][-1]["content"]
    with reopened.connect() as db:
        spec, = db.execute("SELECT spec FROM bot_intraday_watches").fetchone()
    assert json.loads(spec)["user_quote"] == text


def test_only_matching_watch_receipt_resolves_rejected_plan(scene):
    from trade_compass_agent.runtime.report_quality import assess_data_quality

    service, bot, _, _, client = scene
    text = "请为 510300 登记回踩 7.17-7.20 或站上 7.662 放量的提醒。"
    _send(client, bot, text)
    context = BotRuntimeContext(service, service.claim("coordinate"))
    plan = _plan(text, symbol="510300")
    flat = {"kind": "watch_intraday", **plan["intraday_watch"], "symbol": 510300}
    rejected = context.execute("bot_decide", flat, None)
    assert json.loads(rejected)["execution"] == "not_applied"
    assert not service.snapshot(bot)["work"]
    other = context.execute("bot_decide", {**flat, "rules": flat["rules"][:1]}, None)
    plan["intraday_watch"]["rules"].reverse()
    registered = context.execute("bot_decide", plan, None)
    assert json.loads(registered)["state"] == "registered"
    assert not assess_data_quality([("bot_decide", raw) for raw in (rejected, registered)]).warnings
    assert assess_data_quality([("bot_decide", raw) for raw in (other, registered)]).warnings


def test_reordered_watch_after_restart(scene):
    service, bot, _, _, client = scene
    text = "请观察 510300 回踩7.17-7.20 或站上7.662放量时提醒我"
    _send(client, bot, text)
    claim = service.claim("coordinate")
    plan = _plan(text, symbol="510300")
    plan["intraday_watch"]["expires_at"] = "2026-12-07T15:00:00+08:00"
    first = json.loads(BotRuntimeContext(service, claim).execute("bot_decide", plan, None))
    service.interrupt_for_shutdown(claim)
    reopened = BotService(service.data_dir, service.memory_dir)
    resumed = reopened.claim("coordinate")
    plan["intraday_watch"]["rules"].reverse()
    plan["intraday_watch"]["expires_at"] = "2026-12-07T07:00:00Z"
    context = BotRuntimeContext(reopened, resumed)
    again = json.loads(context.execute("bot_decide", plan, None))
    assert len(client.get(f"/api/bots/{bot}").json()["work"]) == 1
    assert again == first
    plan["intraday_watch"]["rules"][0]["confirmation_bars"] = 3
    distinct = json.loads(context.execute("bot_decide", plan, None))
    assert distinct["work_id"] != first["work_id"]
    assert len(client.get(f"/api/bots/{bot}").json()["work"]) == 2


def test_resuming_autonomy_ignores_paused_bars_but_allows_new_breakouts(scene):
    service, bot, cfg, market, client = scene
    text = "为600036盯盘，价格突破12元连续2分钟后提醒"
    _send(client, bot, text)
    plan = _plan(text, "600036")
    plan["intraday_watch"]["rules"] = [{"kind": "breakout", "threshold": 12, "confirmation_bars": 2}]
    _submit(service, service.claim("coordinate"), plan)

    def control(action):
        service.control(bot, ControlInput(action=action, expected_revision=service.get(bot)["revision"],
                                          request_id=uuid4().hex))

    control("pause_autonomy")
    _minute(market, "09:59:00", 13, symbol="600036")
    at = _minute(market, "10:00:00", 13, symbol="600036")
    market.at = at + timedelta(seconds=10)
    control("resume_autonomy")
    service = BotService(cfg.data_dir, cfg.memory_dir)
    _tick(service, cfg, market, at)
    assert not _watch_events(service, bot) and not _notice(service, bot)
    for minute, price in [(1, 11), (2, 13), (3, 13)]:
        _tick(service, cfg, market, _minute(market, f"10:0{minute}:00", price, symbol="600036"))
    assert len(_notice(service, bot)) == 1
    assert "10:03" in _notice(service, bot)[0]["content"]
