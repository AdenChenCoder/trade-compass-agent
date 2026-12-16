from datetime import date, datetime, timedelta
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from trade_compass_agent.bots import observations, runtime, signal_observations, store
from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.models import Action
from trade_compass_agent.bots.scoped_tools import read_signal_evaluations
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.config import AppConfig
from trade_compass_agent.data import LocalBarCacheProvider, providers
from trade_compass_agent.domain import Bar
from trade_compass_agent.ops import audit
from trade_compass_agent.runtime.market_stack import MarketStack
from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog
from trade_compass_agent.runtime.tools.signals import tool_emit_signal
from trade_compass_agent.web import bots_api


def shanghai(day: str, hour: int, minute: int = 0):
    return datetime.combine(date.fromisoformat(day), datetime.min.time(), observations.SHANGHAI).replace(
        hour=hour, minute=minute,
    )


@pytest.fixture
def scene(tmp_path, monkeypatch):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    clock = [shanghai("2026-11-20", 14)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    for module in (observations, signal_observations, store, audit, providers, runtime):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr("trade_compass_agent.runtime.tools.portfolio._market_now",
                        lambda: clock[0].replace(tzinfo=None))
    service = BotService(config.data_dir, config.memory_dir)
    monkeypatch.setattr(bots_api, "service", lambda: service)
    return service, service.ensure_primary_bot(), config, clock


def grant(service, bot, client, **scope):
    created = client.post(f"/api/bots/{bot}/messages", json={
        "request_id": uuid4().hex, "content": "持续观察已记账信号到期后的价格表现，只记回放。",
    })
    assert created.status_code == 202
    service.finish(service.claim("coordinate"), Action(kind="create_responsibility", responsibility={
        "objective": "到期信号复盘", "trigger": {"kind": "signal_review", **scope},
    }))
    card, = service.snapshot(bot)["attentions"]
    assert card["state"] == "open"
    assert client.get(f"/api/bots/{bot}/why").json()["rules"] == []
    approval = client.post(f"/api/bots/{bot}/attentions/{card['id']}/resolve", json={
        "request_id": uuid4().hex, "decision": "approve", "expected_revision": card["revision"],
    })
    assert approval.status_code == 200, approval.text
    return card


def bar(day, close, *, symbol="600519", source="baostock", adjusted=False, volume=100):
    return Bar(symbol, shanghai(day, 0), close, close, close, close, volume, source=source, adjusted=adjusted)


def test_one_time_bot_signal_read_keeps_the_exact_dates_and_report_evidence(scene, client):
    service, bot, config, clock = scene
    stack = MarketStack.from_config(config)
    clock[0] = shanghai("2026-11-20", 14)
    log = audit.JsonAuditLog(config.data_dir / "audit.jsonl")
    recommendation = log.record("recommendation", "减仓", {
        "symbol": "600519", "grade_out": "reduce", "provider": "baostock",
    })
    assert json.loads(tool_emit_signal(stack, symbol="600519", rating="hold", confidence=0.6,
                                      reasoning="隔离信号查验"))["status"] == "recorded"
    emitted = next(item for item in audit.JsonAuditLog(log.path).events if item.event_type == "trading_signal")
    audit_before = log.path.read_bytes()
    clock[0] = shanghai("2026-12-01", 16)
    cache = LocalBarCacheProvider(config.data_dir / "market_cache")
    cache.write_bars("600519", "1d", [
        bar("2026-11-20", 99), bar("2026-11-23", 100), bar("2026-11-25", 111),
        bar("2026-11-26", 103), bar("2026-11-27", 107), bar("2026-11-30", 95),
        bar("2026-12-01", 130),
    ], requested_limit=180)
    assert client.post(f"/api/bots/{bot}/messages", json={
        "request_id": uuid4().hex, "content": "查已经记账的 600519 信号在第 1、3、5 个交易日的表现。",
    }).status_code == 202
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="信号表现", objective="信号表现"))
    context = BotRuntimeContext(service, service.claim("work"))
    tool = "bot_read_signal_evaluations"

    def read():
        raw = context.execute(tool, {"symbol": "600519"}, stack)
        evidence = EvidenceCatalog.build([(tool, raw)], run_scope="one-time-signal-check")
        value = json.loads(raw)
        return value, {row["audit_id"]: row for row in value["follow_through"]}, evidence

    clock[0] = shanghai("2026-11-26", 15, 14)
    _, before_close, early_evidence = read()
    assert before_close[emitted.id]["horizons"]["3"]["state"] == "awaiting_close"
    assert not any(f.metric == "signal_price_return" for f in early_evidence.facts.values())
    assert any(f.metric == "signal_price_coverage" and f.observed_at == "2026-11-26" and "尚未到期" in f.value
               for f in early_evidence.facts.values())
    clock[0] = shanghai("2026-12-01", 16)
    value, rows, evidence = read()
    reduced = rows[recommendation.id]
    assert reduced["return_1d"] is None
    assert reduced["horizons"]["1"] == {"due_date": "2026-11-24", "state": "missing_close", "price_return": None}
    assert reduced["return_3d"] == -0.03 and reduced["return_5d"] == 0.05
    assert rows[emitted.id]["horizons"]["3"]["price_return"] == 0.03
    assert rows[emitted.id]["horizons"]["5"]["price_return"] == -0.05
    assert value["follow_through_available"] and value["matured_closed_count"] == 0
    returns = [f for f in evidence.facts.values() if f.metric == "signal_price_return"]
    assert any(f.metric == "signal_price_coverage" and f.observed_at == "2026-11-24" and "缺少" in f.value
               for f in evidence.facts.values())
    assert {(f.entity, f.observed_at, float(f.value), f.unit) for f in returns} == {
        ("600519", "2026-11-26", 3.0, "%"), ("600519", "2026-11-30", -5.0, "%"),
    }
    assert {json.loads(f.scope)["audit_id"] for f in returns} == {recommendation.id, emitted.id}

    cache.write_bars("600519", "1d", [bar("2026-11-24", 102)], requested_limit=180)
    _, repaired, repaired_evidence = read()
    assert repaired[recommendation.id]["return_1d"] == -0.02
    assert repaired[emitted.id]["horizons"]["1"]["price_return"] == 0.02
    assert any(f.metric == "signal_price_return" and f.observed_at == "2026-11-24" and float(f.value) == 2
               for f in repaired_evidence.facts.values())
    assert log.path.read_bytes() == audit_before
    assert not (config.data_dir / "paper_trades.jsonl").exists()

    receipt = context.execute(tool, {"symbol": "600519", "limit": 1}, stack)
    service.checkpoint(context.claim, [(tool, receipt), (tool, receipt)])
    reopened = BotService(config.data_dir, config.memory_dir)
    resumed_claim = reopened.claim("work")
    resumed = BotRuntimeContext(reopened, resumed_claim)
    checkpoint = reopened.execution_checkpoint(resumed_claim)
    retained = runtime._retained_source_messages(resumed, runtime._unwrap_bot_evidence(checkpoint["evidence"]))
    request, response = retained
    assert request.role == "assistant" and response.role == "tool" and response.content == receipt
    assert request.tool_calls[0]["id"] == response.tool_call_id
    assert request.tool_calls[0]["function"]["name"] == response.name == tool
    assert json.loads(request.tool_calls[0]["function"]["arguments"]) == {"symbol": "600519", "limit": 1}
    resumed_prompt = json.loads(runtime.build_prompt(resumed, checkpoint).rsplit("\n当前工作与资料：\n", 1)[-1])
    assert resumed_prompt["completed_tool_receipts"] == [[tool, receipt]]


