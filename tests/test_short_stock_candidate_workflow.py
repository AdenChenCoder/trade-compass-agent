import json
from datetime import date, datetime, timedelta

import pytest

from trade_compass_agent.config import AppConfig, LLMConfig
from trade_compass_agent.ops.job_definition import StepOutput
from trade_compass_agent.ops.run_content import read_morning_plan, read_short_stock_reviews
from trade_compass_agent.ops.trading_calendar import prev_trading_day
from trade_compass_agent.portfolio.trading_policy import AutonomousTradingStore
from trade_compass_agent.runtime.tools import builtin_operations, short_stock_review
from trade_compass_agent.runtime.tools.registry import ToolRegistry
from trade_compass_agent.runtime.workflows import engine


@pytest.fixture
def config(tmp_path):
    return AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                     llm=LLMConfig(provider="disabled"))


def _run(workflow_id, day, config, run_id):
    return engine.run_workflow_asset_by_id(
        workflow_id,
        {"as_of": day.isoformat(), "run_id": run_id},
        config=config, data_dir=config.data_dir, run_id=run_id,
        trigger=f"scheduler:{workflow_id}",
    )


@pytest.mark.parametrize(("l5_response", "expected_status", "published"), [
    ("", "incomplete", 0),
    ('{"error": "LLM call failed", "signals": []}', "incomplete", 0),
    ('{"signals": [{"symbol": "300750"}, {"symbol": "002371", "rating": "unknown"}]}', "incomplete", 0),
    ('{"signals": [{"symbol": "300750", "rating": "buy"}, {"symbol": "300750", "rating": "sell"}]}', "incomplete", 0),
    ('{"signals": [{"symbol": "300750", "rating": "hold", "reasoning": "风险收益比不足"}]}', "partial", 1),
    ('{"signals": [{"symbol": "300750", "rating": "hold"}, {"symbol": "002371", "rating": "hold"}]}', "ok", 2),
])
def test_morning_workflow_passes_serialized_screening_to_research_and_preserves_l5_status(
    config, monkeypatch, l5_response, expected_status, published,
):
    async def screening(_):
        return StepOutput("2 candidates", {"candidates": [
            {"symbol": "300750", "score": 1.2}, {"symbol": "002371", "score": 1.1}
        ], "coverage": {"requested": 2, "received": 2, "missing": 0}, "warnings": []})

    async def agent(*_args, **_kwargs):
        return StepOutput("ok", {"analysis": "短线股票晨间交易计划。候选须在盘中用最新证据核验。"})

    def specialist(_stack, name, _task, **_kwargs):
        return l5_response if name == "screener" else "候选尚待盘中验证，按原有风控执行。"

    monkeypatch.setattr(builtin_operations, "run_screening_engine", screening)
    monkeypatch.setattr(builtin_operations, "run_agent_step", agent)
    monkeypatch.setattr(engine, "run_specialist", specialist)
    monkeypatch.setattr("trade_compass_agent.runtime.specialists.run.run_specialist", specialist)
    day = date(2026, 11, 27)

    result = _run("morning_plan", day, config, "morning")
    ideas = json.loads((config.data_dir / f"ideas/{day}-morning.jsonl").read_text())
    plan = read_morning_plan(config.data_dir, day.isoformat())

    assert [row["symbol"] for row in ideas["ideas"]] == ["300750", "002371"]
    assert plan["short_stock_candidates"]["candidates"] == [
        {"symbol": "300750", "score": 1.2}, {"symbol": "002371", "score": 1.1}
    ]
    l5 = plan["short_stock_candidates"]["l5"]
    assert l5["status"] == expected_status and l5["total"] == published
    assert len(l5["uncovered_candidates"]) == 2 - published
    assert bool(result.get("degraded")) is (expected_status != "ok")
    assert not (config.data_dir / "paper_trades.jsonl").exists()


def _bars(day, *, source="tushare"):
    return {
        "_meta": {"is_sample": source == "sample"},
        "source": source,
        "adjusted": False,
        "bars": [
            {"date": (prev_trading_day(day) - timedelta(days=19 - i)).isoformat(),
             "O": 15, "H": 16, "L": 14, "C": 15.2, "V": 50000}
            for i in range(20)
        ],
    }


