"""End-to-end consumer regressions for the closed-loop recovery fixes."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from trade_compass_agent.config import AgentConfig, AppConfig, LLMConfig
from trade_compass_agent.data import SampleProvider
from trade_compass_agent.data.providers import LocalBarCacheProvider
from trade_compass_agent.domain import AccountKind, Bar, PaperTrade
from trade_compass_agent.domain.signals import SignalRating, TradingSignal
from trade_compass_agent.evaluation.follow_through import FollowThroughEvaluator
from trade_compass_agent.evaluation.rule_performance import RulePerformanceEvaluator
from trade_compass_agent.evaluation.signal_migration import reconcile_historical_signals
from trade_compass_agent.evaluation.signal_tracker import SignalTracker
from trade_compass_agent.llm.providers import ChatCompletion, ToolCall
from trade_compass_agent.memory.capture_hooks import should_capture
from trade_compass_agent.memory.memory_store import MemoryStore
from trade_compass_agent.memory.observation_store import ObservationStore
from trade_compass_agent.memory.promotion import apply_promotions, rank_promotion_candidates
from trade_compass_agent.memory.skill_store import SkillStore
from trade_compass_agent.memory.write_gate import SemanticWriteGate
from trade_compass_agent.ops.audit import JsonAuditLog
from trade_compass_agent.ops.job_definition import StepContext, StepOutput
from trade_compass_agent.ops.reflection import JobReflection, PendingReflection
from trade_compass_agent.ops.reflection_resolver import make_market_resolve_fn, resolve_pending_with_market
from trade_compass_agent.portfolio import JsonPaperPortfolio
from trade_compass_agent.portfolio.accounts import AccountStore
from trade_compass_agent.portfolio.trading_policy import AutonomousTradingStore
from trade_compass_agent.runtime import loop
from trade_compass_agent.runtime.report_quality import assess_data_quality, report_issues
from trade_compass_agent.runtime.tools import builtin_operations, portfolio as portfolio_tools
from trade_compass_agent.runtime.tools.portfolio import revoke_and_reconcile_paper_trade, tool_place_paper_trade
from trade_compass_agent.runtime.tools.registry import ToolRegistry
from trade_compass_agent.runtime.tools.signals import tool_emit_signal


def test_trading_signal_follow_through_rule_attribution_and_summaries(tmp_path: Path):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    stack = SimpleNamespace(config=config)
    provider = SampleProvider()
    from trade_compass_agent.ops.trading_calendar import is_trading_day

    bars = [bar for bar in provider.get_bars("600519", timeframe="1d", limit=180)
            if is_trading_day(bar.timestamp.date())]
    signal_day = bars[-10].timestamp

    # Emit buy, strong_sell, and hold signals via the real tool
    buy_res = json.loads(tool_emit_signal(
        stack,
        symbol="600519",
        rating="buy",
        confidence=0.8,
        reasoning="趋势向上",
        source_skills=["buy-sell-decision-framework"],
    ))
    sell_res = json.loads(tool_emit_signal(
        stack,
        symbol="600519",
        rating="strong_sell",
        confidence=0.85,
        reasoning="破位走弱",
        source_skills=["risk-veto"],
    ))
    hold_res = json.loads(tool_emit_signal(
        stack,
        symbol="600519",
        rating="hold",
        confidence=0.6,
        reasoning="继续观察",
        source_skills=["key-level-tracking"],
    ))
    assert buy_res["status"] == sell_res["status"] == hold_res["status"] == "recorded"

    # Rewrite audit timestamps into historical bar window so 5-day follow-through completes
    audit_path = config.data_dir / "audit.jsonl"
    rewritten = []
    for line in audit_path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        row["timestamp"] = signal_day.isoformat()
        rewritten.append(json.dumps(row, ensure_ascii=False))
    audit_path.write_text("\n".join(rewritten) + "\n", encoding="utf-8")

    audit = JsonAuditLog(audit_path)
    frozen = SimpleNamespace(get_bars=lambda *args, **kwargs: bars)
    ft_report = FollowThroughEvaluator(frozen).evaluate(audit.events, limit=50)
    assert len(ft_report.results) == 3
    by_action = {r.action: r for r in ft_report.results}
    assert by_action["buy"].return_1d == -by_action["strong_sell"].return_1d
    metrics = {m.name: m.value for m in ft_report.metrics}
    assert metrics["sample_count"] == 3
    assert metrics["directional_count"] == 2
    assert metrics["hold_count"] == 1
    assert metrics["return_1d_count"] == 2  # Hold excluded from directional hit rate

    rule_report = RulePerformanceEvaluator(
        data_dir=config.data_dir, memory_dir=config.memory_dir, provider=frozen
    ).evaluate(limit=50)
    rows = {r.rule_id: r for r in rule_report.rows}
    assert rows["buy-sell-decision-framework"].signal_count == 1
    assert rows["buy-sell-decision-framework"].layer == "skill"
    assert rows["buy-sell-decision-framework"].win_rate_1d is not None
    assert rows["key-level-tracking"].signal_count == 1
    assert rows["key-level-tracking"].win_rate_1d is None  # Hold does not distort win rate

    # Verify default RulePerformanceEvaluator (no injected provider) reads historical/short LocalBarCacheProvider bars
    cache = LocalBarCacheProvider(config.data_dir / "market_cache")
    cache.write_bars("600519", "1d", bars[-30:-2], requested_limit=28)  # Stale & <180 bars, yet covers signal_day+5d
    default_rule_report = RulePerformanceEvaluator(
        data_dir=config.data_dir, memory_dir=config.memory_dir
    ).evaluate(limit=50)
    assert not default_rule_report.warnings
    default_rows = {r.rule_id: r for r in default_rule_report.rows}
    assert default_rows["buy-sell-decision-framework"].avg_return_1d == rows["buy-sell-decision-framework"].avg_return_1d

    ctx = StepContext(config=config, date=signal_day.date(), job_id="postmarket", run_id="r1")
    daily_out = asyncio.run(builtin_operations.write_audit_summary(ctx))
    daily_md = Path(daily_out.data["artifact"]).read_text(encoding="utf-8")
    assert "(none)" not in daily_md and "600519" in daily_md

    weekly_out = asyncio.run(builtin_operations.write_weekly_summary(ctx))
    weekly_md = Path(weekly_out.data["artifact"]).read_text(encoding="utf-8")
    assert "(none)" not in weekly_md and "600519" in weekly_md

    # Verify non-entry signals are tracked as 'observed', not 'pending'
    tracked = {r.signal_id: r for r in SignalTracker(config.data_dir)._load_all()}
    assert tracked[buy_res["signal_id"]].status == "pending"
    assert tracked[sell_res["signal_id"]].status == "observed"
    assert tracked[hold_res["signal_id"]].status == "observed"


def test_autonomous_buy_auto_creates_signal_and_closes_on_sell_and_expires_stale(tmp_path: Path, monkeypatch):
    now = datetime(2026, 11, 26, 13, 36, 40)
    config = AppConfig(
        data_dir=tmp_path / "data",
        memory_dir=tmp_path / "memory",
        data_provider="sample",
        agent=AgentConfig(llm_session_titles=False),
    )
    monkeypatch.setattr(portfolio_tools, "_market_now", lambda: now)
    monkeypatch.setattr("trade_compass_agent.ops.trading_calendar.is_trading_day", lambda day: True)
    AccountStore(config.data_dir / "accounts.json").update("short_stock", capital=100_000)
    AutonomousTradingStore(config.data_dir).set_enabled(True)

    stack = SimpleNamespace(
        config=config,
        provider=SimpleNamespace(get_bars=lambda *a, **k: [
            Bar(symbol="002042", timestamp=now, open=3.99, high=4.02, low=3.74, close=3.99, volume=50000)
        ]),
    )
    registry = ToolRegistry(stack, memory_actor="scheduler")
    registry.execute("load_skill", {"name": "autonomous-paper-trading"})

    # 1) Missing 'side' argument returns deterministic trade_rejected + invalid_arguments
    bad = json.loads(registry.execute("place_paper_trade", {
        "symbol": "002042", "quantity": 1000, "account": "short_stock", "reason": "漏传side测试",
    }))
    assert bad["trade_rejected"] is True
    assert bad["error_type"] == "invalid_arguments"
    assert bad["execution_started"] is False

    # 2) Subsequent valid autonomous buy auto-creates and links a TradingSignal
    good = json.loads(registry.execute("place_paper_trade", {
        "symbol": "002042", "side": "buy", "quantity": 1000, "account": "short_stock", "reason": "回踩确认买入",
    }))
    assert good["status"] == "executed"
    assert good["signal_id"]

    # Check report quality on the combined tool log (exact 11/26 13:36 scenario)
    tool_log = [("place_paper_trade", json.dumps(bad)), ("place_paper_trade", json.dumps(good))]
    quality = assess_data_quality(tool_log, auxiliary_memory_scopes=frozenset({"trade-log", "market-notes"}))
    assert not quality.degraded
    assert not any("暂不可用" in w for w in quality.warnings)
    assert bad["error"] in quality.execution_warnings

    tracker = SignalTracker(config.data_dir)
    active = tracker.get_active()
    assert len(active) == 1 and active[0].signal_id == good["signal_id"]
    assert "autonomous-paper-trading" in active[0].source_skills

    # 3) Next-day sell closes the tracked signal with FIFO net PnL
    next_day = now + timedelta(days=1)
    monkeypatch.setattr(portfolio_tools, "_market_now", lambda: next_day)
    stack.provider.get_bars = lambda *a, **k: [
        Bar(symbol="002042", timestamp=next_day, open=4.30, high=4.35, low=4.20, close=4.30, volume=60000)
    ]
    sold = json.loads(registry.execute("place_paper_trade", {
        "symbol": "002042", "side": "sell", "quantity": 1000, "account": "short_stock", "reason": "止盈卖出",
    }))
    assert sold["status"] == "executed"
    closed = tracker.get_closed(outcome_basis="execution_net_pnl")
    assert len(closed) == 1 and closed[0].signal_id == good["signal_id"]
    assert closed[0].outcome == "win"

    # 4) Stale unexecuted buy signal expires cleanly
    stale = json.loads(tool_emit_signal(
        stack, symbol="600519", rating="buy", confidence=0.75, reasoning="候选未触发",
    ))
    records = tracker._load_all()
    for r in records:
        if r.signal_id == stale["signal_id"]:
            r.emitted_at = (now - timedelta(days=10)).isoformat()
    tracker._save_all(records)
    assert tracker.expire_pending(as_of=now.date(), max_trading_days=5) == 1
    reloaded = {r.signal_id: r for r in tracker._load_all()}
    assert reloaded[stale["signal_id"]].status == "expired"


def test_interrupted_paper_trade_reconciles_from_ledger_and_blocks_late_commit(tmp_path: Path):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    AccountStore(config.data_dir / "accounts.json").update("short_stock", capital=50_000)
    stack = SimpleNamespace(config=config, provider=SampleProvider())

    # Case A: Trade already committed before timeout -> recovered as 'executed'
    committed_raw = tool_place_paper_trade(
        stack,
        symbol="000001",
        side="buy",
        quantity=100,
        price=10.0,
        price_source="user_confirmed",
        account="short_stock",
        trade_id="committed-order-01",
    )
    assert json.loads(committed_raw)["status"] == "executed"
    reconciled = revoke_and_reconcile_paper_trade(config.data_dir, config.trading_costs, "committed-order-01")
    assert reconciled is not None
    assert json.loads(reconciled)["trade_id"] == "committed-order-01"

    # Case B: Trade had NOT committed when revoked -> returns None and blocks any late commit
    assert revoke_and_reconcile_paper_trade(config.data_dir, config.trading_costs, "late-order-02") is None
    late_attempt = json.loads(tool_place_paper_trade(
        stack,
        symbol="000001",
        side="buy",
        quantity=100,
        price=10.0,
        price_source="user_confirmed",
        account="short_stock",
        trade_id="late-order-02",
    ))
    assert late_attempt["trade_rejected"] is True
    assert late_attempt["code"] == "execution_timed_out_before_commit"


def test_scheduled_memory_verification_catches_real_conflicts_without_degrading_turn(tmp_path: Path, monkeypatch):
    pulse = json.dumps({
        "timestamp": "2026-11-26T10:05:33",
        "_meta": {"retrieved_at": "2026-11-26T10:05:33+08:00"},
        "indices": [{"name": "上证指数", "price": 3260.0, "date": "2026-11-26", "time": "10:05:30"}],
        "sectors": [{"name": "电子信息", "change_pct": 5.7}],
        "limit_up": {"count": 60, "strong_count": 12, "top_industries": ["电子信息"]},
    }, ensure_ascii=False)
    ma = json.dumps({
        "symbol": "002042",
        "ma": {"MA5": 3.89, "MA10": 3.789, "MA20": 3.542, "MA60": 3.656},
    }, ensure_ascii=False)
    receipts = [("get_market_pulse", pulse), ("compute_ma", ma)]

    # Interactive report_issues has zero false positives on valid multi-clause Chinese comparisons / subsets
    assert report_issues("成本3.80元、现价4.20元高于压力位4.00元。", receipts, reference_date="2026-11-26") == []
    assert report_issues("002042短期均线呈多头排列（MA5>MA10>MA20），计划止损3.60元、目标4.60元。", receipts, reference_date="2026-11-26") == []

    # Scheduled write_memory enforces unverified execution guard + review_report_evidence,
    # keeping built-in autonomous_trading non-degraded on auxiliary trade-log rejection
    # while custom prompt jobs still degrade on unrecovered fact_check_failed.
    completions = [
        ChatCompletion(content=None, tool_calls=[
            ToolCall("p", "get_market_pulse", "{}"),
            ToolCall("m", "write_memory", json.dumps({"scope": "trade-log", "content": "本轮已买入002042共2000股。"})),
        ]),
        ChatCompletion(content="本轮盘中观察完成，暂不交易。"),
    ]
    monkeypatch.setattr(loop, "create_chat_client", lambda *_: SimpleNamespace(
        stream_complete=lambda *a, **k: completions.pop(0)))
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    config = AppConfig(
        data_dir=tmp_path / "data",
        memory_dir=tmp_path / "memory",
        data_provider="sample",
        llm=LLMConfig(provider="disabled"),
        agent=AgentConfig(learning_enabled=False, llm_session_titles=False),
    )
    agent = loop.AgentLoop.from_config(config, memory_actor="scheduler", report_date="2026-11-26")
    monkeypatch.setattr(agent._tools, "execute", lambda name, args: pulse if name == "get_market_pulse" else tool_emit_signal(SimpleNamespace(config=config)))
    resp = agent.run_turn("执行盘中检查", session_id="scheduler-autonomous_trading-test")
    assert not resp.degraded
    assert any("记忆未保存（trade-log）" in w for w in resp.warnings)
    assert not list((config.memory_dir / "tree").rglob("*.md"))

    # Custom prompt job writing memory still degrades if memory validation fails
    prompt_completions = [
        ChatCompletion(content=None, tool_calls=[
            ToolCall("m2", "write_memory", json.dumps({"scope": "trade-log", "content": "本轮已买入002042共2000股。"})),
        ]),
        ChatCompletion(content="归档尝试结束。"),
    ]
    monkeypatch.setattr(loop, "create_chat_client", lambda *_: SimpleNamespace(
        stream_complete=lambda *a, **k: prompt_completions.pop(0)))
    resp_prompt = agent.run_turn("保存归档笔记", session_id="scheduler-prompt-custom-1-2026-11-26")
    assert resp_prompt.degraded


def test_promotion_excludes_recall_echoes_and_runs_quality_gate_after_refinement(tmp_path: Path):
    assert not should_capture("search_memory", '{"query":"300406 九强生物","results":[{"content":"涨停12家"}]}')
    assert not should_capture("load_skill", "涨停策略说明")
    assert not should_capture("recall_timeline", "涨停池锁定12")

    obs_store = ObservationStore(tmp_path / "observations.db")
    # Flood store with 30 search_memory echoes AND 60 (> limit=50) raw [tool] k=v; k=v headers
    for i in range(30):
        obs_store.append(f"echo-{i}", "search_memory", f"[search_memory] query=300406 九强生物 {i}", importance=9, concepts=["300406"])
    for i in range(60):
        obs_store.append(f"kv-{i}", "get_market_pulse", f"[get_market_pulse] timestamp=2026-11-26; breadth={i}; sectors=电子", importance=9, concepts=["电子"])
    for o in obs_store.recent(limit=100):
        obs_store.mark_consolidated([o.id])
        for d in range(6):
            obs_store.record_recall([o.id], session_id=f"s-{d}")

    # Add 2 genuine market/signal observations that carry concrete dates/prices in raw summary
    obs_store.append("real-1", "emit_signal", '{"symbol":"002042","rating":"buy","entry_price":3.99,"date":"2026-11-26"} 回踩MA20企稳缩量后放量', importance=8, concepts=["回踩", "MA20"])
    obs_store.append("real-2", "analyze_portfolio", "今天收盘价站稳MA20，回踩企稳案例验证有效", importance=8, concepts=["回踩", "MA20"])
    for o in obs_store.recent(limit=5):
        if o.tool_name in {"emit_signal", "analyze_portfolio"}:
            obs_store.mark_consolidated([o.id])
            obs_store.record_recall([o.id], session_id="sa")
            obs_store.record_recall([o.id], session_id="sb")
            obs_store.bump_daily([o.id])

    skill_store = SkillStore(tmp_path / "memory" / "skills")
    mem_store = MemoryStore(tmp_path / "memory", write_gate=SemanticWriteGate(skill_store=skill_store))
    ranked = rank_promotion_candidates(obs_store, min_signal=3, limit=50, skill_store=skill_store)
    assert len(ranked) == 2
    assert all(c.observation.tool_name != "search_memory" for c in ranked)

    # Also verify unclosed <think> is safely skipped rather than written to KNOWLEDGE.md
    from trade_compass_agent.memory.promotion import _strip_reasoning_tags
    assert _strip_reasoning_tags("<think>未闭合的思考链内容") == ""

    def fake_llm(system: str, user: str) -> str:
        if "记忆提炼引擎" in system:
            return "<think>先去除日期与价格</think>趋势股回踩MA20缩量企稳并伴随板块资金回流时分批建仓胜率更高。"
        return json.dumps({
            "verdict": "KNOWLEDGE",
            "reason": "具备两次独立案例支撑且去除具体日期价格",
            "refined": "趋势股回踩MA20缩量企稳并伴随板块资金回流时，优先于追高突破分批建仓。",
        }, ensure_ascii=False)

    results = apply_promotions(ranked, mem_store, obs_store, threshold=0.3, llm_call=fake_llm, skill_store=skill_store)
    assert len(results) == 1 and results[0].verdict == "KNOWLEDGE"
    assert len(mem_store.list_active("memory")) == 1


def test_workflow_step_snapshots_resolve_deferred_reflection_and_historical_migration_preview(tmp_path: Path, monkeypatch):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    pos = SimpleNamespace(symbol="002042", account=AccountKind.SHORT_STOCK, price_is_fresh=True, avg_cost=3.99, last_price=4.32)
    monkeypatch.setattr(
        "trade_compass_agent.portfolio.JsonPaperPortfolio",
        lambda *a, **k: SimpleNamespace(positions_with_market_prices=lambda provider: [pos]),
    )
    monkeypatch.setattr(
        "trade_compass_agent.runtime.market_stack.MarketStack.from_config",
        lambda cfg: SimpleNamespace(provider=SimpleNamespace()),
    )

    pending = PendingReflection(
        job_id="close",
        run_id="r-close",
        run_date="2026-11-26",
        predictions={
            "workflow": {
                "workflow_id": "close_check",
                "step_snapshots": {
                    "mark_to_market": {
                        "positions": [{"symbol": "002042", "account": "short_stock", "pnl_pct": 0.0, "price_is_fresh": True}]
                    },
                    "exit_check": {"alerts": []},
                },
            }
        },
        summary="close_check: 收盘分析",
    )
    resolved = resolve_pending_with_market(pending, config, as_of=date(2026, 11, 27))
    assert resolved is not None
    actuals, lesson = resolved
    assert "无持仓快照" not in lesson
    assert actuals["positions"][0]["symbol"] == "002042"
    assert actuals["positions"][0]["actual_pnl_pct"] > 8.0


def test_historical_migration_preview_and_apply(tmp_path: Path):
    # Historical migration: preview leaves files untouched; apply links unambiguous 1-to-1 and skips ambiguous
    mig_dir = tmp_path / "mig_data"
    mig_dir.mkdir()
    tracker = SignalTracker(mig_dir)
    tracker.track_signal({"signal_id": "sig-601598", "symbol": "601598", "rating": "buy", "confidence": 0.8,
                          "timestamp": "2026-11-19T09:15:00", "account": "short_stock"})
    tracker.track_signal({"signal_id": "sig-hold", "symbol": "600519", "rating": "hold", "confidence": 0.6,
                          "timestamp": "2026-11-10T09:15:00"})
    # Force legacy 'pending' on hold to simulate pre-fix tracking file
    rows = tracker._load_all()
    for r in rows:
        r.status = "pending"
    tracker._save_all(rows)

    real_portfolio = JsonPaperPortfolio(mig_dir / "paper_trades.jsonl")
    real_portfolio.record(PaperTrade(
        symbol="601598", account=AccountKind.SHORT_STOCK, side="buy", quantity=1000,
        price=7.00, timestamp=datetime(2026, 11, 19, 10, 5), reason="历史买入", trade_id="buy-601598",
    ))
    real_portfolio.record(PaperTrade(
        symbol="601598", account=AccountKind.SHORT_STOCK, side="sell", quantity=1000,
        price=7.13, timestamp=datetime(2026, 11, 23, 9, 36), reason="历史卖出", trade_id="sell-601598",
    ))

    before_trades = (mig_dir / "paper_trades.jsonl").read_bytes()
    preview = reconcile_historical_signals(mig_dir, apply=False, as_of=date(2026, 11, 28))
    assert preview["mode"] == "preview"
    assert preview["unambiguous_matches_count"] == 1
    assert preview["non_entry_pending_to_observed"] == 1
    assert (mig_dir / "paper_trades.jsonl").read_bytes() == before_trades

    applied = reconcile_historical_signals(mig_dir, apply=True, as_of=date(2026, 11, 28))
    assert applied["mode"] == "applied" and Path(applied["backup_dir"]).is_dir()
    closed = tracker.get_closed(outcome_basis="execution_net_pnl")
    assert len(closed) == 1 and closed[0].signal_id == "sig-601598"
    assert closed[0].attribution_status == "migrated_historical"


def test_eastmoney_board_secondary_host_recovery_and_weixin_poll_diagnostics(tmp_path: Path, monkeypatch, caplog):
    from http.client import RemoteDisconnected
    import httpx
    from trade_compass_agent.channels.weixin import WeixinBotAdapter
    from trade_compass_agent.data import sector_boards

    monkeypatch.setattr(sector_boards, "rate_limit_domain", lambda _url: None)
    calls: list[str] = []

    def fake_get(url: str, **kwargs):
        calls.append(url)
        if "17.push2.eastmoney.com" in url:
            raise RemoteDisconnected("Remote end closed connection without response")
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"data": {"diff": [{"f14": "半导体", "f3": 3.25, "f128": "北方华创"}]}},
        )

    monkeypatch.setattr("requests.get", fake_get)
    rows = sector_boards.fetch_eastmoney_board_rows(board_type="industry", limit=5)
    assert len(rows) == 1 and rows[0]["f14"] == "半导体"
    assert len(calls) == 2 and "push2.eastmoney.com" in calls[1]

    # WeixinBotAdapter: ReadTimeout does not emit empty warning; ConnectError("") logs class name
    cred = tmp_path / "weixin.json"
    cred.write_text('{"token":"tok","bot_id":"b1"}', encoding="utf-8")
    adapter = WeixinBotAdapter(credentials_path=str(cred))
    poll_events = [httpx.ReadTimeout(""), httpx.ConnectError("")]

    async def fake_poll():
        if poll_events:
            err = poll_events.pop(0)
            if isinstance(err, httpx.ConnectError):
                adapter._running = False
            raise err
        adapter._running = False
        return []

    monkeypatch.setattr(adapter, "_poll_updates", fake_poll)
    async def fast_sleep(_d):
        return None
    monkeypatch.setattr("asyncio.sleep", fast_sleep)
    with caplog.at_level("WARNING"):
        asyncio.run(adapter.start_listening())
    warnings = [r.message for r in caplog.records]
    assert len(warnings) == 1
    assert "ConnectError" in warnings[0] and "error: ," not in warnings[0]


def test_review_counterexamples_cache_gap_premarket_reflection_and_utc_migration(tmp_path: Path, monkeypatch):
    # 1) Short later bar cache (starting Oct 30) must NOT fabricate returns for an Oct 15 signal
    data_dir = tmp_path / "data"
    mem_dir = tmp_path / "memory"
    cache = LocalBarCacheProvider(data_dir / "market_cache", allow_historical=True)
    later_bars = [
        Bar(symbol="002042", timestamp=datetime(2026, 10, 30) + timedelta(days=i), open=4.0, high=4.2, low=3.9, close=4.0 + i * 0.05, volume=10000)
        for i in range(10)
    ]
    cache.write_bars("002042", "1d", later_bars, requested_limit=10)
    audit = JsonAuditLog(data_dir / "audit.jsonl")
    ev_row = audit.record(
        event_type="trading_signal",
        summary="002042 buy",
        payload={"signal_id": "sig-oct15", "symbol": "002042", "rating": "buy", "source_skills": ["intraday-tech"]},
    )
    audit_lines = [json.loads(line) for line in (data_dir / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    audit_lines[0]["timestamp"] = "2026-10-15T10:00:00"
    (data_dir / "audit.jsonl").write_text(json.dumps(audit_lines[0]) + "\n", encoding="utf-8")

    ft = FollowThroughEvaluator(cache).evaluate(JsonAuditLog(data_dir / "audit.jsonl").events, limit=10)
    assert len(ft.results) == 1 and ft.results[0].audit_id == ev_row.id
    assert ft.results[0].status == "no_entry_bar" and ft.results[0].return_1d is None
    assert any("cached bars start at 2026-10-30" in w for w in ft.warnings)

    # 2) Premarket morning_plan snapshot with price_is_fresh=False drains cleanly with zero market fetches
    config = AppConfig(data_dir=data_dir, memory_dir=mem_dir, data_provider="sample")
    monkeypatch.setattr(
        "trade_compass_agent.runtime.market_stack.MarketStack.from_config",
        lambda _cfg: (_ for _ in ()).throw(AssertionError("must not fetch live market for non-fresh premarket snapshot")),
    )
    mp_pending = PendingReflection(
        job_id="morning_plan",
        run_id="r-mp",
        run_date="2026-11-26",
        predictions={
            "workflow": {
                "step_snapshots": {
                    "portfolio_check": {
                        "positions": [{"symbol": "002042", "account": "short_stock", "price_is_fresh": False, "pnl_pct": 0.0}]
                    }
                }
            }
        },
        summary="morning_plan: 晨间计划",
    )
    mp_res = resolve_pending_with_market(mp_pending, config, as_of=date(2026, 11, 27))
    assert mp_res is not None and "盘前无实时估值基线" in mp_res[1]

    # 3) UTC signal at 02:00Z (= 10:00 CST) must NOT match a 09:35 CST buy; empty rating "" must NOT match
    mig_dir = tmp_path / "utc_mig"
    mig_dir.mkdir()
    tracker = SignalTracker(mig_dir)
    tracker.track_signal({"signal_id": "sig-after-buy-utc", "symbol": "002042", "rating": "buy", "confidence": 0.8,
                          "timestamp": "2026-11-19T02:00:00Z", "account": "short_stock"})
    tracker.track_signal({"signal_id": "sig-empty-rating", "symbol": "002042", "rating": "", "confidence": 0.5,
                          "timestamp": "2026-11-19T09:10:00", "account": "short_stock"})
    rows = tracker._load_all()
    for r in rows:
        r.status = "pending"
    tracker._save_all(rows)
    pf = JsonPaperPortfolio(mig_dir / "paper_trades.jsonl")
    pf.record(PaperTrade(
        symbol="002042", account=AccountKind.SHORT_STOCK, side="buy", quantity=1000,
        price=3.99, timestamp=datetime(2026, 11, 19, 9, 35), reason="早盘买入", trade_id="buy-0935",
    ))
    preview = reconcile_historical_signals(mig_dir, apply=False, as_of=date(2026, 11, 28))
    assert preview["unambiguous_matches_count"] == 0
    assert preview["non_entry_pending_to_observed"] == 1


def _strip_new_trade_fields(ledger):
    # The 0.5.16 Decision Journal rewrite serializes ledger rows without these fields.
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    for row in rows:
        row.pop("execution_signal", None)
        row.pop("signal_attribution", None)
    ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))


@pytest.mark.parametrize(("failed_file", "torn", "rolled_back"), [
    ("paper_trades.jsonl", False, False),
    ("signals.jsonl", False, False),
    ("audit.jsonl", False, False),
    ("signal_tracking.jsonl", False, False),
    ("signals.jsonl", True, False),
    ("audit.jsonl", True, False),
    ("signal_tracking.jsonl", True, False),
    ("signals.jsonl", False, True),
])
def test_auto_buy_publishes_only_committed_signals_and_repairs_after_restart(
    tmp_path, monkeypatch, failed_file, torn, rolled_back,
):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    now = datetime(2026, 11, 26, 13, 36)
    monkeypatch.setattr(portfolio_tools, "_market_now", lambda: now)
    AccountStore(config.data_dir / "accounts.json").update("short_stock", capital=50_000)
    AutonomousTradingStore(config.data_dir).set_enabled(True)
    provider = SimpleNamespace(get_bars=lambda *args, **kwargs: [
        Bar(symbol="002042", timestamp=now, open=4, high=4, low=4, close=4, volume=50_000)])
    registry = ToolRegistry(SimpleNamespace(config=config, provider=provider), memory_actor="scheduler")
    registry.execute("load_skill", {"name": "autonomous-paper-trading"})
    real_open = Path.open
    fragment = b'{"reasoning":"\xe4'
    prior_signal = None
    if torn:
        prior_signal = json.loads(tool_emit_signal(
            SimpleNamespace(config=config), symbol="600519", rating="hold", reasoning="观察",
        ))["signal_id"]

    def fail_append(path, mode="r", *args, **kwargs):
        if path.name == failed_file and mode == "a":
            if torn:
                with real_open(path, "ab") as log:
                    log.write(fragment)
            raise OSError("injected append failure")
        return real_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "open", fail_append)
        receipt = json.loads(registry.execute("place_paper_trade", {
            "symbol": "002042", "side": "buy", "quantity": 100, "reason": "回踩确认买入",
        }))

    ledger = config.data_dir / "paper_trades.jsonl"
    if rolled_back:
        assert json.loads(ledger.read_text())["execution_signal"]
        _strip_new_trade_fields(ledger)

    ctx = StepContext(config=config, date=now.date(), job_id="postmarket", run_id="after-restart")
    for _ in range(2):
        asyncio.run(builtin_operations.update_signal_tracker(ctx))

    trades = JsonPaperPortfolio(ledger).trades
    tracker = SignalTracker(config.data_dir)
    audited = JsonAuditLog(config.data_dir / "audit.jsonl").trading_signals()
    if failed_file == "paper_trades.jsonl":
        assert "error" in receipt
        assert not trades and not audited and not tracker.get_active()
        assert not (config.data_dir / "signals.jsonl").exists()
    else:
        assert receipt["status"] == "executed"
        assert len(trades) == len(tracker.get_active()) == 1
        assert trades[0].signal_id == receipt["signal_id"]
        expected_ids = {receipt["signal_id"]} | ({prior_signal} if prior_signal else set())
        signals = [json.loads(line) for line in (config.data_dir / "signals.jsonl").read_text().splitlines()]
        assert len(signals) == len(audited) == len(expected_ids)
        assert {s["signal_id"]: s for s in signals} == {e.payload["signal_id"]: e.payload for e in audited}
        assert {s["signal_id"] for s in signals} == expected_ids
        tracked = tracker.get_active()[0]
        assert tracked.entry_trade_ids == [trades[0].trade_id]
        assert tracked.source_skills == ["autonomous-paper-trading"]
    if torn:
        (backup,) = (config.data_dir / "recovery").glob(f"{failed_file}.partial-*")
        assert backup.read_bytes() == fragment


def test_audit_recovery_preserves_complete_records_and_leaves_interior_corruption_visible(tmp_path):
    path = tmp_path / "audit.jsonl"
    first = JsonAuditLog(path).record("recommendation", "保存的历史")
    path.write_bytes(path.read_bytes().removesuffix(b"\n"))
    second = JsonAuditLog(path).record("recommendation", "新的记录")
    assert [event.id for event in JsonAuditLog(path).events] == [first.id, second.id]

    one, two = path.read_bytes().splitlines(keepends=True)
    corrupt = one + b'{"bad":\n' + two
    path.write_bytes(corrupt)
    with pytest.raises(json.JSONDecodeError):
        JsonAuditLog(path)
    assert path.read_bytes() == corrupt
    assert not (tmp_path / "recovery").exists()


def test_l5_after_interrupted_buy_preserves_newer_stop_through_postmarket_recovery(tmp_path, monkeypatch):
    from datetime import timezone

    from trade_compass_agent.domain import signals as signal_domain
    from trade_compass_agent.runtime.specialists.situation import _load_recent_signals

    now = datetime(2026, 11, 26, 13, 36, 0, 100_000)

    class ScreenerClock(datetime):
        @classmethod
        def now(cls, tz=None):
            # Shanghai 13:36:00.200 is later than the naive Shanghai buy despite its lower UTC hour.
            instant = cls(2026, 11, 26, 5, 36, 0, 200_000, tzinfo=timezone.utc)
            return instant if tz else instant.replace(tzinfo=None)

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    monkeypatch.setattr(portfolio_tools, "_market_now", lambda: now)
    AccountStore(config.data_dir / "accounts.json").update("short_stock", capital=50_000)
    AutonomousTradingStore(config.data_dir).set_enabled(True)
    stack = SimpleNamespace(config=config, provider=SimpleNamespace(get_bars=lambda *a, **k: [
        Bar(symbol="002042", timestamp=now, open=10, high=10, low=10, close=10, volume=50_000),
    ]))
    registry = ToolRegistry(stack, memory_actor="scheduler")
    registry.execute("load_skill", {"name": "autonomous-paper-trading"})
    fragment = b'{"reasoning":"\xe4'
    open_file = Path.open

    def tear_signal(path, mode="r", *args, **kwargs):
        if path.name == "signals.jsonl" and mode == "a":
            with open_file(path, "ab") as stream:
                stream.write(fragment)
            raise OSError("interrupted after partial signal append")
        return open_file(path, mode, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "open", tear_signal)
        receipt = json.loads(registry.execute("place_paper_trade", {
            "symbol": "002042", "side": "buy", "quantity": 200, "reason": "买入",
        }))
    assert receipt["status"] == "executed"

    monkeypatch.setattr("trade_compass_agent.runtime.specialists.run.run_specialist", lambda *a, **k: json.dumps(
        {"signals": [{"symbol": "002042", "rating": "hold", "confidence": 0.7, "stop_loss": 9.8}]},
    ))
    with monkeypatch.context() as mp:
        mp.setattr(signal_domain, "datetime", ScreenerClock)
        screener = asyncio.run(builtin_operations.run_l5_screener(StepContext(
            config=config, date=now.date(), upstream={
                "screening": StepOutput(message="筛选", data={"candidates": [{"symbol": "002042"}]}),
            },
        )))
    assert screener.data["signals_emitted"] == 1
    new_signal = screener.data["signals"][0]["signal_id"]
    (backup,) = (config.data_dir / "recovery").glob("signals.jsonl.partial-*")
    assert backup.read_bytes() == fragment

    portfolio = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    portfolio.record(PaperTrade(symbol="002042", account=AccountKind.SHORT_STOCK, side="sell", quantity=100,
                                price=9.7, timestamp=now + timedelta(days=1), reason="部分平仓", trade_id="price-update"))
    monkeypatch.setattr(builtin_operations, "_load_portfolio_mtm", lambda _: (portfolio, portfolio.positions()))
    exits = StepContext(config=config, date=now.date(), upstream={"mark_to_market": StepOutput(
        message="估值", data={"positions": [{"symbol": "002042", "quantity": 100, "market_value": 970}]},
    )})
    for _ in range(2):
        tool = json.loads(portfolio_tools.tool_check_exit_signals(stack))
        job = asyncio.run(builtin_operations.check_exit_signals(exits))
        assert tool["positions_with_alerts"] == len(job.data["alerts"]) == 1
        assert "9.8" in tool["alerts"][0]["exit_reasons"][0] and "9.8" in job.data["alerts"][0]
        assert asyncio.run(builtin_operations.update_signal_tracker(exits)).data["active_count"] == 1

    events = JsonAuditLog(config.data_dir / "audit.jsonl").trading_signals(limit=1)
    assert events[0].payload["signal_id"] == new_signal
    assert [item["signal_id"] for item in _load_recent_signals(stack)] == [receipt["signal_id"], new_signal]
    (tracked,) = SignalTracker(config.data_dir).get_active()
    assert tracked.entry_trade_ids == [receipt["trade_id"]] and tracked.resolved_quantity == 100


def _seed_recovery_buy(config, emitted_at):
    signal = TradingSignal(symbol="002042", rating=SignalRating.BUY, confidence=0.8, reasoning="买入",
                           source_skills=["old-skill"], timestamp=emitted_at.isoformat())
    portfolio = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    portfolio.record(PaperTrade(symbol=signal.symbol, account=AccountKind.SHORT_STOCK, side="buy", quantity=100,
                                price=10, timestamp=emitted_at, reason="买入", trade_id="buy-from-ledger",
                                signal_id=signal.signal_id, execution_signal=signal.model_dump(mode="json")))
    return portfolio, signal


def test_normal_web_restart_recovers_committed_signal_without_replaying_trade(tmp_path, monkeypatch, capsys):
    from fastapi.testclient import TestClient

    from trade_compass_agent import cli
    from trade_compass_agent.web.app import create_app

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    monkeypatch.setenv("TRADE_COMPASS_NO_SCHEDULER", "true")
    for module in ("trade_compass_agent.web.app", "trade_compass_agent.web.api", "trade_compass_agent.cli"):
        monkeypatch.setattr(f"{module}.load_app_config", lambda: config)
    old = datetime(2026, 11, 24, 10)
    portfolio, signal = _seed_recovery_buy(config, old)
    audit_path = config.data_dir / "audit.jsonl"
    recent = JsonAuditLog(audit_path).record("recommendation", "较新的事件", timestamp=old + timedelta(days=1))
    assert not (config.data_dir / "signals.jsonl").exists()
    committed_bytes = portfolio.path.read_bytes()

    for _ in range(2):
        with TestClient(create_app()) as client:
            holdings = client.get("/api/portfolio")
            assert holdings.status_code == 200
            assert holdings.json()["positions_by_account"]["short_stock"][0]["quantity"] == 100
            assert client.get("/api/audit?limit=1").json()[0]["id"] == recent.id
            matching = client.get("/api/audit?limit=1&event_type=trading_signal").json()
            assert [event["payload"]["signal_id"] for event in matching] == [signal.signal_id]
        assert len((config.data_dir / "signals.jsonl").read_text().splitlines()) == 1
        assert len(JsonAuditLog(audit_path).trading_signals()) == 1
        assert len(SignalTracker(config.data_dir).get_active()) == 1
    cli.run_audit_recent(limit=1)
    assert recent.id[:8] in capsys.readouterr().out
    assert portfolio.path.read_bytes() == committed_bytes


def test_busy_audit_log_does_not_block_trade_or_disable_switch(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from trade_compass_agent.concurrency import file_transaction
    from trade_compass_agent.evaluation.signal_execution import reconcile_signal_executions

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    portfolio, signal = _seed_recovery_buy(config, datetime(2026, 11, 24, 10))
    switch = AutonomousTradingStore(config.data_dir)
    switch.set_enabled(True)
    committed_bytes = portfolio.path.read_bytes()
    stack = SimpleNamespace(config=config)

    with ThreadPoolExecutor(max_workers=2) as workers:
        with file_transaction(config.data_dir / "audit.append.lock"):
            recovery = workers.submit(reconcile_signal_executions, config.data_dir, portfolio)
            disable = workers.submit(switch.set_enabled, False)
            assert disable.result(timeout=5) is False
            assert recovery.result(timeout=5) == 1
            receipt = workers.submit(tool_place_paper_trade, stack, symbol="600519", side="buy",
                                     quantity=100, price=10, record_decision=False).result(timeout=5)
            assert json.loads(receipt)["status"] == "executed"
            assert not (config.data_dir / "audit.jsonl").exists()
    reconcile_signal_executions(config.data_dir, portfolio)
    assert portfolio.path.read_bytes().startswith(committed_bytes)
    assert len(JsonPaperPortfolio(portfolio.path).trades) == 2
    (event,) = JsonAuditLog(config.data_dir / "audit.jsonl").trading_signals()
    assert event.payload["signal_id"] == signal.signal_id


@pytest.mark.parametrize("stop_time", ["05:37:00", "13:37:00", "05:37:00+00:00"])
def test_old_l5_stop_survives_mixed_timestamp_formats_in_exit_checks(tmp_path, monkeypatch, stop_time):
    from trade_compass_agent.evaluation.signal_store import append_signal

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    now = datetime(2026, 11, 26, 13, 36)
    portfolio, buy = _seed_recovery_buy(config, now)
    buy.source_specialist = "autonomous_paper_trade"
    append_signal(config.data_dir, buy)
    append_signal(config.data_dir, TradingSignal(
        symbol=buy.symbol, rating=SignalRating.HOLD, confidence=0.7, reasoning="等待", stop_loss=9.8,
        source_specialist="screener", timestamp=f"2026-11-26T{stop_time}",
    ))
    portfolio.record(PaperTrade(symbol=buy.symbol, account=AccountKind.SHORT_STOCK, side="buy", quantity=100,
                                price=9.7, timestamp=now, reason="last price", trade_id="last-price"))
    stack = SimpleNamespace(config=config)
    exits = StepContext(config=config, date=now.date(), upstream={"mark_to_market": StepOutput(
        message="估值", data={"positions": [{"symbol": buy.symbol, "quantity": 200, "market_value": 1940}]},
    )})
    signal_log = config.data_dir / "signals.jsonl"
    original = signal_log.read_bytes()
    tool = json.loads(portfolio_tools.tool_check_exit_signals(stack))
    job = asyncio.run(builtin_operations.check_exit_signals(exits))
    monkeypatch.setattr(builtin_operations, "_load_portfolio_mtm", lambda _: (portfolio, portfolio.positions()))
    premarket = asyncio.run(builtin_operations.scan_portfolio_exits(exits))
    assert tool["positions_with_alerts"] == 1
    assert "9.8" in tool["alerts"][0]["exit_reasons"][0]
    assert len(job.data["alerts"]) == 1 and "9.8" in job.data["alerts"][0]
    assert len(premarket.data["alerts"]) == 1 and "9.8" in premarket.data["alerts"][0]
    assert signal_log.read_bytes() == original


@pytest.mark.parametrize("log_name", ["signals.jsonl", "audit.jsonl"])
def test_postmarket_settles_ledger_fill_with_a_damaged_auxiliary_log(tmp_path, monkeypatch, caplog, log_name):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    first = datetime(2026, 11, 24, 10)
    portfolio, signal = _seed_recovery_buy(config, first)
    monkeypatch.setattr(builtin_operations, "_load_portfolio_mtm", lambda _: (portfolio, portfolio.positions()))
    day = first.date() + timedelta(days=1)
    ctx = StepContext(config=config, date=day)
    assert asyncio.run(builtin_operations.update_signal_tracker(ctx)).data["active_count"] == 1
    tool_emit_signal(SimpleNamespace(config=config), symbol="600519", rating="hold", reasoning="观察")

    path = config.data_dir / log_name
    before, after = path.read_bytes().splitlines(keepends=True)
    damaged = before + b'{"older-incomplete":\n' + after
    path.write_bytes(damaged)
    portfolio.record(PaperTrade(symbol=signal.symbol, account=AccountKind.SHORT_STOCK, side="sell", quantity=100,
                                price=11, timestamp=first + timedelta(days=1), reason="平仓", trade_id="settle"))
    for _ in range(2):
        assert asyncio.run(builtin_operations.update_signal_tracker(ctx)).data["active_count"] == 0
        (closed,) = SignalTracker(config.data_dir).get_closed()
        assert closed.signal_id == signal.signal_id and closed.exit_trade_ids == ["settle"]
        assert closed.outcome_basis == "execution_net_pnl" and closed.resolved_quantity == 100
    assert path.read_bytes() == damaged
    assert f"Invalid record retained in {log_name} at line 2" in caplog.text


def test_recovering_old_signal_does_not_change_recent_performance_cohort(tmp_path, monkeypatch):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    first = datetime(2026, 11, 24, 10)
    portfolio, old = _seed_recovery_buy(config, first)
    monkeypatch.setattr(portfolio_tools, "_market_now", lambda: first + timedelta(days=1))
    new = json.loads(tool_emit_signal(SimpleNamespace(config=config), symbol=old.symbol, rating="buy",
                                     reasoning="趋势向上", source_skills=["new-skill"]))
    bars = [Bar(symbol=old.symbol, timestamp=datetime(2026, 11, day),
                open=close, high=close, low=close, close=close, volume=1000)
            for day, close in [(24, 9), (25, 10), (26, 11), (27, 12), (30, 13)]]
    provider = SimpleNamespace(get_bars=lambda *args, **kwargs: bars)
    monkeypatch.setattr(builtin_operations, "_load_portfolio_mtm", lambda _: (portfolio, portfolio.positions()))
    audit_path = config.data_dir / "audit.jsonl"
    for _ in range(2):
        recent, = JsonAuditLog(audit_path).signal_events(limit=1)
        assert recent.payload["signal_id"] == new["signal_id"]
        returns, = FollowThroughEvaluator(provider).evaluate(JsonAuditLog(audit_path).events, limit=1).results
        assert returns.audit_id == recent.id
        row, = RulePerformanceEvaluator(data_dir=config.data_dir, memory_dir=config.memory_dir,
                                       provider=provider).evaluate(limit=1).rows
        assert row.rule_id == "new-skill" and row.avg_return_1d == returns.return_1d == round(12 / 11 - 1, 4)
        asyncio.run(builtin_operations.update_signal_tracker(StepContext(config=config, date=first.date())))
    assert [event.payload["signal_id"] for event in JsonAuditLog(audit_path).events] == [new["signal_id"], old.signal_id]


def test_historical_reconcile_after_expiry_and_interrupted_apply(tmp_path, monkeypatch, capsys):
    from trade_compass_agent import cli

    data = tmp_path / "data"
    config = AppConfig(data_dir=data, memory_dir=tmp_path / "memory", data_provider="sample")
    monkeypatch.setattr(cli, "load_app_config", lambda: config)
    day = date(2026, 11, 27)
    tracker = SignalTracker(data)
    tracker.track_signal({"signal_id": "s1", "symbol": "000001", "rating": "buy", "account": "short_stock",
                          "timestamp": "2026-11-16T09:30:00"})
    ledger = data / "paper_trades.jsonl"
    JsonPaperPortfolio(ledger).record(PaperTrade(
        symbol="000001", account=AccountKind.SHORT_STOCK, side="buy", quantity=100, price=10,
        timestamp=datetime(2026, 11, 16, 10), reason="历史买入", trade_id="old-fill",
    ))
    original = ledger.read_bytes()
    step = asyncio.run(builtin_operations.update_signal_tracker(StepContext(config=config, date=day)))
    assert step.data["expired"] == 1

    cli.run_signals_reconcile(as_json=True)
    pending = json.loads(capsys.readouterr().out)
    assert pending["unambiguous_matches_count"] == 1
    assert pending["stale_buy_pending_to_expired"] == 0 and ledger.read_bytes() == original

    def fail_tracking_save(self, records):
        raise OSError("injected tracking save failure")

    with monkeypatch.context() as mp:
        mp.setattr(SignalTracker, "_save_all", fail_tracking_save)
        with pytest.raises(OSError, match="injected"):
            cli.run_signals_reconcile(apply=True, as_json=True)

    (backup,) = (data / "recovery").iterdir()
    assert (backup / ledger.name).read_bytes() == original
    assert json.loads(ledger.read_text())["signal_attribution"] == "migrated_historical"
    assert SignalTracker(data)._load_all()[0].status == "expired"

    _strip_new_trade_fields(ledger)
    cli.run_signals_reconcile(apply=True, as_json=True)
    assert json.loads(capsys.readouterr().out)["unambiguous_matches_count"] == 0
    linked = SignalTracker(data).get_active()[0]
    assert linked.attribution_status == "migrated_historical"
    assert linked.entry_trade_ids == ["old-fill"]


@pytest.mark.parametrize("status", ["pending", "expired"])
def test_historical_reconcile_leaves_unlinked_buy_alone_when_ledger_already_links_signal(tmp_path, status):
    tracker = SignalTracker(tmp_path)
    tracker.track_signal({"signal_id": "s1", "symbol": "000001", "rating": "buy", "account": "short_stock",
                          "timestamp": "2026-11-16T09:30:00"})
    records = tracker._load_all()
    records[0].status = status
    tracker._save_all(records)
    ledger = tmp_path / "paper_trades.jsonl"
    portfolio = JsonPaperPortfolio(ledger)
    for hour, fill_id, signal_id in [(10, "explicit-fill", "s1"), (11, "separate-fill", None)]:
        portfolio.record(PaperTrade(
            symbol="000001", account=AccountKind.SHORT_STOCK, side="buy", quantity=100, price=10,
            timestamp=datetime(2026, 11, 16, hour), reason="历史买入", trade_id=fill_id, signal_id=signal_id,
        ))
    original = ledger.read_bytes()
    target = date(2026, 11, 27)
    for apply in (False, True):
        result = reconcile_historical_signals(tmp_path, as_of=target, apply=apply)
        assert result["unambiguous_matches_count"] == result["stale_buy_pending_to_expired"] == 0
        assert ledger.read_bytes() == original
    (tracked,) = SignalTracker(tmp_path).get_active()
    assert tracked.entry_trade_ids == ["explicit-fill"]
    assert tracked.entry_quantity == 100 and tracked.attribution_status == "explicit_ledger"


@pytest.mark.parametrize("missing_day", [17, 19, None])
def test_daily_follow_through_uses_actual_trading_sessions(tmp_path, monkeypatch, capsys, missing_day):
    from trade_compass_agent import cli

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    monkeypatch.setattr(cli, "load_app_config", lambda: config)
    monkeypatch.setattr("trade_compass_agent.data.providers._market_now", lambda: datetime(2026, 11, 27, 16))
    JsonAuditLog(config.data_dir / "audit.jsonl").record(
        "trading_signal", "000001 buy", {"symbol": "000001", "rating": "buy", "source_rules": ["r1"]},
        timestamp=datetime(2026, 11, 16, 10),
    )
    cache = LocalBarCacheProvider(config.data_dir / "market_cache", allow_historical=True)
    sessions = [16, 17, 18, 19, 20, 23, 24, 25]
    bars = [Bar(symbol="000001", timestamp=datetime(2026, 11, day), open=day, high=day + 1,
                low=day - 1, close=day, volume=100) for day in sessions if day != missing_day]
    cache.write_bars("000001", "1d", bars)
    cli.run_evaluate()
    shown = capsys.readouterr().out
    rule = RulePerformanceEvaluator(data_dir=config.data_dir, memory_dir=config.memory_dir).evaluate().rows[0]
    if missing_day == 17:
        assert "status=no_entry_bar" in shown and "2026-11-17" in shown
        assert rule.avg_return_1d is None
    elif missing_day == 19:
        assert "status=pending" in shown and "2026-11-19" in shown
        assert rule.avg_return_1d == pytest.approx(round(1 / 17, 4)) and rule.avg_return_3d is None
    else:
        assert "status=complete" in shown and "Warnings:" not in shown
        assert rule.avg_return_1d == pytest.approx(round(1 / 17, 4))
        assert rule.avg_return_3d == pytest.approx(round(3 / 17, 4))


@pytest.mark.parametrize("case", ["supported", "contradicted", "oversize"])
def test_scheduled_note_budget_keeps_business_receipts_and_original_history(tmp_path, monkeypatch, case):
    from trade_compass_agent.config import CompressionConfig
    from trade_compass_agent.runtime.session import SessionStore

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="openai"), agent=AgentConfig(learning_enabled=False, llm_session_titles=False),
                       context_compression=CompressionConfig(context_budget=98304))
    note = "本轮暂时观察，未提交委托。"
    guide = "Skill: research\n" + "0123456789" * 11000
    business = [
        ("load_skill", '{"error":"skill disabled"}'),
        ("get_market_constraints", json.dumps({"symbol": "000001", "remarks": guide if case == "oversize" else ""})),
        ("place_paper_trade", json.dumps({"symbol": "000002", "trade_rejected": True}))
        if case == "contradicted" else ("get_market_constraints", '{"symbol":"000002"}'),
    ]
    reviews = []

    def model(messages, *, tools=None, **kwargs):
        if not tools:
            reviews.append(json.loads(messages[-1].content))
            issues = [{"line": 1, "reason": "本轮已有拒单回执"}] if case == "contradicted" else []
            return ChatCompletion(content=json.dumps({"valid": not issues, "issues": issues}))
        if messages[-1].role == "tool":
            return ChatCompletion(content="本轮计划已生成。")
        return ChatCompletion(content=None, tool_calls=[
            ToolCall("m", "write_memory", json.dumps({"scope": "market-notes", "content": note})),
        ])

    monkeypatch.setattr(loop, "create_chat_client", lambda *_: SimpleNamespace(stream_complete=model))
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    agent = loop.AgentLoop.from_config(config, memory_actor="scheduler", report_date="2026-11-26")
    agent.initial_evidence = [("load_skill", guide), *business]
    sid = "scheduler-morning_plan-budget"
    result = agent.run_turn("记录观察计划", session_id=sid)
    history = SessionStore(config.data_dir / "agent_sessions").load(sid)
    receipt, = [json.loads(row.content) for row in history.messages if row.name == "write_memory"]
    artifact = json.loads((config.data_dir / "report_artifacts" / (result.verification["artifact_id"] + ".json")).read_text())
    assert artifact["receipts"][0]["result"] == guide
    assert any(note in p.read_text() for p in (config.memory_dir / "tree").rglob("*.md")) is (case == "supported")
    if case == "oversize":
        assert not reviews and receipt["verification"]["review_status"] == "unavailable"
    else:
        review, = reviews
        assert review["tool_results"] == [list(pair) for pair in business]
        assert receipt["verification"]["status"] == ("complete" if case == "supported" else "incomplete")


@pytest.mark.parametrize("valid_review", [False, True])
def test_auxiliary_review_outage_preserves_scheduled_report(tmp_path, monkeypatch, valid_review):
    from trade_compass_agent.runtime.session import SessionStore

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="openai"), agent=AgentConfig(learning_enabled=False, llm_session_titles=False))
    completions = [
        ChatCompletion(content=None, tool_calls=[
            ToolCall("m", "write_memory", json.dumps({"scope": "market-notes", "content": "当前暂无交易计划。"})),
        ]),
        *([ChatCompletion(content='{"valid":true,"issues":[]}')] if valid_review else
          [ChatCompletion(content="not-json"), ChatCompletion(content="still-not-json")]),
        ChatCompletion(content="本轮检查完成。"),
    ]
    monkeypatch.setattr(loop, "create_chat_client", lambda *_: SimpleNamespace(
        stream_complete=lambda *args, **kwargs: completions.pop(0)))
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    agent = loop.AgentLoop.from_config(config, memory_actor="scheduler", report_date="2026-11-26")
    response = agent.run_turn("执行盘中检查", session_id="scheduler-autonomous_trading-test")
    assert "本轮检查完成。" in response.summary and not response.degraded
    assert not completions
    history = SessionStore(config.data_dir / "agent_sessions").load("scheduler-autonomous_trading-test")
    receipt = next(json.loads(row.content) for row in history.messages if row.name == "write_memory")
    verification = receipt["verification"]
    artifact = json.loads((config.data_dir / "report_artifacts" / f"{verification['artifact_id']}.json").read_text())
    assert artifact["verification"]["review_status"] == verification["review_status"]
    if valid_review:
        assert verification["review_status"] == "completed"
        assert any((config.memory_dir / "tree").rglob("*.md"))
        assert not any("事实复核未完成" in warning for warning in response.warnings)
    else:
        assert verification["review_status"] == "unavailable"
        assert verification["status"] == "incomplete"
        assert [f["code"] for f in verification["findings"]] == ["review_unavailable"]
        assert not any((config.memory_dir / "tree").rglob("*.md"))
        assert any("事实复核未完成" in warning for warning in response.warnings)


@pytest.mark.parametrize("reopen_when", ["before-first", "between-runs", "never"])
def test_postmarket_keeps_deferred_quote_and_original_closure(tmp_path, monkeypatch, reopen_when):
    from dataclasses import replace

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    portfolio = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    day = datetime(2026, 11, 20, 10)

    def trade(symbol, trade_id, price, days=0, side="buy"):
        portfolio.record(PaperTrade(
            symbol=symbol, account=AccountKind.SHORT_STOCK, side=side, quantity=100,
            price=price, timestamp=day + timedelta(days=days), reason=trade_id, trade_id=trade_id,
        ))

    trade("000001", "original-a", 10)
    trade("000002", "original-b", 10)
    positions = [
        {"symbol": p.symbol, "account": p.account.value, "price_is_fresh": True, "pnl_pct": 5}
        for p in portfolio.positions()
    ]
    if reopen_when == "before-first":
        positions[0]["entry_trade_ids"] = ["original-a"]
    reflection = JobReflection(config.memory_dir)
    reflection.store_pending("close", "original", predictions={"mark_to_market": {"positions": positions}},
                             summary="收盘检查", run_date=day.date())
    trade("000001", "exit-a", 11, 1, side="sell")
    if reopen_when == "before-first":
        trade("000001", "new-a", 20, 2)
    fresh = False

    def quotes(self, provider):
        return [replace(p, price_is_fresh=(p.symbol == "000001" or fresh),
                        last_price=(17 if p.symbol == "000001" else 10)) for p in self.positions()]

    monkeypatch.setattr(JsonPaperPortfolio, "positions_with_market_prices", quotes)
    ctx = StepContext(config=config, date=date(2026, 11, 23), run_id="journal-first")
    waiting = asyncio.run(builtin_operations.resolve_reflections(ctx))
    assert waiting.data["resolved_count"] == 0 and waiting.data["lessons"] == []
    assert waiting.data["pending_by_reason"] == {"stale_quote": 1}
    assert waiting.data["pending_count"] == JobReflection(config.memory_dir).pending_count("close") == 1
    assert "等待有效行情" in waiting.message

    async def journal(_, prompt, *args, **kwargs):
        return StepOutput(message="日记", data={"prompt": prompt})

    monkeypatch.setattr(builtin_operations, "run_agent_step", journal)
    journal_input = replace(ctx, upstream={"reflection": waiting})
    prompt = asyncio.run(builtin_operations.agent_daily_journal(journal_input)).data["prompt"]
    assert "待处理 1 条" in prompt and "1 条等待有效行情" in prompt
    assert "今日新决议" not in prompt

    if reopen_when == "between-runs":
        trade("000001", "new-a", 20, 3)
    fresh = True
    final = asyncio.run(builtin_operations.resolve_reflections(replace(ctx, date=date(2026, 11, 24))))
    assert final.data["resolved_count"] == 1 and final.data["pending_count"] == 0
    result = json.loads((config.memory_dir / "reflections/close/resolved.jsonl").read_text())
    old_a, updated_b = result["actuals"]["positions"]
    assert old_a["symbol"] == "000001" and old_a["status"] == "closed"
    assert old_a["observed_on"] == "2026-11-23" and "actual_pnl_pct" not in old_a
    assert updated_b["symbol"] == "000002" and updated_b["observed_on"] == "2026-11-24"


@pytest.mark.parametrize("price_recovers", [False, True])
def test_reflection_retries_partial_quotes_after_restart(tmp_path, monkeypatch, price_recovers):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    reflection = JobReflection(config.memory_dir)
    reflection.store_pending("close", "r1", predictions={"mark_to_market": {"positions": [
        {"symbol": symbol, "account": "short_stock", "pnl_pct": 0, "price_is_fresh": True}
        for symbol in ("000001", "000002")
    ]}}, summary="收盘检查", run_date=date(2026, 11, 20))
    fresh = False

    def positions(*args):
        return [SimpleNamespace(symbol=symbol, account=AccountKind.SHORT_STOCK, avg_cost=10,
                                last_price=10.1, price_is_fresh=(symbol == "000001" or fresh))
                for symbol in ("000001", "000002")]

    monkeypatch.setattr(JsonPaperPortfolio, "positions_with_market_prices", positions)
    assert reflection.resolve_pending("close", make_market_resolve_fn(config, as_of=date(2026, 11, 23))) == []
    assert reflection.pending_count("close") == 1
    fresh = price_recovers
    next_run = date(2026, 11, 24) if price_recovers else date(2026, 11, 27)
    reopened = JobReflection(config.memory_dir)
    (result,) = reopened.resolve_pending("close", make_market_resolve_fn(config, as_of=next_run))
    assert reopened.pending_count("close") == 0
    if price_recovers:
        assert {pos["symbol"] for pos in result.actuals["positions"]} == {"000001", "000002"}
        assert not result.actuals.get("unresolved_positions")
    else:
        assert [pos["symbol"] for pos in result.actuals["positions"]] == ["000001"]
        assert result.actuals["unresolved_positions"] == [
            {"symbol": "000002", "account": "short_stock", "reason": "stale_quote"}]
        assert "已核实 1/2" in result.lesson


def test_l5_signal_uses_shanghai_date_on_a_non_market_timezone_host(tmp_path, monkeypatch):
    from datetime import timezone

    from trade_compass_agent.domain import signals as signal_domain

    class HostClock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = cls(2026, 11, 26, 1, 10, tzinfo=timezone.utc)
            if tz is None:
                return (instant - timedelta(hours=8)).replace(tzinfo=None)
            return instant.astimezone(tz)

    monkeypatch.setattr(signal_domain, "datetime", HostClock)
    monkeypatch.setattr("trade_compass_agent.runtime.specialists.run.run_specialist", lambda *a, **k: json.dumps(
        {"signals": [{"symbol": "000001", "rating": "buy", "confidence": 0.7}]},
    ))
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    ctx = StepContext(config=config, date=date(2026, 11, 26), upstream={
        "screening": StepOutput(message="筛选结果", data={"candidates": [{"symbol": "000001"}]})})
    assert asyncio.run(builtin_operations.run_l5_screener(ctx)).data["signals_emitted"] == 1
    (event,) = JsonAuditLog(config.data_dir / "audit.jsonl").trading_signals()
    assert event.timestamp == datetime(2026, 11, 26, 9, 10)
    assert event.payload["timestamp"] == "2026-11-26T09:10:00+08:00"
    daily = asyncio.run(builtin_operations.write_audit_summary(ctx))
    assert daily.data["signals_today"] == 1


def test_evaluate_distinguishes_waiting_from_missing_and_partial_closes(tmp_path, monkeypatch, capsys):
    from trade_compass_agent import cli

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    monkeypatch.setattr(cli, "load_app_config", lambda: config)
    clock = datetime(2026, 11, 18, 14)
    monkeypatch.setattr("trade_compass_agent.data.providers._market_now", lambda: clock)
    audit = JsonAuditLog(config.data_dir / "audit.jsonl")
    for symbol in ("000001", "000002"):
        audit.record("trading_signal", "signal", {"symbol": symbol, "rating": "buy", "source_rules": ["r1"]},
                     timestamp=datetime(2026, 11, 16, 10))
    root = config.data_dir / "market_cache"
    cache = LocalBarCacheProvider(root)
    bars = [Bar(symbol="000001", timestamp=datetime(2026, 11, day), open=day, high=day + 1,
                low=day - 1, close=day, volume=100) for day in (16, 17, 18)]
    cache.write_bars("000001", "1d", bars)
    path = root / "1d/000001.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[-1]["daily_cached_at"] = "2026-11-18T13:30:00+08:00"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    before = path.read_bytes()

    def evaluate(waiting, gaps):
        cli.run_evaluate()
        text = capsys.readouterr().out
        assert f"waiting_for_session_count: {waiting} signals" in text
        assert f"missing_daily_bar_count: {gaps} signals" in text
        assert "unavailable_count: 1 signals" in text
        return RulePerformanceEvaluator(data_dir=config.data_dir, memory_dir=config.memory_dir).evaluate().rows[0]

    assert evaluate(1, 0).avg_return_1d is None
    clock = datetime(2026, 11, 18, 16)
    assert evaluate(0, 1).avg_return_1d is None
    assert path.read_bytes() == before
    cache.write_bars("000001", "1d", bars[-1:])
    assert evaluate(1, 0).avg_return_1d == pytest.approx(round(1 / 17, 4))


@pytest.mark.parametrize("supported", [True, False])
def test_morning_plan_reviews_candidate_note_against_screening_receipt(tmp_path, monkeypatch, supported):
    from trade_compass_agent.runtime.session import SessionStore

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="openai"), agent=AgentConfig(learning_enabled=False, llm_session_titles=False))
    from trade_compass_agent.portfolio import planning

    reference = planning.premarket_reference_date
    monkeypatch.setattr(planning, "premarket_reference_date",
                        lambda day: reference(day, now=datetime(2026, 11, 26, 9, 5)))
    screening = StepOutput("screened", {"candidates": [{"symbol": "600000", "score": 1.2}]})
    raw = json.dumps({"message": screening.message, "data": screening.data})
    ctx = StepContext(config=config, date=date(2026, 11, 26), job_id="morning_plan", run_id="plan",
                      upstream={"screening": screening}, report_evidence=[("builtin.run_screening_engine", raw)])
    note = "600000 入选晨间筛选，" + ("仅列入观察，实时价格待核实。" if supported else "当前成交价为18元。")
    reviews = []

    def model(messages, *, tools=None, **kwargs):
        if not tools:
            reviews.append(json.loads(messages[-1].content))
            issues = [] if supported else [{"line": 1, "reason": "没有对应的实时价格回执"}]
            return ChatCompletion(content=json.dumps({"valid": supported, "issues": issues}))
        if messages[-1].role == "tool":
            return ChatCompletion(content="晨间计划已生成。")
        return ChatCompletion(content=None, tool_calls=[
            ToolCall("m", "write_memory", json.dumps({"scope": "market-notes", "content": note})),
        ])

    monkeypatch.setattr(loop, "create_chat_client", lambda *_: SimpleNamespace(stream_complete=model))
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    output = asyncio.run(builtin_operations.agent_morning_plan(ctx))
    review, = reviews
    assert ["builtin.run_screening_engine", raw] in review["tool_results"]
    assert "本轮计划" in review["task"] and review["report"] == note
    history = SessionStore(config.data_dir / "agent_sessions").load(output.data["session_id"])
    receipt, = [json.loads(row.content) for row in history.messages if row.name == "write_memory"]
    assert receipt["verification"]["status"] == ("complete" if supported else "incomplete")
    assert any(note in path.read_text() for path in (config.memory_dir / "tree/market-notes").glob("*.md")) is supported