@pytest.mark.parametrize("cache_symbol", ["600519", "600519.SH", "sh600519"])
def test_signal_reviews_use_exact_exchange_days_and_survive_restart(scene, client, cache_symbol):
    service, bot, config, clock = scene
    stack = MarketStack.from_config(config)

    def emit(symbol):
        output = json.loads(tool_emit_signal(stack, symbol=symbol, rating="hold", confidence=0.6, reasoning="固定信号观察场景"))
        assert output["status"] == "recorded"

    clock[0] = shanghai("2026-11-10", 14)
    emit("600519")
    clock[0] = shanghai("2026-11-20", 14)
    emit("600519")
    emit("600000")
    event = next(item for item in audit.JsonAuditLog(config.data_dir / "audit.jsonl").events
                 if item.payload["symbol"] == "600519" and item.timestamp.date() == date(2026, 11, 20))

    card = grant(service, bot, client, symbol="600519", horizons=[5, 1, 3])
    assert card["payload"]["trigger"] == {"kind": "signal_review", "symbol": "600519", "horizons": [1, 3, 5]}
    original = service.snapshot(bot)
    def replay():
        return client.get(f"/api/bots/{bot}/why").json()
    cache = LocalBarCacheProvider(config.data_dir / "market_cache")

    def write_prices(*prices):
        cache.write_bars(cache_symbol, "1d", [bar(day, price, symbol=cache_symbol) for day, price in prices])

    clock[0] = shanghai("2026-11-23", 16)
    write_prices(("2026-11-23", 100))
    signal_observations.maintain_signal_observers(service, config=config)
    assert not replay()["records"]

    clock[0] = shanghai("2026-11-24", 14)
    write_prices(("2026-11-24", 999))
    signal_observations.maintain_signal_observers(service, config=config)
    assert not replay()["records"]
    clock[0] = shanghai("2026-11-24", 15, 16)
    signal_observations.maintain_signal_observers(service, config=config)
    gap, = replay()["records"]
    assert gap["outcome"] == "observation_gap"
    assert gap["evidence"]["reason"] == "signal_close_unavailable"
    assert gap["evidence"]["entry_date"] == "2026-11-23"

    reopened = BotService(config.data_dir, config.memory_dir)
    clock[0] = shanghai("2026-11-26", 15, 16)
    write_prices(("2026-11-25", 112), ("2026-11-26", 103))
    signal_observations.maintain_signal_observers(reopened, config=config)
    reviews = [row["evidence"] for row in replay()["records"] if row["outcome"] == "signal_reviewed"]
    assert [(row["horizon"], row["price_return"]) for row in reviews] == [(3, 0.03)]
    assert len(replay()["records"]) == 2

    clock[0] = shanghai("2026-11-28", 16)
    signal_observations.maintain_signal_observers(reopened, config=config)
    assert len(replay()["records"]) == 2
    clock[0] = shanghai("2026-11-30", 15, 18)
    write_prices(("2026-11-24", 102), ("2026-11-30", 95))
    signal_observations.maintain_signal_observers(reopened, config=config)
    clock[0] += timedelta(minutes=6)
    signal_observations.maintain_signal_observers(reopened, config=config)
    rows = [row for row in replay()["records"] if row["outcome"] == "signal_reviewed"]
    assert {row["evidence"]["horizon"]: row["evidence"]["price_return"] for row in rows} == {1: 0.02, 3: 0.03, 5: -0.05}
    assert len(rows) == 3 and all(row["evidence"]["audit_id"] == event.id for row in rows)
    assert all(row["notified_at"] is None and row["analyzed_at"] is None for row in rows)
    target = client.get(f"/api/bots/{bot}/why", params={"event": rows[0]["event_id"]}).json()
    assert target["records"] == [rows[0]]
    assert reopened.snapshot(bot)["messages"] == original["messages"] and reopened.claim("coordinate") is None