@pytest.mark.parametrize(("timestamp", "leaders", "recover"), [
    ("2026-11-27T13:05:30", ("300308", "002384"), False),
    ("2026-11-30T14:05:20", ("603986", "600584"), True),
])
def test_scheduled_intraday_and_eod_persist_stock_only_coverage(config, monkeypatch, timestamp, leaders, recover):
    now = datetime.fromisoformat(timestamp)
    day = now.date()
    started = now - timedelta(seconds=10)
    clock = started
    monkeypatch.setattr("trade_compass_agent.runtime.tools.portfolio._market_now", lambda: clock)
    AutonomousTradingStore(config.data_dir).set_enabled(True)
    plan_path = config.data_dir / f"workflows/morning_plan/{day}.jsonl"
    plan_path.parent.mkdir(parents=True)
    plan_path.write_text(json.dumps({
        "workflow_id": "morning_plan", "as_of": day.isoformat(),
        "data": {"analysis": "晨间候选仍待盘中核验。",
                 "short_stock_candidates": {"candidates": [
                     {"symbol": "159915"}, {"symbol": "300750"}, {"symbol": "518880"},
                 ]}},
    }))
    from trade_compass_agent.llm.providers import ChatCompletion, ToolCall
    from trade_compass_agent.runtime import loop

    tool_calls = []
    submissions = []
    missing_decision = "300750 放量不足，未达到入场条件。"
    real_execute = ToolRegistry.execute
    real_agent = builtin_operations.run_agent_step

    def frozen(self, name, args):
        nonlocal clock
        tool_calls.append(name)
        if name == "get_fund_flow":
            return json.dumps({"main_force_top": [{"symbol": symbol, "net_inflow_yi": 1}
                                                 for symbol in ("159915", *leaders)]})
        if name == "batch_get_bars":
            return json.dumps({"timeframe": "1d", "results": {
                symbol: _bars(day) for symbol in args["symbols"].split(",")
            }})
        if name == "sina_realtime_quote":
            clock = now
            invalid_time = (now + timedelta(seconds=1)).time().isoformat() if recover else "09:33:00"
            return json.dumps({"quotes": [
                {"symbol": symbol, "price": 15, "date": day.isoformat(),
                 "time": now.time().isoformat() if symbol != leaders[1] else invalid_time}
                for symbol in args["symbols"].split(",")
            ]})
        return real_execute(self, name, args)

    class FrozenModel:
        def stream_complete(self, messages, *, tools=None, **_kwargs):
            assert tools and [tool["function"]["name"] for tool in tools] == [short_stock_review.TOOL]
            if messages[-1].content.startswith("本轮候选仍缺少已接受的判断"):
                submissions.append(messages[-1].content)
                return ChatCompletion(content=missing_decision, tool_calls=[
                    ToolCall("submission", short_stock_review.TOOL, json.dumps({
                        "symbol": "300750", "outcome": "conditions_not_met", "reason": "放量不足",
                    })),
                ] if recover else [])
            receipts = [json.loads(message.content) for message in messages if message.role == "tool"]
            if receipts:
                assert receipts[0]["outcome"] == "conditions_not_met"
                assert all("error" in receipt for receipt in receipts[1:])
                return ChatCompletion(content=f"当轮未形成可执行买单。\n{missing_decision}\n"
                                              "record_short_stock_review 已记录 `conditions_not_met`。")
            return ChatCompletion(content="", tool_calls=[
                ToolCall(str(i), short_stock_review.TOOL, json.dumps({
                    "symbol": symbol, "outcome": "conditions_not_met", "reason": "未站上前高",
                }, ensure_ascii=False))
                for i, symbol in enumerate((*leaders, "159915"))
            ])

    async def agent(ctx, prompt, job_id, **kwargs):
        if job_id == "autonomous_trading":
            assert started.isoformat() in prompt and now.isoformat() in prompt
            assert "启动时间" in prompt and "核验时间" in prompt
            assert leaders[0] in prompt and "候选评估记录工具" in prompt
            return await real_agent(ctx, prompt, job_id, tool_whitelist={short_stock_review.TOOL}, **kwargs)
        assert "未站上前高" not in prompt
        assert ("尚无入场判断 1 次" in ctx.report_appendix) is not recover
        assert "证据不足 1 次" in ctx.report_appendix
        return StepOutput("ok", {"analysis": "当轮未形成可执行买单。" + ctx.report_appendix})

    monkeypatch.setattr(loop, "create_chat_client", lambda *_: FrozenModel())
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    monkeypatch.setattr(ToolRegistry, "execute", frozen)
    monkeypatch.setattr(builtin_operations, "run_agent_step", agent)
    result = _run("autonomous_trading", day, config, "intraday")
    rows = {entry["symbol"]: entry for entry in result["data"]["short_stock_review"]["candidates"]}
    assert set(rows) == {*leaders, "300750"}
    assert result["data"]["short_stock_review"]["observed_at"] == now.isoformat()
    assert rows[leaders[0]]["live_quote"]["time"] == now.time().isoformat()
    assert rows[leaders[0]]["outcome"] == "conditions_not_met"
    assert rows[leaders[1]]["outcome"] == "data_unavailable"
    assert len(submissions) == 1 and "300750" in submissions[0]
    assert all(symbol not in submissions[0] for symbol in leaders)
    assert rows["300750"]["outcome"] == ("conditions_not_met" if recover else "decision_unrecorded")
    if recover:
        assert rows["300750"]["decision"] == {
            "outcome": "conditions_not_met", "decision_source": "agent_submission", "reason": "放量不足",
        }
    assert result["verification"]["data"] == "insufficient"
    assert "短线股票新建仓核对" in result["data"]["analysis"]
    assert "条件不满足。未站上前高" in result["data"]["analysis"]
    verification = result["data"]["verification"]
    artifact = json.loads((config.data_dir / f"report_artifacts/{verification['artifact_id']}.json").read_text())
    session = config.data_dir / f"agent_sessions/{result['data']['session_id']}.jsonl"
    last = [json.loads(line) for line in session.read_text().splitlines() if line][-1]
    assert result["data"]["analysis"] == artifact["published_text"] == last["content"]
    assert short_stock_review.TOOL not in result["data"]["analysis"]
    assert "conditions_not_met" not in result["data"]["analysis"]
    assert tool_calls[1:4] == ["get_fund_flow", "batch_get_bars", "sina_realtime_quote"]

    async def no_op(_):
        return StepOutput("ok", {})

    for name in ("review_pnl", "sync_instrument_pages", "update_signal_tracker",
                 "update_stock_profiles", "update_research_artifacts", "reflect_decisions"):
        monkeypatch.setattr(builtin_operations, name, no_op)

    eod = _run("eod_review", day, config, "eod")
    assert f"入场条件不满足 {1 + recover} 次" in eod["data"]["analysis"]
    assert eod["data"]["short_stock_daily_review"]["round_count"] == 1
    restored = read_short_stock_reviews(config.data_dir, day)
    assert restored["round_count"] == 1
    assert restored["outcome_counts"] == ({"conditions_not_met": 2, "data_unavailable": 1} if recover else {
        "conditions_not_met": 1, "data_unavailable": 1, "decision_unrecorded": 1,
    })
    assert not (config.data_dir / "paper_trades.jsonl").exists()


