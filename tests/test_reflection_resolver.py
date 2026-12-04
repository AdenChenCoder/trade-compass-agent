"""Tests for market-aware reflection resolution."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

from dataclasses import replace

import pytest

from trade_compass_agent.config import AppConfig
from trade_compass_agent.domain import AccountKind, PaperTrade
from trade_compass_agent.ops.reflection import DeferredReflection, JobReflection, PendingReflection
from trade_compass_agent.ops.reflection_resolver import (
    extract_alerts,
    extract_position_snapshots,
    resolve_all_job_reflections,
    resolve_pending_with_market,
)
from trade_compass_agent.portfolio import JsonPaperPortfolio


@pytest.fixture
def config(tmp_path: Path) -> AppConfig:
    data_dir = tmp_path / "data"
    memory_dir = tmp_path / "memory_vault"
    data_dir.mkdir(parents=True)
    memory_dir.mkdir(parents=True)
    cfg = AppConfig(data_dir=data_dir, memory_dir=memory_dir, data_provider="sample")
    return replace(cfg, memory=replace(cfg.memory, governance=replace(
        cfg.memory.governance, outcome_advisor_enabled=False,
    )))


class TestExtractHelpers:
    def test_extract_position_snapshots(self):
        predictions = {
            "portfolio_scan": {"positions": [{"symbol": "600519", "pnl_pct": 5.0}]},
        }
        assert extract_position_snapshots(predictions)[0]["symbol"] == "600519"

    def test_extract_alerts(self):
        predictions = {
            "exit_check": {"alerts": ["600183 盈利21.6%，考虑止盈"]},
            "portfolio_scan": {"alerts": ["600183 盈利21.6%，考虑止盈", "512400 亏损-47.9%"]},
        }
        alerts = extract_alerts(predictions)
        assert len(alerts) == 2
        assert "512400" in alerts[1]


class TestResolvePendingWithMarket:
    def test_skips_same_day_pending(self, config: AppConfig):
        today = datetime.now(ZoneInfo(config.scheduler.timezone)).date().isoformat()
        pending = PendingReflection(
            job_id="close",
            run_id="r1",
            run_date=today,
            predictions={"mark_to_market": {"positions": [{"symbol": "600183", "pnl_pct": 10.0}]}},
            summary="收盘检查",
        )
        assert resolve_pending_with_market(pending, config) is None

    def test_resolves_without_positions(self, config: AppConfig):
        pending = PendingReflection(
            job_id="weekly",
            run_id="r1",
            run_date="2026-06-01",
            predictions={"weekly_summary": {"turns": 3}},
            summary="周度摘要",
        )
        actuals, lesson = resolve_pending_with_market(pending, config, as_of=date(2026, 6, 10))
        assert actuals == {}
        assert "无持仓快照" in lesson

    def test_compares_portfolio_pnl(self, config: AppConfig, monkeypatch: pytest.MonkeyPatch):
        pending = PendingReflection(
            job_id="close",
            run_id="r1",
            run_date="2026-06-01",
            predictions={
                "mark_to_market": {
                    "positions": [
                        {"symbol": "600183", "pnl_pct": 10.0, "entry_trade_ids": ["hold"]},
                        {"symbol": "601138", "pnl_pct": -5.0, "entry_trade_ids": ["sold"]},
                    ],
                },
                "exit_check": {"alerts": ["600183 盈利10.0%，考虑止盈"]},
            },
            summary="收盘检查",
        )

        monkeypatch.setattr("trade_compass_agent.ops.reflection_resolver._local_today", lambda _: date(2026, 6, 10))
        ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
        for symbol, trade_id, side, stamp in (("600183", "hold", "buy", 1), ("601138", "sold", "buy", 1),
                                              ("601138", "exit", "sell", 2)):
            ledger.record(PaperTrade(symbol=symbol, account=AccountKind.SHORT_STOCK, quantity=100, price=100,
                                     timestamp=datetime(2026, 6, stamp, 10), reason="fixture", side=side,
                                     trade_id=trade_id))
        monkeypatch.setattr(JsonPaperPortfolio, "positions_with_market_prices",
                            lambda self, provider: [replace(p, last_price=125, price_is_fresh=True) for p in self.positions()])
        monkeypatch.setattr(
            "trade_compass_agent.runtime.market_stack.MarketStack.from_config",
            lambda cfg: MagicMock(provider=MagicMock()),
        )

        actuals, lesson = resolve_pending_with_market(pending, config, as_of=date(2026, 6, 10))
        assert actuals["positions"][0]["symbol"] == "600183"
        assert actuals["positions"][0]["actual_pnl_pct"] == 25.0
        assert actuals["positions"][1]["status"] == "closed"
        assert "600183" in lesson
        assert "601138" in lesson


class TestResolveAllJobReflections:
    def test_resolves_backlog_for_all_jobs(self, config: AppConfig, monkeypatch: pytest.MonkeyPatch):
        reflection = JobReflection(config.memory_dir)
        reflection.store_pending(
            "close",
            "run-close",
            predictions={"mark_to_market": {"positions": [{"symbol": "600183", "pnl_pct": 5.0}]}},
            summary="收盘",
            run_date=date(2026, 6, 1),
        )
        reflection.store_pending(
            "eod_review",
            "run-eod",
            predictions={"pnl_review": {"positions": [{"symbol": "002491", "pnl_pct": 12.0}]}},
            summary="复盘",
            run_date=date(2026, 6, 1),
        )

        ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
        for symbol in ("600183", "002491"):
            ledger.record(PaperTrade(symbol=symbol, account=AccountKind.SHORT_STOCK, quantity=100, price=100,
                                     timestamp=datetime(2026, 5, 29, 10), reason="fixture", side="buy", trade_id=symbol))
        monkeypatch.setattr(JsonPaperPortfolio, "positions_with_market_prices",
                            lambda self, provider: [replace(p, last_price=110, price_is_fresh=True) for p in self.positions()])
        monkeypatch.setattr(
            "trade_compass_agent.runtime.market_stack.MarketStack.from_config",
            lambda cfg: MagicMock(provider=MagicMock()),
        )

        monkeypatch.setattr("trade_compass_agent.ops.reflection_resolver._local_today", lambda _: date(2026, 6, 2))
        results = resolve_all_job_reflections(config.memory_dir, config, as_of=date(2026, 6, 2))
        assert "close" in results
        assert "eod_review" in results
        assert reflection.pending_count("close") == 0
        assert reflection.pending_count("eod_review") == 0
        assert reflection.get_context("close")
        assert reflection.get_context("eod_review")


@pytest.mark.parametrize("variant", ["exact", "missing", "legacy_reopened", "legacy_ambiguous"])
def test_historical_reflection_never_uses_future_sale_or_live_quote(config, monkeypatch, variant):
    from types import SimpleNamespace

    from trade_compass_agent.domain import AccountKind, Bar, PaperTrade
    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.runtime.market_stack import MarketStack

    cutoff = date(2026, 11, 27 if variant == "missing" else 25)
    monkeypatch.setattr("trade_compass_agent.ops.reflection_resolver._local_today", lambda _: date(2026, 12, 4))
    ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    trades = [
        ("000001", "buy", 20, "original"),
        ("000002", "buy", 20, "held-before-close"),
        ("000002", "sell", 24, "closed-before-cutoff"),
        ("000001", "sell", 28, "future-exit"),
    ]
    if variant.startswith("legacy"):
        trades.extend([("000002", "buy", 25, "different-entry")])
    if variant == "legacy_ambiguous":
        trades.extend([("000002", "buy", 21, "ambiguous-entry")])
    for symbol, side, day, trade_id in sorted(trades, key=lambda trade: trade[2]):
        ledger.record(PaperTrade(symbol=symbol, side=side, account=AccountKind.SHORT_STOCK,
                                 quantity=100, price=10, timestamp=datetime(2026, 11, day, 10),
                                 trade_id=trade_id, reason="fixture"))

    def bars(symbol, *, timeframe, limit):
        assert timeframe == "1d" and symbol in {"000001", "000002"}
        stamps = [("2026-11-24T15:00:00+08:00", 13), ("2026-11-26T15:00:00+08:00", 55)]
        if variant != "missing":
            stamps.insert(1, ("2026-11-25T07:00:00+00:00", 11))
        return [Bar(symbol, datetime.fromisoformat(stamp), price, price, price, price, 100, source="fixture")
                for stamp, price in stamps]

    def no_live_quote(*args, **kwargs):
        pytest.fail("historical reflection queried live market prices")

    monkeypatch.setattr(MarketStack, "from_config", lambda _: SimpleNamespace(provider=SimpleNamespace(get_bars=bars)))
    monkeypatch.setattr(JsonPaperPortfolio, "positions_with_market_prices", no_live_quote)
    closed_snapshot = {"symbol": "000002", "account": "short_stock", "pnl_pct": 0}
    if not variant.startswith("legacy"):
        closed_snapshot["entry_trade_ids"] = ["held-before-close"]
    pending = PendingReflection(
        "close", "cutoff", "2026-11-21",
        predictions={"mark_to_market": {"positions": [
            {"symbol": "000001", "account": "short_stock", "pnl_pct": 0, "entry_trade_ids": ["original"]},
            closed_snapshot,
        ]}},
        deferred={"observations": {"0": {
            "position": {"symbol": "000001", "status": "closed", "observed_on": "2026-11-28"},
            "comparison": "future close",
        }}},
    )
    reflection = JobReflection(config.memory_dir)
    reflection.store_pending(pending.job_id, pending.run_id, predictions=pending.predictions,
                             summary=pending.summary, run_date=date.fromisoformat(pending.run_date))
    (committed,) = reflection.resolve_pending(
        "close", lambda _: resolve_pending_with_market(pending, config, as_of=cutoff), as_of=cutoff, historical=True,
    )
    (archived,) = JobReflection(config.memory_dir).resolved_on(("close",), cutoff, config.scheduler.timezone)
    assert archived == committed
    actuals, lesson = archived.actuals, archived.lesson
    positions = {row["symbol"]: row for row in actuals["positions"]}
    if variant == "legacy_ambiguous":
        assert "000002" not in positions
        assert actuals["unresolved_positions"] == [
            {"symbol": "000002", "account": "short_stock", "reason": "historical_lot_unverified"}
        ]
    else:
        assert positions["000002"]["status"] == "closed"
        assert positions["000002"]["observed_on"] == cutoff.isoformat()
    assert "future close" not in lesson
    if variant != "missing":
        assert positions["000001"]["actual_pnl_pct"] == 10
        assert positions["000001"]["observed_on"] == cutoff.isoformat()
    else:
        assert "000001" not in positions
        assert actuals["unresolved_positions"] == [
            {"symbol": "000001", "account": "short_stock", "reason": "historical_quote_unavailable"}
        ]


def test_reflection_can_recover_same_cutoff_quote_after_midnight(config, monkeypatch):
    from types import SimpleNamespace

    from trade_compass_agent.domain import AccountKind, Bar, PaperTrade
    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.runtime.market_stack import MarketStack

    cutoff = date(2026, 11, 24)
    clock = cutoff
    market_ready = False
    ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    ledger.record(PaperTrade(symbol="000001", side="buy", account=AccountKind.SHORT_STOCK,
                             quantity=100, price=10, timestamp=datetime(2026, 11, 20, 10),
                             trade_id="original", reason="fixture"))
    monkeypatch.setattr("trade_compass_agent.ops.reflection_resolver._local_today", lambda _: clock)
    monkeypatch.setattr(JsonPaperPortfolio, "positions_with_market_prices", lambda self, _: self.positions())

    def bars(symbol, **_):
        stamp = datetime.fromisoformat("2026-11-24T15:00:00+08:00")
        return [Bar(symbol, stamp, 11, 11, 11, 11, 100, source="fixture")] if market_ready else []

    monkeypatch.setattr(MarketStack, "from_config", lambda _: SimpleNamespace(provider=SimpleNamespace(get_bars=bars)))
    reflection = JobReflection(config.memory_dir)
    reflection.store_pending("close", "late-quote", run_date=date(2026, 11, 21), predictions={
        "mark_to_market": {"positions": [
            {"symbol": "000001", "account": "short_stock", "pnl_pct": 0, "entry_trade_ids": ["original"]},
        ]},
    })

    def resolve(pending):
        return resolve_pending_with_market(pending, config, as_of=cutoff)

    assert reflection.resolve_pending("close", resolve, as_of=cutoff) == []
    assert reflection.pending_reasons("close") == {"stale_quote": 1}
    clock = date(2026, 11, 25)
    reflection = JobReflection(config.memory_dir)
    assert reflection.resolve_pending("close", resolve, as_of=cutoff, historical=True) == []
    assert reflection.pending_reasons("close") == {"stale_quote": 1}
    assert reflection.pending_reasons("close", historical_cutoff=cutoff) == {"historical_quote_unavailable": 1}
    assert reflection.resolved_on(("close",), cutoff, config.scheduler.timezone) == []
    market_ready = True
    (resolved,) = reflection.resolve_pending("close", resolve, as_of=cutoff, historical=True)
    assert resolved.actuals["positions"][0]["actual_pnl_pct"] == 10
    assert resolved.actuals["positions"][0]["observed_on"] == cutoff.isoformat()
    assert reflection.pending_count("close") == 1
    assert reflection.pending_reasons("close", historical_cutoff=cutoff) == {}
    assert reflection.resolved_on(("close",), cutoff, config.scheduler.timezone) == [resolved]


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("invalid_row", [None, "null", "[]", "42", '{"side":'])
def test_unavailable_ledger_remains_pending_until_the_same_cutoff_can_be_verified(
    config, monkeypatch, historical, invalid_row,
):
    from types import SimpleNamespace

    from trade_compass_agent.ops.journal_actions import format_reflection_observations
    from trade_compass_agent.runtime.market_stack import MarketStack

    cutoff = date(2026, 11, 24)
    monkeypatch.setattr("trade_compass_agent.ops.reflection_resolver._local_today",
                        lambda _: date(2026, 11, 25) if historical else cutoff)
    monkeypatch.setattr(MarketStack, "from_config", lambda _: SimpleNamespace(provider=None))
    reflection = JobReflection(config.memory_dir)
    reflection.store_pending("close", "missing-ledger", run_date=date(2026, 11, 21), predictions={
        "mark_to_market": {"positions": [
            {"symbol": "000001", "account": "short_stock", "pnl_pct": 0, "entry_trade_ids": ["original"]},
        ]},
    })

    def resolve(pending):
        return resolve_pending_with_market(pending, config, as_of=cutoff)

    ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    for day, side, trade_id in ((20, "buy", "original"), (23, "sell", "exit")):
        ledger.record(PaperTrade(symbol="000001", account=AccountKind.SHORT_STOCK, side=side, quantity=100,
                                 price=10, timestamp=datetime(2026, 11, day, 10), reason="fixture", trade_id=trade_id))
    original_bytes = ledger.path.read_bytes()
    if invalid_row is None:
        ledger.path.unlink()
    else:
        ledger.path.write_bytes(original_bytes + invalid_row.encode() + b"\n")
    assert reflection.resolve_pending("close", resolve, as_of=cutoff, historical=historical) == []
    assert reflection.pending_reasons(
        "close", historical_cutoff=cutoff if historical else None,
    ) == {"ledger_unavailable": 1}
    assert reflection.resolved_on(("close",), cutoff, config.scheduler.timezone) == []
    assert reflection.pending_count("close") == 1
    ledger.path.write_bytes(original_bytes)
    reflection = JobReflection(config.memory_dir)
    (result,) = reflection.resolve_pending("close", resolve, as_of=cutoff, historical=historical)
    assert "2026-11-24 核验时原仓已平仓" in format_reflection_observations(result.actuals["positions"])
    assert reflection.pending_count("close") == int(historical)
    assert reflection.resolve_pending("close", resolve, as_of=cutoff, historical=historical) == []


def test_history_retry_does_not_overwrite_or_consume_online_reflection(config, monkeypatch):
    from types import SimpleNamespace
    from trade_compass_agent.runtime.market_stack import MarketStack

    live_day = date(2026, 11, 24)
    historical_day = date(2026, 11, 22)
    clock = live_day
    live_prices = {"000001": 11}
    dated_prices = {"000001": 10.5}
    feedback = []
    monkeypatch.setattr("trade_compass_agent.ops.reflection_resolver._local_today", lambda _: clock)
    monkeypatch.setattr(MarketStack, "from_config", lambda _: SimpleNamespace(provider=None))
    monkeypatch.setattr("trade_compass_agent.ops.outcome_feedback.apply_outcome_feedback",
                        lambda pending, actuals, *_: feedback.append((pending.run_id, actuals)))
    monkeypatch.setattr("trade_compass_agent.portfolio.planning.dated_close_references",
                        lambda _, symbols, day, **kwargs: {
                            symbol: {"close": dated_prices[symbol]} for symbol in symbols if symbol in dated_prices
                        } if day == historical_day else {})
    monkeypatch.setattr(JsonPaperPortfolio, "positions_with_market_prices", lambda self, _: [
        replace(row, last_price=live_prices[row.symbol], price_is_fresh=True) if row.symbol in live_prices else row
        for row in self.positions()
    ])
    ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    symbols = ("000001", "000002")
    for symbol in symbols:
        ledger.record(PaperTrade(symbol, AccountKind.SHORT_STOCK, "buy", 100, 10,
                                 datetime(2026, 11, 18, 10), "fixture", trade_id=symbol))
    reflection = JobReflection(config.memory_dir)
    reflection.store_pending("close", "same-run", run_date=date(2026, 11, 19), predictions={
        "mark_to_market": {"positions": [{"symbol": symbol, "account": "short_stock", "pnl_pct": 0,
                                             "entry_trade_ids": [symbol]} for symbol in symbols]},
    })

    def resolve(day):
        return resolve_all_job_reflections(config.memory_dir, config, job_ids=("close",), as_of=day)

    assert resolve(live_day) == {}
    assert reflection.pending_reasons("close") == {"stale_quote": 1}
    clock = date(2026, 11, 26)  # The live age is now over five days; the historical cutoff is still within the window.
    assert resolve(historical_day) == {}
    assert resolve(date(2026, 11, 21)) == {}
    reflection = JobReflection(config.memory_dir)
    assert reflection.pending_reasons("close", historical_cutoff=historical_day) == {
        "historical_quote_unavailable": 1,
    }
    assert reflection.pending_reasons("close") == {"stale_quote": 1}
    assert reflection.pending_count("close") == 1 and not feedback

    dated_prices = {"000002": 12}  # The already verified first close cannot be fetched again.
    (historical,) = resolve(historical_day)["close"]
    assert historical.historical
    assert [row["observed_on"] for row in historical.actuals["positions"]] == [historical_day.isoformat()] * 2
    assert [row["actual_pnl_pct"] for row in historical.actuals["positions"]] == [5, 20]
    assert reflection.pending_count("close") == 1 and not feedback
    assert resolve(historical_day) == {}
    assert reflection.pending_reasons("close") == {"stale_quote": 1}

    live_prices = {"000002": 13}  # The first live quote cannot be fetched again either.
    (live,) = resolve(clock)["close"]
    assert not live.historical
    assert [row["actual_pnl_pct"] for row in live.actuals["positions"]] == [10, 30]
    assert [row["observed_on"] for row in live.actuals["positions"]] == [live_day.isoformat(), clock.isoformat()]
    assert reflection.pending_count("close") == 0
    assert feedback == [("same-run", live.actuals)]
    assert reflection.resolved_on(("close",), historical_day, config.scheduler.timezone) == [historical]
    other_day = date(2026, 11, 21)
    reflection = JobReflection(config.memory_dir)
    assert reflection.pending_reasons("close", historical_cutoff=other_day) == {"historical_quote_unavailable": 1}
    monkeypatch.setattr("trade_compass_agent.portfolio.planning.dated_close_references",
                        lambda _, symbols, *_a, **_kw: {symbol: {"close": 12} for symbol in symbols})
    (other_history,) = resolve(other_day)["close"]
    assert other_history.historical and other_history.resolved_for == other_day.isoformat()
    assert reflection.pending_reasons("close", historical_cutoff=other_day) == {}
    assert feedback == [("same-run", live.actuals)]


def test_historical_reflection_uses_effective_execution_days_across_timezones(config, monkeypatch):
    from types import SimpleNamespace
    from trade_compass_agent.runtime.market_stack import MarketStack

    config = replace(config, scheduler=replace(config.scheduler, timezone="America/Los_Angeles"))
    monkeypatch.setattr("trade_compass_agent.ops.reflection_resolver._local_today", lambda _: date(2026, 11, 25))
    monkeypatch.setattr(MarketStack, "from_config", lambda _: SimpleNamespace(provider=None))
    ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    for side, identity, stamp, source in (
        ("buy", "legacy", datetime(2026, 11, 20, 9), "legacy_import"),
        ("sell", "market", datetime(2026, 11, 24, 9, 45), "market_quote"),
        ("buy", "future", datetime.fromisoformat("2026-11-24T16:30:00+00:00"), "user_confirmed"),
    ):
        ledger.record(PaperTrade("000001", AccountKind.SHORT_STOCK, side, 100, 10, stamp, "fixture",
                                 trade_id=identity, price_source=source))
    original = ledger.path.read_bytes()
    pending = PendingReflection(
        job_id="close", run_id="timezone-exit", run_date="2026-11-21", summary="按期核对原持仓",
        predictions={"mark_to_market": {"positions": [
            {"symbol": "000001", "account": "short_stock", "pnl_pct": 0, "entry_trade_ids": ["legacy"]},
        ]}},
    )
    before_exit = resolve_pending_with_market(pending, config, as_of=date(2026, 11, 22))
    assert isinstance(before_exit, DeferredReflection)
    assert before_exit.reason == "historical_quote_unavailable"
    actuals, _ = resolve_pending_with_market(pending, config, as_of=date(2026, 11, 23))
    assert actuals["positions"] == [
        {"symbol": "000001", "account": "short_stock", "predicted_pnl_pct": 0, "status": "closed",
         "observed_on": "2026-11-23"},
    ]
    assert ledger.path.read_bytes() == original


def test_restart_repairs_committed_reflection_search_without_replaying_feedback(config, monkeypatch):
    from trade_compass_agent.memory.memory_store import MemoryStore
    from trade_compass_agent.memory.tree.search import reindex_memory_vault, search_memory_chunks
    from trade_compass_agent.ops import outcome_feedback

    config = replace(config, memory=replace(config.memory, governance=replace(
        config.memory.governance, outcome_advisor_enabled=False,
    )))
    resolver = JobReflection(config.memory_dir)
    applied = []
    monkeypatch.setattr(outcome_feedback, "apply_outcome_feedback", lambda pending, *_: applied.append(pending.run_id))
    store = MemoryStore(config.memory_dir)
    resolver.store_pending("close", "older", summary="第一条已提交旧反思", run_date=date(2026, 11, 18))
    resolver.resolve_pending("close", mem_store=store, config=config)
    resolver.store_pending("close", "interrupted", summary="第二条重启应恢复", run_date=date(2026, 11, 19))

    class Interrupted(BaseException):
        pass

    def crash(*_):
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(JobReflection, "_index_resolved", crash)
        with pytest.raises(Interrupted):
            resolver.resolve_pending("close", mem_store=store, config=config)

    reopened = JobReflection(config.memory_dir)
    assert reopened.pending_count("close") == 1
    assert not search_memory_chunks(config.memory_dir, "第二条重启应恢复")
    assert reopened.resolve_pending("close", mem_store=store, config=config) == []
    assert applied == ["older", "interrupted"]
    assert reopened.pending_count("close") == 0
    assert reopened.resolve_pending("close", mem_store=store, config=config) == []

    for rebuild in (False, True):
        if rebuild:
            reindex_memory_vault(config.memory_dir)
        for phrase in ("第一条已提交旧反思", "第二条重启应恢复"):
            (hit,) = search_memory_chunks(config.memory_dir, phrase)
            assert phrase in hit.content and hit.path.endswith("close/resolved.jsonl")