def test_signal_replay_and_query_keep_verified_prices_when_alias_series_disagree(scene, client):
    service, bot, config, clock = scene
    stack = MarketStack.from_config(config)
    audit.JsonAuditLog(config.data_dir / "audit.jsonl").record("recommendation", "隔离验收信号", {"symbol": "600519"})
    grant(service, bot, client, symbol="600519", horizons=[1, 3, 5])
    clock[0] = shanghai("2026-11-30", 16)
    cache = LocalBarCacheProvider(config.data_dir / "market_cache")
    cache.write_bars("600519", "1d", [bar("2026-11-23", 100), bar("2026-11-24", 102)])

    def write_series(symbol, *, first_close=102, source="baostock", adjusted=False):
        cache.write_bars(symbol, "1d", [
            bar(day, price, symbol=symbol, source=source, adjusted=adjusted)
            for day, price in [("2026-11-23", 100), ("2026-11-24", first_close), ("2026-11-26", 103), ("2026-11-30", 95)]
        ])

    def observe():
        signal_observations.maintain_signal_observers(service, config=config)
        view = client.get(f"/api/bots/{bot}/why").json()["records"]
        row, = json.loads(read_signal_evaluations(stack, symbol="600519"))["follow_through"]
        reviewed = {event["evidence"]["horizon"]: event["evidence"]["price_return"]
                    for event in view if event["outcome"] == "signal_reviewed"}
        queried = {int(days): check["price_return"] for days, check in row["horizons"].items() if check["state"] == "available"}
        assert reviewed == queried
        clock[0] += timedelta(minutes=6)
        return reviewed, view

    write_series("600519.SZ")
    assert observe()[0] == {1: 0.02}
    for conflict in ({"first_close": 104}, {"source": "tencent"}, {"adjusted": True}):
        write_series("600519.SH", **conflict)
        assert observe()[0] == {1: 0.02}

    write_series("600519.SH")
    results, view = observe()
    assert results == {1: 0.02, 3: 0.03, 5: -0.05}
    assert observe()[1] == view
    assert {item["evidence"]["horizon"] for item in view if item["outcome"] == "observation_gap"} == {3, 5}