def test_stock_review_prefers_trade_receipt_and_retains_uncertain_writes():
    review = short_stock_review.ShortStockReview("available", {
        "300308": {"symbol": "300308", "evidence_status": "ready"}
    })
    order = {"symbol": "300308", "side": "buy", "account": "short_stock"}
    review.record_order(order, '{"trade_rejected": true, "error": "价格失效"}')
    assert review.snapshot()["candidates"][0]["outcome"] == "rejected"
    review.record_order(order, '{"error": "connection lost"}')
    review.record_order(order, '{"trade_rejected": true, "error": "另一次价格失效"}')
    assert review.snapshot()["candidates"][0]["outcome"] == "execution_unknown"
    review.record_order(order, json.dumps({**order, "status": "executed", "trade_id": "p1"}))
    review.record_order(order, '{"trade_rejected": true, "error": "第二次申请被拒"}')
    assert review.snapshot()["candidates"][0]["trade_id"] == "p1"
    assert review.snapshot()["candidates"][0]["outcome"] == "executed"


def test_previous_session_and_sample_data_cannot_be_reused_as_fresh(config):
    now = datetime(2026, 11, 30, 10, 5, 20)
    day = now.date()
    expired = _bars(day)
    expired["bars"][-1]["date"] = "2026-11-26"
    fake_data = {
        "get_fund_flow": {"main_force_top": [{"symbol": "603986", "net_inflow_yi": 2}]},
        "batch_get_bars": {"timeframe": "1d", "results": {
            "603986": expired, "600584": _bars(day, source="sample"),
        }},
        "sina_realtime_quote": {"quotes": [
            {"symbol": "603986", "price": 15, "date": "2026-11-27", "time": "10:05:20"},
            {"symbol": "600584", "price": 15, "date": "2026-11-30", "time": "10:05:21"},
        ]},
    }
    record = short_stock_review.prepare_short_stock_review(
        config, {"short_stock_candidates": {"candidates": [{"symbol": "600584"}]}},
        now=lambda: now, execute=lambda tool, _args: json.dumps(fake_data[tool]),
    ).snapshot()
    assert [row["outcome"] for row in record["candidates"]] == ["data_unavailable", "data_unavailable"]
    assert all(len(row["gaps"]) == 2 for row in record["candidates"])

    target = config.data_dir / f"workflows/autonomous_trading/{day}.jsonl"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({
        "workflow_id": "autonomous_trading", "as_of": str(day), "run_id": "legacy", "data": {"analysis": "旧报告"},
    }))
    assert read_short_stock_reviews(config.data_dir, day)["rounds"][0]["discovery_status"] == "unrecorded"


@pytest.mark.parametrize("time", ["09:35:18", "11:05:14"])
def test_all_morning_ratings_drive_intraday_order_and_bars_use_closed_sessions(config, time):
    now = datetime.fromisoformat(f"2026-12-02T{time}")
    day = now.date()
    candidates = ["002298", "002026", "600186", "600619", "300755", "300925", "000716", "600520", "300873", "301316"]
    l5 = {
        "002298": "strong_sell", "600186": "buy", "600619": "buy", "300755": "hold", "300925": "hold",
        "000716": "strong_buy", "600520": "hold", "300873": "buy", "301316": "hold",
    }
    plan = {"short_stock_candidates": {
        "candidates": [{"symbol": symbol} for symbol in candidates],
        "l5": {"top_signals": [{"symbol": symbol, "rating": rating} for symbol, rating in l5.items()]},
    }}
    leaders = ["000716", "002281", "000823", "600519"]
    expected = ["000716", "600186", "600619", "300873", "300755", "300925",
                "600520", "301316", "002298", "002026", "002281", "000823"]
    bar_calls = []

    def execute(tool, args):
        if tool == "get_fund_flow":
            return {"main_force_top": [{"symbol": symbol, "net_inflow_yi": 1} for symbol in leaders]}
        symbols = args["symbols"].split(",")
        if tool == "sina_realtime_quote":
            assert symbols == expected
            return {"quotes": [{"symbol": symbol, "price": 15, "date": str(day), "time": time} for symbol in symbols]}
        assert tool == "batch_get_bars"
        bar_calls.append((symbols, args["limit"]))
        results = {symbol: _bars(day, source="tencent") for symbol in symbols}
        if len(bar_calls) == 1:
            partial = {"date": str(day), "O": 50, "H": 60, "L": 45, "C": 55, "V": 70000}
            for symbol in leaders[1:3]:
                results[symbol]["bars"].append(partial)
            results["000823"]["bars"].pop(0)
        return {"timeframe": "1d", "results": results}

    review = short_stock_review.prepare_short_stock_review(config, plan, now=lambda: now, execute=execute).snapshot()
    rows = review["candidates"]
    assert [row["symbol"] for row in rows] == expected
    assert all(row.get("l5_rating") == l5.get(row["symbol"]) for row in rows)
    assert all(row["daily_bars"]["last_date"] == "2026-12-01" for row in rows)
    assert all(row["daily_bars"]["ma20"] == 15.2 for row in rows)
    assert all(row["outcome"] == "decision_unrecorded" for row in rows)
    assert bar_calls == [(expected, 21), (["000823"], 30)]


@pytest.mark.parametrize(("needs_recovery", "recovery_empty"), [(False, False), (True, False), (True, True)])
def test_l5_finish_has_no_tool_entry_and_retains_original_receipts(needs_recovery, recovery_empty):
    from trade_compass_agent.llm.providers import (
        ChatCompletion, ChatMessage, ToolCall, _maintenance_mode, _precise_response, _response_schema,
    )
    from trade_compass_agent.runtime.exceptions import LLMIncompleteResponseError
    from trade_compass_agent.runtime.specialists.nested_loop import run_react_loop

    schema = {"type": "object"}
    calls = []

    class Client:
        name = "lmstudio"
        model = "qwen3.6-35b-a3b"

        def complete(self, messages, *, tools=None):
            calls.append((tools, _maintenance_mode.get()))
            if tools:
                return ChatCompletion(content="", tool_calls=[ToolCall("bars", "batch_get_bars", "{}")])
            assert _precise_response.get()
            assert _response_schema.get() == schema
            assert all(msg.role != "tool" for msg in messages)
            raw = json.loads(messages[-1].content.split("\n", 1)[1])
            assert raw == [{"tool": "batch_get_bars", "result": '{"source":"frozen"}'}]
            if needs_recovery and not _maintenance_mode.get():
                raise LLMIncompleteResponseError("模型达到输出上限，仅产生思考，未返回最终答案")
            if recovery_empty:
                raise LLMIncompleteResponseError("模型未返回最终答案或工具调用")
            return ChatCompletion(content='{"signals":[]}')

    tools = [{"type": "function", "function": {"name": "batch_get_bars"}}]
    lookups = []

    def execute(name, _args):
        lookups.append(name)
        return '{"source":"frozen"}'

    result = run_react_loop(client=Client(), messages=[ChatMessage(role="user", content="复核候选")],
                            tool_schemas=tools, execute_tool=execute,
                            max_rounds=2, final_schema=schema)
    assert calls == [(tools, False), (None, False)] + ([(None, True)] if needs_recovery else [])
    assert lookups == ["batch_get_bars"]
    if recovery_empty:
        assert "error" in json.loads(result)
    else:
        assert json.loads(result) == {"signals": []}
    assert not _precise_response.get() and not _maintenance_mode.get()
    assert _response_schema.get() is None


@pytest.mark.parametrize(("age", "outcome"), [(0, "executed"), (5, "rejected")])
def test_candidate_outcome_uses_real_simulator_receipt(config, monkeypatch, age, outcome):
    from types import SimpleNamespace

    from trade_compass_agent.domain import Bar
    from trade_compass_agent.portfolio import JsonPaperPortfolio

    now = datetime(2026, 11, 27, 13, 5)
    monkeypatch.setattr("trade_compass_agent.runtime.tools.portfolio._market_now", lambda: now)
    AutonomousTradingStore(config.data_dir).set_enabled(True)
    symbol = "300308"
    bar = Bar(symbol=symbol, timestamp=now - timedelta(minutes=age), open=10, high=10,
              low=10, close=10, volume=1000, source="tencent")
    provider = SimpleNamespace(get_bars=lambda *_args, **_kwargs: [bar])
    review = short_stock_review.ShortStockReview("available", {
        symbol: {"symbol": symbol, "evidence_status": "ready"}
    })
    registry = ToolRegistry(SimpleNamespace(config=config, provider=provider), memory_actor="scheduler")
    registry.short_stock_review = review
    receipt = json.loads(registry.execute("place_paper_trade", {
        "symbol": symbol, "side": "buy", "quantity": 100, "account": "short_stock",
        "price_source": "market_quote", "reason": "隔离环境回归验证",
    }))
    candidate = review.snapshot()["candidates"][0]
    ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl", costs=config.trading_costs)
    assert candidate["outcome"] == outcome
    if outcome == "executed":
        assert candidate["trade_id"] == receipt["trade_id"] == ledger.trades[0].trade_id
        assert len(ledger.trades) == 1
    else:
        assert receipt["code"] == "stale_quote"
        assert not ledger.trades