@pytest.mark.parametrize("tail", ['{"unfinished":', "{ invalid\n"])
def test_signal_review_reports_corrupt_source_then_rejects_sample_and_mixed_prices(scene, client, tail):
    service, bot, config, clock = scene
    grant(service, bot, client, horizons=[1])
    clock[0] = shanghai("2026-11-20", 16)
    log = audit.JsonAuditLog(config.data_dir / "audit.jsonl")
    log.record("recommendation", "固定兼容场景", {"symbol": "600519", "grade_out": "observe", "provider": "baostock"})
    saved = log.path.read_text()
    damaged = saved + tail
    log.path.write_text(damaged)
    with pytest.raises(ValueError):
        read_signal_evaluations(SimpleNamespace(config=config))
    signal_observations.maintain_signal_observers(service, config=config)
    gap, = client.get(f"/api/bots/{bot}/why").json()["records"]
    assert gap["evidence"]["reason"] == "signal_log_unavailable"
    assert log.path.read_text() == damaged
    if tail.endswith("\n"):
        log.path.write_text(saved)
    else:
        repaired = audit.JsonAuditLog(log.path)
        assert log.path.read_text() == saved and len(repaired.events) == len(log.events)
        assert any(path.read_text() == tail for path in (log.path.parent / "recovery").glob("audit.jsonl.partial-*"))

    clock[0] = shanghai("2026-11-24", 15, 16)
    cache = LocalBarCacheProvider(config.data_dir / "market_cache")
    cache.write_bars("600519", "1d", [bar("2026-11-23", 100, source="sample"), bar("2026-11-24", 103, source="sample")])
    signal_observations.maintain_signal_observers(service, config=config)
    records = client.get(f"/api/bots/{bot}/why").json()["records"]
    assert len(records) == 2 and all(item["outcome"] == "observation_gap" for item in records)
    clock[0] += timedelta(minutes=6)
    cache.write_bars("600519", "1d", [bar("2026-11-23", 100), bar("2026-11-24", 103, adjusted=True)])
    signal_observations.maintain_signal_observers(service, config=config)
    assert client.get(f"/api/bots/{bot}/why").json()["records"] == records
    clock[0] += timedelta(minutes=6)
    cache.write_bars("600519", "1d", [bar("2026-11-23", 100), bar("2026-11-24", 103)])
    signal_observations.maintain_signal_observers(service, config=config)
    assert client.get(f"/api/bots/{bot}/why").json()["records"][0]["outcome"] == "signal_reviewed"


@pytest.mark.parametrize(("horizons", "expected_card"), [([3], True), ([1, 3, 5], False)])
def test_signal_scope_is_confirmed_from_the_user_message(scene, client, monkeypatch, horizons, expected_card):
    service, bot, config, _ = scene
    message = "持续观察 600519 信号到第 3 个交易日的价格表现，只记回放。"
    assert client.post(f"/api/bots/{bot}/messages", json={
        "request_id": uuid4().hex, "content": message,
    }).status_code == 202
    trigger = {"kind": "signal_review", "symbol": "600519", "horizons": horizons}

    def loop_factory(config, *, bot_context, **kwargs):
        def coordinate(*args, **kwargs):
            bot_context.execute("bot_decide", {
                "kind": "create_responsibility", "responsibility": {"objective": message, "trigger": trigger},
            }, None)
            return SimpleNamespace(interrupted=False, summary="请确认。", degraded=False, verification={})
        return SimpleNamespace(run_turn=coordinate)

    def verify(config, text, guide, cancelled):
        assert text == message and "独立核对" in guide and not cancelled()
        return {**trigger, "horizons": [3]}

    monkeypatch.setattr(runtime.AgentLoop, "from_config", loop_factory)
    monkeypatch.setattr(runtime.BotExecutor, "_review_user_request", staticmethod(verify))
    runtime.BotExecutor(config, service).execute(service.claim("coordinate"))
    view = client.get(f"/api/bots/{bot}").json()
    assert not view["responsibilities"] and not view["work"]
    if expected_card:
        card, = view["attentions"]
        assert card["payload"]["trigger"] == trigger and card["state"] == "open"
    else:
        assert view["attentions"] == [] and "支持 1、3、5" in view["messages"][-1]["content"]