@pytest.mark.parametrize(("before", "delay", "quote_age", "error"), [
    ("13:05:00", 1, 119, None),
    ("13:05:00", 2, 119, "stale_quote"),
    ("11:29:59", 2, 5, "market_closed"),
])
def test_market_quote_revalidated_after_candidate_journal_write(config, monkeypatch, before, delay, quote_age, error):
    from types import SimpleNamespace

    from trade_compass_agent.domain import Bar
    from trade_compass_agent.ops.stock_review_store import read_saved_review
    from trade_compass_agent.portfolio import JsonPaperPortfolio

    now = datetime.fromisoformat(f"2026-11-27T{before}")
    clock = [now]
    monkeypatch.setattr("trade_compass_agent.runtime.tools.portfolio._market_now", lambda: clock[0])
    AutonomousTradingStore(config.data_dir).set_enabled(True)
    symbol = "300308"
    bar = Bar(symbol=symbol, timestamp=now - timedelta(seconds=quote_age), open=10, high=10,
              low=10, close=10, volume=1000, source="tencent")
    provider = SimpleNamespace(get_bars=lambda *_args, **_kwargs: [bar])
    review = short_stock_review.ShortStockReview("available", {
        symbol: {"symbol": symbol, "evidence_status": "ready"}
    })
    review.persist(config.data_dir, now.date(), "quote-commit")
    write_link = review.before_trade_commit

    def write_link_then_advance_clock(trade):
        write_link(trade)
        clock[0] += timedelta(seconds=delay)

    monkeypatch.setattr(review, "before_trade_commit", write_link_then_advance_clock)
    registry = ToolRegistry(SimpleNamespace(config=config, provider=provider), memory_actor="scheduler")
    registry.short_stock_review = review
    receipt = json.loads(registry.execute("place_paper_trade", {
        "symbol": symbol, "side": "buy", "quantity": 100, "account": "short_stock", "price_source": "market_quote",
    }))
    candidate, = read_saved_review(config.data_dir, now.date(), "quote-commit")["candidates"]
    ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    assert clock[0] == now + timedelta(seconds=delay)
    if error:
        assert receipt.get("code") == error, receipt
        assert candidate["outcome"] == "rejected"
        assert not ledger.trades
    else:
        assert candidate["outcome"] == receipt["status"] == "executed"
        trade, = ledger.trades
        assert candidate["trade_id"] == receipt["trade_id"] == trade.trade_id


def _freeze_intraday_candidates(config, monkeypatch, now, quotes, *, plan, morning_count=10):
    symbols = list(quotes)
    day = now.date()
    monkeypatch.setattr("trade_compass_agent.runtime.tools.portfolio._market_now", lambda: now)
    AutonomousTradingStore(config.data_dir).set_enabled(True)
    plan_path = config.data_dir / f"workflows/morning_plan/{day}.jsonl"
    plan_path.parent.mkdir(parents=True)
    plan_path.write_text(json.dumps({
        "workflow_id": "morning_plan", "as_of": str(day),
        "data": {"analysis": plan,
                 "short_stock_candidates": {"candidates": [{"symbol": symbol} for symbol in symbols[:morning_count]]}},
    }))
    real_execute = ToolRegistry.execute

    def market(self, name, args):
        if name == "get_fund_flow":
            return {"main_force_top": [{"symbol": symbol, "net_inflow_yi": 1} for symbol in symbols[morning_count:]]}
        if name == "batch_get_bars":
            return {"timeframe": "1d", "results": {symbol: _bars(day) for symbol in args["symbols"].split(",")}}
        if name == "sina_realtime_quote":
            return {"quotes": [{"symbol": symbol, "price": quotes[symbol] + 0.1, "low": quotes[symbol],
                                "date": str(day), "time": now.time().isoformat()}
                               for symbol in args["symbols"].split(",")]}
        return real_execute(self, name, args)

    monkeypatch.setattr(ToolRegistry, "execute", market)


@pytest.mark.parametrize("commit_receipt_delivered", [True, False])
def test_interrupted_first_round_keeps_partial_review_at_user_boundaries(
    config, client, monkeypatch, commit_receipt_delivered,
):
    import asyncio
    from types import SimpleNamespace

    from trade_compass_agent.domain import Bar
    from trade_compass_agent.llm.providers import check_execution_active
    from trade_compass_agent.ops.tick_scheduler import TickScheduler
    from trade_compass_agent.portfolio import JsonPaperPortfolio

    now = datetime(2026, 12, 3, 9, 35)

    class RunClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.replace(tzinfo=tz)

    day = now.date()
    symbols = ["603312", "600520", "000716", "300579", "002371", "300750", "300308",
               "002384", "603986", "600584", "300755", "300925"]
    _freeze_intraday_candidates(config, monkeypatch, now, dict.fromkeys(symbols, 10), plan="用当轮行情核验入场条件。")
    monkeypatch.setattr("trade_compass_agent.ops.job_executor._is_trading_day", lambda day=None: True)
    monkeypatch.setattr("trade_compass_agent.ops.run_store.datetime", RunClock)
    monkeypatch.setattr("trade_compass_agent.web.api.load_app_config", lambda: config)

    def get_bars(symbol, *_args, **_kwargs):
        return [Bar(symbol=symbol, timestamp=now, open=10, high=10, low=10,
                    close=10, volume=1000, source="tencent")]

    async def interrupted_agent(ctx, *_args, **_kwargs):
        review = ctx.short_stock_review
        registry = ToolRegistry(SimpleNamespace(config=config, provider=SimpleNamespace(get_bars=get_bars)),
                                memory_actor="scheduler")
        registry.short_stock_review = review
        registry.trade_execution_guard = check_execution_active
        for symbol in symbols[2:5]:
            result = registry.execute(short_stock_review.TOOL, {
                "symbol": symbol, "outcome": "conditions_not_met", "reason": "未回踩计划区间",
            })
            assert json.loads(result)["outcome"] == "conditions_not_met"
        earlier = registry.execute(short_stock_review.TOOL, {
            "symbol": symbols[0], "outcome": "conditions_not_met", "reason": "首次核验未回踩计划区间",
        })
        assert json.loads(earlier)["decision_source"] == "agent_submission"
        if not commit_receipt_delivered:
            monkeypatch.setattr(review, "record_order", lambda *_args, **_kwargs: None)
            # There is an association but no matching ledger entry for this attempt.
            review.before_trade_commit(SimpleNamespace(symbol=symbols[-1], account="short_stock", side="buy",
                                                       trade_id="unconfirmed", timestamp=now))
        for symbol in symbols[:2]:
            result = registry.execute("place_paper_trade", {
                "symbol": symbol, "side": "buy", "quantity": 100, "account": "short_stock",
                "price_source": "market_quote", "reason": "隔离环境回归验证",
            })
            assert json.loads(result)["status"] == "executed"
        raise TimeoutError("Scheduled agent reached its limit before writing the report")

    monkeypatch.setattr(builtin_operations, "run_agent_step", interrupted_agent)
    scheduler = TickScheduler(config, reap_on_init=False)
    job = next(job for job in scheduler.list_jobs() if job.id == "autonomous_trading")
    run = asyncio.run(scheduler.executor.execute(job, trigger="scheduler", as_of=day))
    assert run.status != "completed"
    assert "Scheduled agent reached its limit" in (run.error or ""), run

    restarted = TickScheduler(config, reap_on_init=False)
    assert restarted.run_store.get_run(run.id).status == run.status
    detail = client.get(f"/api/jobs/runs/{run.id}")
    assert detail.status_code == 200
    assert detail.json()["status"] == run.status
    assert "尚无入场判断" in detail.json()["analysis"]
    api_rows = detail.json()["short_stock_review"]["candidates"]
    assert [row["symbol"] for row in api_rows] == symbols
    expected = {"executed": 2, "conditions_not_met": 3,
                "decision_unrecorded": 7 if commit_receipt_delivered else 6}
    if not commit_receipt_delivered:
        expected["execution_unknown"] = 1
        assert "下单结果待核对" in detail.json()["analysis"]
    restored = read_short_stock_reviews(config.data_dir, day)
    assert restored["round_count"] == 1
    assert restored["outcome_counts"] == expected
    fills = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl").trades
    ids = {trade.symbol: trade.trade_id for trade in fills}
    assert len(fills) == len(ids) == 2
    for rows in (api_rows, restored["rounds"][0]["candidates"]):
        assert {row["symbol"]: row["trade_id"] for row in rows if row["outcome"] == "executed"} == ids
        assert rows[0]["execution"]["trade_id"] == ids[symbols[0]]
        assert rows[0]["decision"]["reason"] == "首次核验未回踩计划区间"


def test_finalized_rejection_survives_an_older_candidate_journal(config, client, monkeypatch):
    import asyncio
    from trade_compass_agent.ops.stock_review_store import read_saved_review
    from trade_compass_agent.ops.tick_scheduler import TickScheduler

    now = datetime(2026, 12, 3, 9, 35)
    day = now.date()
    _freeze_intraday_candidates(config, monkeypatch, now, {"000716": 5.92}, plan="核验实时入场条件。")
    monkeypatch.setattr("trade_compass_agent.ops.job_executor._is_trading_day", lambda day=None: True)
    monkeypatch.setattr("trade_compass_agent.web.api.load_app_config", lambda: config)

    async def run_agent(ctx, *_args, **_kwargs):
        review = ctx.short_stock_review

        def unavailable():
            raise OSError("Journal write unavailable")

        monkeypatch.setattr(review, "_save", unavailable)
        review.record_order({"symbol": "000716"}, '{"trade_rejected":true,"error":"可用现金不足"}')
        return StepOutput("ok", {"analysis": "000716 的买入请求被拒，可用现金不足。"})

    monkeypatch.setattr(builtin_operations, "run_agent_step", run_agent)
    scheduler = TickScheduler(config, reap_on_init=False)
    job = next(job for job in scheduler.list_jobs() if job.id == "autonomous_trading")
    run = asyncio.run(scheduler.executor.execute(job, trigger="scheduler", as_of=day))
    journal = read_saved_review(config.data_dir, day, run.id)
    assert journal["candidates"][0]["outcome"] == "decision_unrecorded"
    restored = read_short_stock_reviews(config.data_dir, day)
    assert restored["outcome_counts"] == {"rejected": 1}
    response = client.get(f"/api/jobs/runs/{run.id}")
    assert response.status_code == 200
    for row in (response.json()["short_stock_review"]["candidates"][0], restored["rounds"][0]["candidates"][0]):
        assert row["outcome"] == "rejected"
        assert row["execution"]["reason"] == "可用现金不足"


def test_run_details_render_reconciled_trade_while_preserving_archived_report(config, client, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from trade_compass_agent.domain import Bar
    from trade_compass_agent.llm.providers import ChatCompletion
    from trade_compass_agent.ops.run_content import extract_analysis_from_artifact
    from trade_compass_agent.ops.tick_scheduler import TickScheduler
    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.runtime import loop

    now = datetime(2026, 12, 3, 9, 35)
    day = now.date()
    _freeze_intraday_candidates(config, monkeypatch, now, {"000716": 5.92, "600520": 9.36}, plan="核验实时入场条件。")
    monkeypatch.setattr("trade_compass_agent.ops.job_executor._is_trading_day", lambda day=None: True)
    monkeypatch.setattr("trade_compass_agent.web.api.load_app_config", lambda: config)
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)

    class FrozenModel:
        def stream_complete(self, *_args, **_kwargs):
            return ChatCompletion(content="本轮已保存原始分析。")

    monkeypatch.setattr(loop, "create_chat_client", lambda *_: FrozenModel())
    real_agent = builtin_operations.run_agent_step

    def get_bars(symbol, *_args, **_kwargs):
        return [Bar(symbol=symbol, timestamp=now, open=10, high=10, low=10, close=10, volume=1000, source="tencent")]

    async def agent(ctx, prompt, job_id, **kwargs):
        review = ctx.short_stock_review
        monkeypatch.setattr(review, "record_order", lambda *_args, **_kwargs: None)
        review.before_trade_commit(SimpleNamespace(symbol="600520", account="short_stock", side="buy",
                                                   trade_id="unconfirmed", timestamp=now))
        registry = ToolRegistry(SimpleNamespace(config=config, provider=SimpleNamespace(get_bars=get_bars)),
                                memory_actor="scheduler")
        registry.short_stock_review = review
        receipt = registry.execute("place_paper_trade", {
            "symbol": "000716", "side": "buy", "quantity": 100, "account": "short_stock", "price_source": "market_quote",
        })
        assert json.loads(receipt)["status"] == "executed"
        return await real_agent(ctx, prompt, job_id, tool_whitelist=set(), **kwargs)

    monkeypatch.setattr(builtin_operations, "run_agent_step", agent)
    scheduler = TickScheduler(config, reap_on_init=False)
    job = next(job for job in scheduler.list_jobs() if job.id == "autonomous_trading")
    run = asyncio.run(scheduler.executor.execute(job, trigger="scheduler", as_of=day))
    archived = extract_analysis_from_artifact(run.artifact, run_id=run.id)
    assert archived and "000716 · 下单结果待核对" in archived
    assert "600520 · 下单结果待核对" in archived
    ledger_path = config.data_dir / "paper_trades.jsonl"
    ledger_before = ledger_path.read_bytes()
    fill, = JsonPaperPortfolio(ledger_path).trades
    TickScheduler(config, reap_on_init=False)

    response = client.get(f"/api/jobs/runs/{run.id}")
    assert response.status_code == 200
    detail = response.json()
    assert "本轮已保存原始分析" in detail["analysis"]
    assert f"000716 · 已成交。{fill.trade_id}" in detail["analysis"]
    assert "000716 · 下单结果待核对" not in detail["analysis"]
    assert "600520 · 下单结果待核对" in detail["analysis"]
    assert detail["status"] == run.status
    step_data, = [step["data"] for step in detail["step_runs"] if (step.get("data") or {}).get("short_stock_review")]
    assert step_data["analysis"] == detail["analysis"]
    assert step_data["short_stock_review"] == detail["short_stock_review"]
    assert extract_analysis_from_artifact(run.artifact, run_id=run.id) == archived
    assert ledger_path.read_bytes() == ledger_before

    restored = read_short_stock_reviews(config.data_dir, day)
    assert restored["outcome_counts"] == {"executed": 1, "execution_unknown": 1}
    for rows in (detail["short_stock_review"]["candidates"], restored["rounds"][0]["candidates"]):
        assert rows[0]["execution"] == {"outcome": "executed", "trade_id": fill.trade_id, "source": "paper_ledger"}
        assert rows[1]["outcome"] == "execution_unknown"


def test_reconciled_trade_is_displayed_above_legacy_report_without_editing_it():
    archived = "000716 的下单结果待核对。"
    current = {"discovery_status": "available", "candidates": [{
        "symbol": "000716", "outcome": "executed", "trade_id": "fill-1",
        "execution": {"outcome": "executed", "trade_id": "fill-1", "source": "paper_ledger"},
    }]}
    analysis = short_stock_review.stock_review_run_analysis(archived, None, current)
    assert analysis.startswith("## 短线股票新建仓核对\n\n- 000716 · 已成交。fill-1")
    assert analysis.endswith("\n\n## 归档报告\n\n" + archived)


@pytest.mark.parametrize(
    "submission_outcome",
    ["not_authorized", "prose_only", "child_expired", "parent_stopped", "native_submitted", "native_child_expired"],
)
def test_final_report_keeps_unsubmitted_candidates_pending(config, monkeypatch, submission_outcome):
    from trade_compass_agent.llm.native import NativeAgentClient
    from trade_compass_agent.llm.providers import ChatCompletion, LLMExecutionCancelled, ToolCall
    from trade_compass_agent.runtime import loop

    now = datetime(2026, 12, 3, 10, 5)
    day = now.date()
    _freeze_intraday_candidates(
        config, monkeypatch, now, {"000716": 5.92, "600520": 9.36},
        plan="000716 必须回踩 5.80 至 5.90 元。\n600520 最新价不低于 9.30 元才考虑买入。",
    )
    real_agent = builtin_operations.run_agent_step
    submissions = []

    class FrozenModel:
        def stream_complete(self, messages, *, tools=None, **_kwargs):
            if messages[-1].content.startswith("本轮候选仍缺少已接受的判断"):
                submissions.append(messages[-1].content)
                assert [schema["function"]["name"] for schema in tools] == [short_stock_review.TOOL]
                if submission_outcome in {"child_expired", "native_child_expired"}:
                    raise LLMExecutionCancelled("Review continuation reached its local deadline")
                if submission_outcome == "parent_stopped":
                    AutonomousTradingStore(config.data_dir).set_enabled(False)
                    raise LLMExecutionCancelled("Parent task stopped")
                return ChatCompletion(content="两个标的均不满足入场条件。", tool_calls=[
                    ToolCall("unexpected", "place_paper_trade", '{"symbol":"000716","side":"buy"}'),
                ])
            return ChatCompletion(content="当轮未形成可执行买单。")

    class FrozenNativeModel(NativeAgentClient):
        def __init__(self):
            self.name, self.model = "codex", "frozen"

        def run_agent(self, messages, *, tools, execute_tool, **_kwargs):
            if not messages[-1].content.startswith("本轮候选仍缺少已接受的判断"):
                return ChatCompletion(content="当轮未形成可执行买单。")
            submissions.append(messages[-1].content)
            assert set(schema["function"]["name"] for schema in tools) == {short_stock_review.TOOL}
            if submission_outcome == "native_child_expired":
                raise LLMExecutionCancelled("Native continuation reached its local deadline")
            result = execute_tool(ToolCall("native-review", short_stock_review.TOOL, json.dumps({
                "symbol": "000716", "outcome": "conditions_not_met", "reason": "当轮未回踩计划区间",
            })))
            assert json.loads(result)["decision_source"] == "agent_submission"
            return ChatCompletion(content="已提交候选判断。")

    async def agent(ctx, prompt, job_id, **kwargs):
        whitelist = set() if submission_outcome == "not_authorized" else {short_stock_review.TOOL}
        return await real_agent(ctx, prompt, job_id, tool_whitelist=whitelist, **kwargs)

    model = FrozenNativeModel if submission_outcome.startswith("native_") else FrozenModel
    monkeypatch.setattr(loop, "create_chat_client", lambda *_: model())
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    monkeypatch.setattr(builtin_operations, "run_agent_step", agent)
    result = _run("autonomous_trading", day, config, submission_outcome)
    assert len(submissions) == (0 if submission_outcome == "not_authorized" else 1)
    restored = read_short_stock_reviews(config.data_dir, day)
    if submission_outcome == "native_submitted":
        assert restored["outcome_counts"] == {"conditions_not_met": 1, "decision_unrecorded": 1}
        assert restored["rounds"][0]["candidates"][0]["decision"]["reason"] == "当轮未回踩计划区间"
    else:
        assert restored["outcome_counts"] == {"decision_unrecorded": 2}
        assert all("decision" not in row for row in restored["rounds"][0]["candidates"])
    assert not (config.data_dir / "paper_trades.jsonl").exists()
    if submission_outcome == "parent_stopped":
        assert not result.get("data", {}).get("analysis")
    else:
        assert "当轮未形成可执行买单" in result["data"]["analysis"]
        assert "600520 · 尚无入场判断" in result["data"]["analysis"]
        assert result["degraded"]
