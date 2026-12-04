import asyncio
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from trade_compass_agent.config import AppConfig
from trade_compass_agent.ops.job_definition import StepContext, StepOutput
from trade_compass_agent.ops.run_store import SqliteRunStore
from trade_compass_agent.runtime.tools import builtin_operations as ops


def journal_review_response(issue=None, *, payload, numbers=None):
    if "reflection_source" in payload:
        return json.dumps({"review": [], "lessons": [], "sources": []})
    if "numeric_sections" in payload:
        return json.dumps({"price_multiples": [], "position_pnl": [], "trade_intervals": [], "trade_facts": [], **(numbers or {})})
    if "overall_activity_sentences" in payload:
        return json.dumps({section: [True] * len(rows) for section, rows in payload["overall_activity_sentences"].items()})
    response = {section: [[] for sentence in sentences] for section, sentences in payload["sentences"].items()}
    if issue:
        for index, sentence in enumerate(payload["sentences"]["review"]):
            if issue["quote"] in sentence:
                response["review"][index].append({key: value for key, value in issue.items() if key != "quote"})
                break
        else:
            response["review"].append([issue])
    return json.dumps(response)


def config_with_runs(tmp_path):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    store = SqliteRunStore(config.data_dir / "scheduler.db")
    with store._conn() as connection:
        for identity, status, stamp in [
            ("failed-intraday", "timed_out", "2026-10-21T14:35:00"),
            ("previous-day", "completed", "2026-10-20T15:30:00+00:00"),
            ("local-next-day", "failed", "2026-10-20T16:30:00+00:00"),
            ("current-review", "running", "2026-10-21T16:30:00"),
        ]:
            connection.execute("INSERT INTO job_runs(id,job_id,status,started_at,created_at) VALUES (?,?,?,?,?)",
                               (identity, "autonomous_trading", status, stamp, stamp))
    return config


def test_execution_context_uses_scheduler_day_and_preserves_statuses(tmp_path):
    config = config_with_runs(tmp_path)
    ctx = StepContext(config=config, date=date(2026, 10, 21), run_id="current-review")
    facts = ops._review_execution_context(ctx, days=1)
    assert facts["available"] is True
    assert {row["run_id"] for row in facts["recent_runs"]} == {"failed-intraday", "local-next-day"}
    assert facts["by_job"]["autonomous_trading"] == {"failed": 1, "timed_out": 1}
    assert facts["total_runs"] == 2 and facts["recent_runs_truncated"] is False
    assert facts["status_counts"] == {"failed": 1, "timed_out": 1}


def test_review_total_is_not_the_truncated_recent_detail_count(tmp_path):
    config = config_with_runs(tmp_path)
    store = SqliteRunStore(config.data_dir / "scheduler.db")
    with store._conn() as connection:
        for i in range(12):
            connection.execute("INSERT INTO job_runs(id,job_id,status,started_at,created_at) VALUES (?,?,?,?,?)",
                               (f"extra-{i}", "autonomous_trading", "timed_out", "2026-10-21T15:00:00", "2026-10-21T15:00:00"))
    facts = ops._review_execution_context(StepContext(config=config, date=date(2026, 10, 21), run_id="current-review"), days=1)
    assert facts["total_runs"] == 14
    assert sum(facts["by_job"]["autonomous_trading"].values()) == 14
    assert len(facts["recent_runs"]) == 12 and facts["recent_runs_truncated"] is True
    assert facts["status_counts"] == {"failed": 1, "timed_out": 13}


def test_weekly_context_includes_previous_days(tmp_path):
    config = config_with_runs(tmp_path)
    facts = ops._review_execution_context(StepContext(config=config, date=date(2026, 10, 21), run_id="current-review"), days=7)
    assert len(facts["recent_runs"]) == 3


def test_missing_job_database_is_unknown_and_does_not_create_state(tmp_path):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    facts = ops._review_execution_context(StepContext(config=config, date=date(2026, 10, 21)), days=1)
    assert facts["available"] is False
    assert not (config.data_dir / "scheduler.db").exists()


def seed_journal_action_records(data_dir, day, *, with_records):
    from trade_compass_agent.ops.audit import JsonAuditLog
    from trade_compass_agent.runtime.tools.short_stock_review import ShortStockReview

    path = data_dir / "workflows" / "autonomous_trading" / f"{day.isoformat()}.jsonl"
    path.parent.mkdir(parents=True)
    review = ShortStockReview("available", candidates={
        "000002": {"symbol": "000002", "evidence_status": "ready"},
    })
    if with_records:
        review.record_order({"symbol": "000002"}, '{"trade_rejected":true,"error":"超出账户范围"}')
    else:
        review.record({"symbol": "000002", "outcome": "conditions_not_met", "reason": "计划未满足"})
    path.write_text(json.dumps({
        "workflow_id": "autonomous_trading", "as_of": day.isoformat(), "run_id": "round-1",
        "data": {"short_stock_review": review.snapshot()},
    }) + "\n")
    audit = JsonAuditLog(data_dir / "audit.jsonl")
    stamp = datetime.fromisoformat(f"{day.isoformat()}T10:00:00")
    audit.record("trading_signal", "计划止损价", {"symbol": "000002", "stop_loss": 8}, timestamp=stamp)
    audit.record("take_profit_review", "昨日记录", {"symbol": "000005", "outcome": "completed"},
                 timestamp=stamp - timedelta(days=1))
    if with_records:
        audit.record("take_profit_review", "完成审查", {"symbol": "000002", "outcome": "completed"}, timestamp=stamp)
        audit.record("stop_loss_adjustment", "调整止损",
                     {"symbol": "000002", "previous_stop": 8, "new_stop": 9}, timestamp=stamp)


def seed_journal_sell_receipt(data_dir, day):
    from trade_compass_agent.runtime.session import SessionMessageRecord, SessionStore

    store = SessionStore(data_dir / "agent_sessions")
    session = store.get_or_create("scheduler-autonomous_trading-execution-round-1-" + day.isoformat())
    stamp = datetime.fromisoformat(day.isoformat() + "T14:00:00")
    for identity, symbol, when, receipt in (
        ("sell", "600001", stamp, {"trade_rejected": True, "error": "超过可卖股数"}),
        ("yesterday", "600002", stamp - timedelta(days=1), {"trade_rejected": True, "error": "超过可卖股数"}),
        ("unknown", "600003", stamp, {"execution_unconfirmed": True, "error": "结果待核对"}),
    ):
        args = json.dumps({"symbol": symbol, "side": "sell", "account": "mid_term"})
        store.append(session, SessionMessageRecord(
            "assistant", "", when, tool_calls=[{"id": identity, "type": "function",
            "function": {"name": "place_paper_trade", "arguments": args}}],
        ))
        store.append(session, SessionMessageRecord(
            "tool", json.dumps(receipt), when, name="place_paper_trade", tool_call_id=identity,
        ))


def test_journal_uses_exchange_receipt_and_aware_result_day_across_host_midnight(tmp_path):
    from trade_compass_agent.ops.journal_actions import journal_actions
    from trade_compass_agent.runtime.session import SessionMessageRecord, SessionStore

    store = SessionStore(tmp_path / "agent_sessions")
    session = store.get_or_create("ordinary-session")
    host_wall_time = datetime(2026, 11, 23, 17, 30)
    for call_id, receipt, result_at in (
        ("fill", {"status": "executed", "symbol": "600001", "trade_id": "fill-a",
                  "price_source": "market_quote", "timestamp": "2026-11-24T09:30:00"}, None),
        ("delayed-read", {"status": "executed", "symbol": "600001", "trade_id": "prior-fill",
                          "timestamp": "2026-11-23T09:30:00+08:00"}, "2026-11-24T01:30:00+00:00"),
        ("reject", {"trade_rejected": True, "error": "账户额度不足"}, "2026-11-24T01:30:00+00:00"),
        ("unknown", {"execution_unconfirmed": True}, "2026-11-24T01:30:00+00:00"),
    ):
        store.append(session, SessionMessageRecord("assistant", "", host_wall_time, tool_calls=[
            {"id": call_id, "function": {"name": "place_paper_trade",
                                          "arguments": {"symbol": "600001", "side": "buy"}}},
        ]))
        store.append(session, SessionMessageRecord("tool", json.dumps(receipt), host_wall_time, name="place_paper_trade",
                                                   tool_call_id=call_id, tool_result_at=result_at))
    assert any(row.tool_result_at for row in store.load(session.session_id).messages)
    today = journal_actions(tmp_path, date(2026, 11, 24), "Asia/Shanghai")["orders"]
    assert [(row["tool_call_id"], row["outcome"]) for row in today] == [
        ("fill", "executed"), ("reject", "rejected"), ("unknown", "execution_unknown"),
    ]
    prior = journal_actions(tmp_path, date(2026, 11, 23), "Asia/Shanghai")["orders"]
    assert [row["trade_id"] for row in prior] == ["prior-fill"]


@pytest.mark.parametrize("recovered", [False, True])
def test_journal_and_period_review_agree_on_a_market_fill_across_timezones(tmp_path, monkeypatch, recovered):
    from trade_compass_agent.config import SchedulerConfig
    from trade_compass_agent.ops.journal_actions import journal_actions, render_journal_body
    from trade_compass_agent.runtime.review_period import ReviewPeriod
    from trade_compass_agent.runtime.session import SessionMessageRecord, SessionStore
    from trade_compass_agent.runtime.tools import portfolio

    zone = "America/Los_Angeles"
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory",
                       scheduler=SchedulerConfig(timezone=zone))
    shanghai = datetime(2026, 11, 24, 9, 45)
    local_day = date(2026, 11, 23)
    next_day = date(2026, 11, 24)
    monkeypatch.setattr(portfolio, "_market_now", lambda: shanghai)
    monkeypatch.setattr(portfolio, "_latest_execution_price", lambda *_: (10, shanghai))
    monkeypatch.setattr(portfolio, "buying_power", lambda *_: 100_000)
    monkeypatch.setattr(portfolio, "require_single_account", lambda *_: None)
    monkeypatch.setattr(portfolio, "_sync_decision_journal", lambda *_: None)
    stack = SimpleNamespace(config=config)
    args = {"symbol": "000001", "side": "buy", "quantity": 1200, "price_source": "market_quote",
            "trade_id": "market-fill", "record_decision": False}
    raw = portfolio.tool_place_paper_trade(stack, **args)
    fill = json.loads(raw)
    assert fill["status"] == "executed" and fill["timestamp"] == shanghai.isoformat()
    ledger_path = config.data_dir / "paper_trades.jsonl"
    ledger_bytes = ledger_path.read_bytes()

    store = SessionStore(config.data_dir / "agent_sessions")
    session = store.get_or_create("cross-timezone")
    stamp = datetime(2026, 11, 23, 17, 45)
    store.append(session, SessionMessageRecord("assistant", "", stamp, tool_calls=[
        {"id": "order", "function": {"name": "place_paper_trade", "arguments": json.dumps(args)}},
    ]))
    if recovered:
        store.append(session, SessionMessageRecord(
            "tool", json.dumps({"execution_unconfirmed": True, "trade_id": "market-fill"}), stamp,
            name="place_paper_trade", tool_call_id="order", tool_result_at="2026-11-24T01:45:00+00:00",
        ))
        assert journal_actions(config.data_dir, local_day, zone)["orders"][0]["outcome"] == "execution_unknown"
        later = datetime(2026, 11, 24, 9)
        store.append(session, SessionMessageRecord("user", "继续核对", later))
        # The new turn may reuse a call ID. Only the original order ID belongs to the recovered receipt.
        store.append(session, SessionMessageRecord("assistant", "", later, tool_calls=[
            {"id": "order", "function": {"name": "place_paper_trade", "arguments": json.dumps({
                **args, "symbol": "000002", "trade_id": "new-order",
            })}},
        ]))
        raw = json.dumps({**json.loads(portfolio.revoke_and_reconcile_paper_trade(
            config.data_dir, config.trading_costs, "market-fill", sync_projections=False,
        )), "historical": True})
        stamp = later
    store.append(session, SessionMessageRecord(
        "tool", raw, stamp, name="place_paper_trade", tool_call_id="order",
    ))

    claim = "今日000001买入1,200股。"
    def review(_system, message, _schema):
        data = json.loads(message)
        return journal_review_response({"quote": claim, "kind": "fills", "symbol": "000001", "side": "buy"},
                                       payload=data)

    for day, count in ((local_day, 1), (next_day, 0)):
        with portfolio.journal_ledger_read(day):
            receipt = portfolio.tool_analyze_portfolio(stack)
        ledger = json.loads(receipt)
        assert ledger["day_trade_count"] == count
        assert ledger["recent_trades"][0]["timestamp"] == shanghai.isoformat()
        assert ledger["journal_trade_facts"][0]["date"] == local_day.isoformat()
        actions = journal_actions(config.data_dir, day, zone)
        assert [(row["symbol"], row["outcome"]) for row in actions["orders"]] == ([("000001", "executed")] if count else [])
        period = ReviewPeriod.read(config, day, cutoff=datetime(2026, 11, 25))
        assert period.evidence["current"]["trade_count"] == count
        body, findings, _ = render_journal_body(
            f"## 持仓与复盘\n{claim}\n\n## 教训与待核实\n保留成交记录。",
            [("analyze_portfolio", receipt)], day.isoformat(), timezone=zone, actions=actions, reflections={}, review_call=review,
        )
        assert (claim in body) == bool(count)
        assert [finding.code for finding in findings] == ([] if count else ["journal_activity_unsupported"])
    assert ledger_path.read_bytes() == ledger_bytes


@pytest.mark.parametrize("with_records", [False, True])
@pytest.mark.parametrize("unsupported_overview", [None, "今日零对话、零成交，账户维持原持仓，无任何操作。",
                                                   "各账户全天均未采取任何交易或风控行动。",
                                                   "invalid-review", "unbound-quote"])
def test_journal_publishes_only_recorded_action_outcomes(tmp_path, monkeypatch, with_records, unsupported_overview):
    from trade_compass_agent.config import LLMConfig
    from trade_compass_agent.llm.providers import ChatCompletion
    from trade_compass_agent.runtime import loop
    from trade_compass_agent.runtime.session import SessionStore
    from trade_compass_agent.runtime.tools.registry import ToolRegistry

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="lmstudio", model="qwen3.8-27b"))
    day = date(2026, 11, 24)
    seed_journal_action_records(config.data_dir, day, with_records=with_records)
    if with_records:
        seed_journal_sell_receipt(config.data_dir, day)
    audit = config.data_dir / "audit.jsonl"
    with audit.open("ab") as log:
        log.write(b'{"event_type":')
    audit_before = audit.read_bytes()

    receipt = json.dumps({"positions": [], "ledger_available": True, "ledger_date": day.isoformat(),
                          "day_trade_count": 0, "total_trade_count": 1, "recent_trades": [
        {"symbol": "000001", "side": "sell", "quantity": 100, "price": 11,
         "timestamp": "2026-11-21T10:00:00", "trade_id": "close-a"},
    ]})
    draft = ("## 持仓与复盘\n000001 原仓已平仓，随后建立新仓。完成一条反思。当日新决议记录原仓已平仓。\n\n"
             "## 教训与待核实\n不能用零成交推断未发生委托，仍需核对回执。")
    invalid_review = unsupported_overview in {"invalid-review", "unbound-quote"}
    if unsupported_overview and not invalid_review:
        draft = draft.replace("完成一条反思。", f"完成一条反思。{unsupported_overview}")

    def complete(messages, **kwargs):
        if messages[-1].name is None and messages[0].content.startswith("只核对盘后日记"):
            assert kwargs["tools"] is None
            payload = json.loads(messages[-1].content)
            if any(key in payload for key in ("reflection_source", "numeric_sections", "overall_activity_sentences")):
                return ChatCompletion(content=journal_review_response(payload=payload))
            assert payload["date"] == day.isoformat()
            assert "day_trade_count" not in payload and "action_records" not in payload
            assert payload["sentences"]["lessons"] == ["不能用零成交推断未发生委托，仍需核对回执。"]
            if unsupported_overview == "invalid-review":
                return ChatCompletion(content='{"review":null}')
            issue = {"kind": "overall_activity", "quote": unsupported_overview} if unsupported_overview else None
            return ChatCompletion(content=journal_review_response(issue, payload=payload))
        assert messages[-1].name == "analyze_portfolio" and messages[-1].content == receipt
        prompt = next(row.content for row in messages if row.role == "user" and "今日交易日记" in row.content)
        assert "成交明细、委托、止盈审查和止损调整由程序根据对应记录生成" in prompt
        assert "零成交不能据此判断没有操作、正常观望或检查正常" in prompt
        assert "600001 卖出 中线 下单被拒" not in prompt
        return ChatCompletion(content=draft)

    monkeypatch.setattr(loop, "create_chat_client", lambda _: SimpleNamespace(
        name="lmstudio", model="qwen3.8-27b", stream_complete=complete,
    ))
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    monkeypatch.setattr(loop.AgentLoop, "_maybe_background_review", lambda *args, **kwargs: None)
    monkeypatch.setattr(ToolRegistry, "execute", lambda _, name, args: receipt if name == "analyze_portfolio" else "{}")
    ctx = StepContext(config=config, date=day, run_id="journal-results", step_timeout_seconds=240,
                      upstream={"reflection": StepOutput("完成一条反思", {"lessons": ["原仓平仓与新仓独立"]})})
    output = asyncio.run(ops.agent_daily_journal(ctx))
    body = output.data["analysis"]
    assert "本地账本记录当日无成交" in body
    if invalid_review:
        assert "日记正文的当日操作与反思观测核对未完成" in body
        assert output.data["degraded"] is True
    elif unsupported_overview:
        assert unsupported_overview not in body and "含有无法从记录核实的当日活动结论" in body
        assert "不能用零成交推断未发生委托" in body
        assert output.data["degraded"] is True
    else:
        assert "原仓已平仓，随后建立新仓" in body and "完成一条反思" in body
        assert "不能用零成交推断未发生委托" in body
    assert "000005" not in body and audit.read_bytes() == audit_before
    if with_records:
        assert "600001 卖出 中线 下单被拒" in body and "600003 卖出 中线 下单结果待核对" in body
        assert "000002 下单被拒" in body and "600002" not in body
        assert "止盈审查：000002 已完成" in body and "止损调整：000002 由 8 元调至 9 元" in body
    else:
        assert all(f"{label}：未核实" in body for label in ("模拟委托", "止盈审查", "止损调整"))
        assert "下单被拒" not in body and "由 8 元调至 9 元" not in body
    persisted = SessionStore(config.data_dir / "agent_sessions").load(output.data["session_id"])
    assert persisted.messages[-1].content == body
    verification = output.data["verification"]
    artifact = json.loads((config.data_dir / "report_artifacts" / f"{verification['artifact_id']}.json").read_text())
    assert artifact["published_text"] == body
    assert artifact["composition_input"]["draft"] == draft
    assert artifact["journal_activity_review"] == (None if invalid_review else {"review": not unsupported_overview, "lessons": True})
    issues = artifact["journal_activity_issues"]
    if invalid_review:
        assert issues is None
    else:
        assert issues == {"review": {"kind": "overall_activity", "quote": unsupported_overview} if unsupported_overview else None,
                          "lessons": None}
    assert (verification["report"] == "partial") is bool(unsupported_overview)
    records = next(row for row in artifact["receipts"] if row["tool"] == "journal_action_records")
    actions = json.loads(records["result"])
    assert all(bool(entries) is with_records for entries in actions.values())


@pytest.mark.parametrize(("claim", "recorded_return", "multiple", "unsupported"), [
    ("000002 核验时的持仓浮盈率为 +10%。", "", None, False),
    ("反思记录记载 000002 单日涨幅为 10%。", "", None, True),
    ("反思记录记载 000002 单日涨幅为 10%。", "000002 在 2026-11-23 的单日股价涨幅为 10%。", None, False),
    ("反思记录记载 000002 单日涨幅为 10%。", "000003 在 2026-11-23 的单日股价涨幅为 10%。", None, True),
    ("反思记录记载 000002 单日涨幅为 10%。", "000002 截至 2026-11-23 的本周股价涨幅为 10%。", None, True),
    ("000001 新仓成本20元是原仓卖出价11元的两倍。", "", 2, True),
    ("000001 新仓成本20元约为原仓卖出价11元的1.82倍。", "", 1.82, False),
    ("000001 新仓成本30元是原仓卖出价10元的3倍。", "", 3, True),
    ("000001 原仓卖出价11元，新仓成本20元。", "", None, False),
])
def test_journal_preserves_observation_scope_from_reflection_to_publication(
    tmp_path, monkeypatch, claim, recorded_return, multiple, unsupported,
):
    from trade_compass_agent.config import AgentConfig, LLMConfig
    from trade_compass_agent.llm.providers import ChatCompletion
    from trade_compass_agent.ops import reflection_resolver
    from trade_compass_agent.ops.reflection import ResolvedReflection
    from trade_compass_agent.runtime import loop
    from trade_compass_agent.runtime.session import SessionStore

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="lmstudio", model="qwen3.8-27b"),
                       agent=AgentConfig(learning_enabled=False, llm_session_titles=False))
    day = date(2026, 11, 24)
    from trade_compass_agent.domain import AccountKind, PaperTrade
    from trade_compass_agent.portfolio import JsonPaperPortfolio

    portfolio = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    for trade_id, side, price, stamp in (
        ("original", "buy", 10, datetime(2026, 11, 20, 10)),
        ("exit", "sell", 11, datetime(2026, 11, 21, 10)),
        ("new", "buy", 20, datetime(2026, 11, 22, 10)),
    ):
        portfolio.record(PaperTrade(symbol="000001", account=AccountKind.SHORT_STOCK, side=side,
                                    quantity=100, price=price, timestamp=stamp, reason=trade_id, trade_id=trade_id))
    positions = [
        {"symbol": "000001", "account": "short_stock", "status": "closed", "observed_on": "2026-11-23"},
        {"symbol": "000002", "account": "short_stock", "actual_pnl_pct": 10.0,
         "delta_pnl_pct": 10.0, "observed_on": day.isoformat()},
    ]
    saved = ResolvedReflection("close", "old", "2026-11-20", actuals={"positions": positions},
                               lesson="000001 预测+0.0%→已平仓；000002 +0.0%→+10.0% (+10.0%)")
    monkeypatch.setattr(reflection_resolver, "resolve_all_job_reflections", lambda *args, **kwargs: {"close": [saved]})
    ctx = StepContext(config=config, date=day, run_id="journal-reflection", step_timeout_seconds=240,
                      reflection_context=recorded_return)
    ctx.upstream["reflection"] = asyncio.run(ops.resolve_reflections(ctx))
    expected_observations = [{"job_id": "close", "run_date": saved.run_date, **row} for row in positions]
    assert ctx.upstream["reflection"].data["position_observations"] == expected_observations
    supporting = "000001 的原仓已平仓，后来新开的仓位单独核算。"
    lessons = "按原仓与新仓分别记录反思。"
    draft = f"## 持仓与复盘\n{supporting}{claim}\n\n## 教训与待核实\n{lessons}"
    review_requests = []
    review_deadlines = []

    def complete(messages, **kwargs):
        if messages[0].content.startswith("只核对盘后日记"):
            from trade_compass_agent.llm.providers import _request_deadline

            assert kwargs["tools"] is None
            review_deadlines.append(_request_deadline.get())
            payload = json.loads(messages[-1].content)
            review_requests.append(payload)
            if "numeric_sections" in payload:
                comparisons = [{"quote": claim, "section": "review", "symbol": "000001", "account": None,
                                "basis": "exit_price", "price": 30 if multiple == 3 else 20,
                                "base_price": 10 if multiple == 3 else 11, "multiple": multiple}]
                return ChatCompletion(content=journal_review_response(
                    payload=payload, numbers={"price_multiples": comparisons if multiple == 1.82 else []},
                ))
            if "reflection_source" not in payload:
                return ChatCompletion(content=journal_review_response(payload=payload))
            claims = [{"quote": claim, "symbol": "000002", "percent": 10, "window": "day", "through": None}]
            sources = [{"quote": recorded_return, "symbol": recorded_return[:6], "percent": 10,
                        "window": "week" if "本周" in recorded_return else "day", "through": "2026-11-23"}]
            return ChatCompletion(content=json.dumps({
                "review": claims if "单日" in claim else [], "lessons": [], "sources": sources if recorded_return else [],
            }))
        prompt = next(message.content for message in messages
                      if message.role == "user" and "今日交易日记" in message.content)
        assert "2026-11-24 核验时相对持仓成本的浮动盈亏率为 +10%" in prompt
        assert "2026-11-23 核验时原仓已平仓" in prompt
        assert "正文只解释这些反思的意义与限制" in prompt
        assert "正文不要重复成交日期、价格、股数或成交编号" in prompt
        return ChatCompletion(content=draft)

    monkeypatch.setattr(loop, "create_chat_client", lambda _: SimpleNamespace(
        name="lmstudio", model="qwen3.8-27b", stream_complete=complete,
    ))
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    result = asyncio.run(ops.agent_daily_journal(ctx)).data
    assert len(review_requests) == 3
    assert review_deadlines[0] == review_deadlines[1] < review_deadlines[2]
    records = {"position_observations": expected_observations, "lessons": [saved.lesson],
               "historical_context": recorded_return}
    assert "reflection_source" not in review_requests[0] and "action_records" not in review_requests[1]
    assert review_requests[1]["reflection_source"] == "\n".join([recorded_return, saved.lesson]).strip()
    body = result["analysis"]
    assert lessons in body and (claim in body) is not unsupported
    assert (result["verification"]["report"] == "partial") is unsupported
    assert "000002（短线股票） · 2026-11-24 核验时相对持仓成本的浮动盈亏率为 +10%，该记录未核实股价涨跌周期" in body
    assert "000001（短线股票） · 2026-11-23 核验时原仓已平仓" in body
    if not unsupported:
        assert supporting in body
    persisted = SessionStore(config.data_dir / "agent_sessions").load(result["session_id"])
    assert persisted.messages[-1].content == body
    artifact = json.loads((config.data_dir / "report_artifacts" / f"{result['verification']['artifact_id']}.json").read_text())
    assert artifact["composition_input"]["draft"] == draft
    assert artifact["journal_reflection_issues"] == {"review": claim if unsupported and multiple is None else None, "lessons": None}
    price_issues = artifact["journal_price_multiple_issues"]
    if unsupported and multiple is not None:
        assert price_issues == {"review": claim.rstrip("。")}
    else:
        assert price_issues == {}
    assert artifact["journal_activity_review"] == {"review": True, "lessons": True}
    receipt = next(row for row in artifact["receipts"] if row["tool"] == "journal_reflection_records")
    assert json.loads(receipt["result"]) == records


@pytest.mark.parametrize("claimed", [20, 40])
def test_journal_checks_individual_pnl_even_when_total_is_right(claimed):
    from trade_compass_agent.ops.journal_actions import render_journal_body

    day = "2026-11-24"
    claim = f"000001 浮盈 {claimed} 元，000002 浮盈 20 元，合计 60 元。"
    draft = f"## 持仓与复盘\n{claim}\n\n## 教训与待核实\n分别看持仓与账户合计。"
    receipts = [("analyze_portfolio", json.dumps({
        "ledger_available": True, "ledger_date": day, "day_trade_count": 0,
        "positions": [
            {"symbol": "000001", "account": "short_stock", "price_is_fresh": True, "unrealized_pnl": 40},
            {"symbol": "000002", "account": "short_stock", "price_is_fresh": True, "unrealized_pnl": 20},
        ],
    }))]
    call_count = 0

    def review(_system, user, _schema):
        nonlocal call_count
        call_count += 1
        payload = json.loads(user)
        if "numeric_sections" not in payload:
            return journal_review_response(payload=payload)
        return journal_review_response(payload=payload, numbers={
            "position_pnl": [
                {"quote": f"000001 浮盈 {claimed} 元", "section": "review", "symbol": "000001", "account": None, "amount": claimed},
                {"quote": "000002 浮盈 20 元", "section": "review", "symbol": "000002", "account": None, "amount": 20},
            ],
        })

    body, findings, issues = render_journal_body(
        draft, receipts, day, timezone="Asia/Shanghai", actions={}, reflections={}, review_call=review,
    )
    assert call_count == 3
    assert "分别看持仓与账户合计" in body
    if claimed == 40:
        assert claim in body and not findings and issues["position_pnl"] == {}
    else:
        assert claim not in body
        assert [finding.code for finding in findings] == ["journal_position_pnl_unsupported"]
        assert issues["position_pnl"] == {"review": "000001 浮盈 20 元"}


@pytest.mark.parametrize("extract_interval", [True, False])
@pytest.mark.parametrize(("phrase", "days", "buy_date", "account", "sold_quantity", "supported"), [
    ("次日重新买入", 1, "2026-11-22", "short_stock", 200, False),
    ("两天后重新买入", 2, "2026-11-22", "short_stock", 200, True),
    ("隔天重新买入", 1, "2026-11-21", "short_stock", 200, True),
    ("两天后重新买入", 2, "2026-11-22", "etf_rotation", 200, False),
    ("两天后重新买入", 2, "2026-11-22", "short_stock", 100, False),
    ("11 月 23 日重新买入", None, "2026-11-22", "short_stock", 200, True),
])
def test_journal_checks_reentry_interval_using_local_fill_days(
    tmp_path, phrase, days, buy_date, account, sold_quantity, supported, extract_interval,
):
    from trade_compass_agent.domain import AccountKind, PaperTrade
    from trade_compass_agent.ops.journal_actions import render_journal_body
    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.runtime.market_stack import MarketStack
    from trade_compass_agent.runtime.tools.portfolio import journal_ledger_read, tool_analyze_portfolio

    day = "2026-11-24"
    claim = f"000001 在 11 月 21 日平仓，{phrase}。"
    draft = f"## 持仓与复盘\n{claim}\n\n## 教训与待核实\n分别核算原仓与新仓。"
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    portfolio = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    for trade_id, side, quantity, kind, timestamp in (
        ("open", "buy", 200, "short_stock", "2026-11-18T16:30:00Z"),
        ("sell", "sell", sold_quantity, "short_stock", "2026-11-20T16:30:00Z"),
        ("buy", "buy", 100, account, f"{buy_date}T16:45:00Z"),
    ):
        portfolio.record(PaperTrade(symbol="000001", account=AccountKind(kind), side=side,
                                    quantity=quantity, price=10, timestamp=datetime.fromisoformat(timestamp),
                                    reason=trade_id, trade_id=trade_id))
    with journal_ledger_read(date.fromisoformat(day)):
        receipts = [("analyze_portfolio", tool_analyze_portfolio(MarketStack.from_config(config)))]

    def review(_system, user, _schema):
        payload = json.loads(user)
        if "numeric_sections" not in payload:
            return journal_review_response(payload=payload)
        intervals = [] if days is None or not extract_interval else [{
            "section": "review", "quote": claim, "symbol": "000001", "account": None,
            "sold_on": "2026-11-21", "bought_on": None, "days": days, "unit": "calendar",
        }]
        close_claim = {
            "section": "review", "quote": claim.split("，", 1)[0],
            "symbol": "000001", "action": "close", "date": "2026-11-21",
        }
        trades = [close_claim]
        if days is None:
            trades.append({"section": "review", "quote": phrase, "symbol": "000001",
                           "action": "reentry", "date": "2026-11-23"})
        return journal_review_response(payload=payload, numbers={"trade_intervals": intervals, "trade_facts": trades})

    body, findings, issues = render_journal_body(
        draft, receipts, day, timezone="Asia/Shanghai", actions={}, reflections={}, review_call=review,
    )
    assert (claim in body) is supported
    assert "分别核算原仓与新仓" in body
    assert {finding.code for finding in findings} == (
        set() if supported else {"journal_trade_interval_unsupported"}
        | ({"journal_trade_fact_unsupported"} if sold_quantity < 200 else set())
    )
    assert issues["trade_intervals"] == ({} if supported else {"review": claim.rstrip("。")})


@pytest.mark.parametrize("ledger", ["valid", "filled", "missing", "corrupt", "recovered", "concurrent_fill"])
def test_journal_first_portfolio_read_never_fetches_market_data(tmp_path, monkeypatch, ledger):
    from dataclasses import replace
    from trade_compass_agent.config import AgentConfig, LLMConfig
    from trade_compass_agent.llm.providers import ChatCompletion, ChatMessage, ToolCall
    from trade_compass_agent.ops.journal_actions import journal_writer_context
    from trade_compass_agent.runtime import loop
    from trade_compass_agent.runtime.tools import portfolio as tools
    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.domain import AccountKind, PaperTrade

    monkeypatch.setattr("trade_compass_agent.runtime.tools.portfolio.is_historical_journal", lambda *_: False)
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="lmstudio", model="qwen3.8-27b"),
                       agent=AgentConfig(max_tool_rounds=2, llm_session_titles=False))
    path = config.data_dir / "paper_trades.jsonl"
    refreshed_ledgers = {"recovered", "concurrent_fill"}
    if ledger in {"valid", "filled"} | refreshed_ledgers:
        storage = JsonPaperPortfolio(path)
        storage.record(PaperTrade(symbol="000001", account=AccountKind.SHORT_STOCK, side="buy",
                                  quantity=100, price=10, reason="fixture", trade_id="old-a",
                                  timestamp=datetime(2026, 11, 24 if ledger == "filled" else 23, 10)))
    if ledger == "corrupt":
        path.parent.mkdir()
        path.write_text('{"torn":')

    def network(*_args, **_kwargs):
        pytest.fail("Journal ledger prefetch touched external quotes or fund flow")

    refreshes, learned, background = [], [], []

    def quotes(portfolio, provider):
        refreshes.append(True)
        return [replace(p, last_price=10.25, price_is_fresh=True, price_source="market_quote")
                for p in portfolio.positions()]

    def complete(messages, **kwargs):
        if messages[0].content.startswith("只核对盘后日记"):
            return ChatCompletion(content=journal_review_response(payload=json.loads(messages[-1].content)))
        if messages[-1].name == "journal_final_sources":
            assert ledger in refreshed_ledgers and kwargs["tools"] is None
            assert all(not row.tool_calls and row.role != "tool" for row in messages)
            receipts = json.loads(messages[-1].content)["receipts"]
            assert [row["tool"] for row in receipts] == ["analyze_portfolio", "analyze_portfolio"]
            previous, receipt = [json.loads(row["result"]) for row in receipts]
            assert refreshes == [True] and receipt["positions"][0]["price_is_fresh"] is True
            assert receipt["positions"][0]["last_price"] == 10.25
            assert receipt["day_trade_count"] == (ledger == "concurrent_fill")
            assert previous.get("day_trade_count") == (0 if ledger == "recovered" else None)
            assert "positions" not in previous and "recent_trades" not in previous
            assert receipt["positions"][0]["quantity"] == (200 if ledger == "concurrent_fill" else 100)
            return ChatCompletion(content=json.dumps({"review": "持仓估值已核实。", "lessons": "按恢复行情核对持仓。"}))
        assert messages[-1].name == "analyze_portfolio"
        receipt = json.loads(messages[-1].content)
        if ledger in {"valid", "filled"} | refreshed_ledgers:
            assert receipt["ledger_date"] == "2026-11-24" and receipt["day_trade_count"] == (ledger == "filled")
            assert receipt["recent_trades"][0]["trade_id"] == "old-a"
            assert receipt["positions"][0]["price_is_fresh"] is False
            assert not {"last_price", "market_value", "unrealized_pnl", "pnl_pct"} & receipt["positions"][0].keys()
            assert receipt["total_market_value"] is None and receipt["concentration_top5"] is None
            assert receipt["account_summaries"][0]["unrealized_pnl"] is None
            assert not refreshes
            if ledger == "concurrent_fill":
                storage.record(PaperTrade(symbol="000001", account=AccountKind.SHORT_STOCK, side="buy",
                                          quantity=100, price=10, reason="fixture", trade_id="concurrent",
                                          timestamp=datetime(2026, 11, 24, 10)))
            if ledger in refreshed_ledgers:
                return ChatCompletion(content=None, tool_calls=[ToolCall("refresh", "analyze_portfolio", "{}")])
        else:
            assert receipt["error"] and "day_trade_count" not in receipt
        return ChatCompletion(content="## 持仓与复盘\n持仓按账本核对。\n\n## 教训与待核实\n估值等待有效行情。")

    monkeypatch.setattr(tools, "_fetch_exit_review_market_context", network)
    monkeypatch.setattr(JsonPaperPortfolio, "positions_with_market_prices", quotes if ledger in refreshed_ledgers else network)
    monkeypatch.setattr(loop, "create_chat_client", lambda _: SimpleNamespace(
        name="lmstudio", model="qwen3.8-27b", stream_complete=complete,
    ))
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    monkeypatch.setattr(loop, "curate_turn_insight", lambda **kwargs: learned.append(kwargs["response"].summary))
    monkeypatch.setattr(loop.AgentLoop, "_maybe_background_review", lambda *args, **kwargs: background.append(True))
    output = asyncio.run(ops.agent_daily_journal(StepContext(
        config=config, date=date(2026, 11, 24), step_timeout_seconds=240, run_id="offline-ledger",
    )))
    expected = {"valid": "当日无成交", "filled": "当日成交 1 笔", "recovered": "当日无成交",
                "concurrent_fill": "当日成交 1 笔"}
    assert expected.get(ledger, "当日成交未核实") in output.data["analysis"]
    assert bool(learned) is bool(background) is (ledger in refreshed_ledgers)
    if ledger in refreshed_ledgers:
        assert output.data["degraded"] is False and "持仓估值已核实" in output.data["analysis"]
        assert "000001（短线股票）· 现价 10.25 元，市值" in output.data["analysis"]
        assert "持仓价格未更新" not in output.data["analysis"]
        artifact_id = output.data["verification"]["artifact_id"]
        artifact = json.loads((config.data_dir / "report_artifacts" / f"{artifact_id}.json").read_text())
        first, second = [json.loads(row["result"]) for row in artifact["receipts"] if row["tool"] == "analyze_portfolio"]
        assert first["day_trade_count"] == 0
        assert second["day_trade_count"] == (ledger == "concurrent_fill")
        assert (first["recent_trades"] == second["recent_trades"]) is (ledger == "recovered")
        assert first["positions"][0]["price_is_fresh"] is False
        assert second["positions"][0]["price_is_fresh"] is True
        second.pop("ledger_date")
        changed = [ChatMessage(role="tool", name="analyze_portfolio", content=json.dumps(row)) for row in (first, second)]
        assert journal_writer_context(changed) is changed


@pytest.mark.parametrize("read_other_source", [True, False])
def test_journal_prefetch_timeout_keeps_normal_fallback_without_claiming_zero(
    tmp_path, monkeypatch, read_other_source,
):
    from trade_compass_agent.config import AgentConfig, LLMConfig
    from trade_compass_agent.llm.providers import ChatCompletion, ToolCall
    from trade_compass_agent.runtime import loop

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="lmstudio", model="qwen3.8-27b"),
                       agent=AgentConfig(max_tool_rounds=2, llm_session_titles=False))
    monkeypatch.setattr("trade_compass_agent.runtime.tools.portfolio.is_historical_journal", lambda *_: False)
    reads = []

    def execute(calls, *_args, on_start, on_result):
        (tool,) = calls
        started = loop.time.monotonic()
        on_start(tool)
        reads.append(tool.name)
        result = ('{"error":"本地账本读取超时","timed_out":true}' if tool.name == "analyze_portfolio"
                  else '{"execution_trades":[{"trade_id":"read-1"}]}')
        on_result(tool, started, result)
        return {tool.id: result}

    def complete(messages, **kwargs):
        if messages[0].content.startswith("只核对盘后日记"):
            return ChatCompletion(content=journal_review_response(payload=json.loads(messages[-1].content)))
        last = messages[-1]
        if last.role == "tool" and last.name == "analyze_portfolio":
            if read_other_source:
                return ChatCompletion(content=None, tool_calls=[
                    ToolCall("local-read", "search_decisions", '{"query":"000001"}'),
                ])
            return ChatCompletion(content=None)
        if read_other_source:
            assert last.name == "journal_final_sources" and kwargs["tools"] is None
            assert json.loads(last.content)["receipts"][-1]["tool"] == "search_decisions"
            return ChatCompletion(content=json.dumps({"review": "已取得成交明细。", "lessons": "完整账本待核对。"}))
        assert "当日成交及操作状态由程序生成" in last.content
        assert "必须明确本轮未成交" not in last.content
        return ChatCompletion(content="## 持仓与复盘\n持仓未核实。\n\n## 教训与待核实\n完整账本待核对。")

    monkeypatch.setattr(loop, "_execute_tool_calls", execute)
    monkeypatch.setattr(loop, "create_chat_client", lambda _: SimpleNamespace(
        name="lmstudio", model="qwen3.8-27b", stream_complete=complete,
    ))
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    monkeypatch.setattr(loop.AgentLoop, "_maybe_background_review", lambda *args, **kwargs: None)
    output = asyncio.run(ops.agent_daily_journal(StepContext(
        config=config, date=date(2026, 11, 24), step_timeout_seconds=240, run_id="ledger-timeout",
    )))
    assert reads == (["analyze_portfolio", "search_decisions"] if read_other_source else ["analyze_portfolio"])
    assert "当日成交未核实" in output.data["analysis"]
    assert ("已取得成交明细" in output.data["analysis"]) is read_other_source


def test_run_owned_receipts_prove_partial_activity_but_legacy_traces_stay_unknown(tmp_path):
    config = config_with_runs(tmp_path)
    sessions = config.data_dir / "agent_sessions"
    sessions.mkdir()
    (sessions / "scheduler-autonomous-execution-failed-intraday-2026-10-21.jsonl").write_text(
        json.dumps({"role": "tool", "name": "analyze_portfolio", "content": "{}"}) + "\n"
        + json.dumps({"role": "tool", "name": "place_paper_trade", "content": json.dumps({
            "error_type": "cancelled_before_dispatch", "execution_started": False,
        })}) + "\n")
    (sessions / "scheduler-autonomous-2026-10-21.jsonl").write_text(
        json.dumps({"role": "tool", "name": "get_bars", "content": "{}"}) + "\n")
    facts = ops._review_execution_context(StepContext(config=config, date=date(2026, 10, 21), run_id="current-review"), days=1)
    assert facts["observed_tool_receipts"] == 1
    assert facts["tool_receipts_by_job"] == {"autonomous_trading": 1}
    assert facts["runs_with_receipt_trace"] == 1 and facts["runs_without_receipt_trace"] == 1
    rows = {row["run_id"]: row for row in facts["recent_runs"]}
    assert rows["failed-intraday"]["observed_tool_receipts"] == 1
    assert rows["local-next-day"]["observed_tool_receipts"] is None


def test_corrupt_receipt_trace_is_unknown_and_is_not_rewritten(tmp_path):
    config = config_with_runs(tmp_path)
    path = config.data_dir / "agent_sessions/scheduler-autonomous-failed-intraday-2026-10-21.jsonl"
    path.parent.mkdir()
    path.write_text("invalid json")
    facts = ops._review_execution_context(StepContext(config=config, date=date(2026, 10, 21), run_id="current-review"), days=1)
    assert facts["runs_with_receipt_trace"] == 0 and path.read_text() == "invalid json"


@pytest.mark.parametrize("operation,days", [(ops.agent_daily_journal, 1), (ops.agent_strategy_review, 7),
                                         (ops.agent_eod_reflection, 1)])
def test_review_consumer_receives_actual_failures_not_a_zero_trade_quality_claim(tmp_path, monkeypatch, operation, days):
    config = config_with_runs(tmp_path)
    captured = []

    async def run(ctx, prompt, job, **kwargs):
        captured.append(prompt)
        return StepOutput(message="review")

    monkeypatch.setattr(ops, "run_agent_step", run)
    ctx = StepContext(config=config, date=date(2026, 10, 21), run_id="current-review")
    asyncio.run(operation(ctx))
    assert "failed-intraday" in captured[0] and "timed_out" in captured[0]
    assert "零成交不能证明" in captured[0]
    assert "recent_runs 仅是截取的最近明细" in captured[0]
    assert "不等于已提交、已接受的止损委托" in captured[0]
    assert "连续天数须逐日核对" in captured[0]
    assert "输入与输出预留相加" in captured[0] and "待验证假设" in captured[0]
    assert json.loads(json.dumps(ops._review_execution_context(ctx, days=days)))["available"]


def test_execution_context_keeps_trigger_and_failure_reason_even_outside_recent_details(tmp_path):
    config = config_with_runs(tmp_path)
    store = SqliteRunStore(config.data_dir / "scheduler.db")
    with store._conn() as connection:
        connection.execute("UPDATE job_runs SET trigger='scheduler',error='context exceeds 131072 tokens' "
                           "WHERE id='local-next-day'")
        connection.execute("UPDATE job_runs SET trigger='cli',error='deadline reached' WHERE id='failed-intraday'")
    facts = ops._review_execution_context(StepContext(config=config, date=date(2026, 10, 21), run_id="current-review"), days=1)
    assert facts["by_trigger"] == {"scheduler": {"failed": 1}, "cli": {"timed_out": 1}}
    rows = {row["run_id"]: row for row in facts["recent_runs"]}
    assert rows["local-next-day"]["trigger"] == "scheduler"
    assert rows["local-next-day"]["error"] == "context exceeds 131072 tokens"


@pytest.mark.parametrize("operation", [ops.agent_close_analysis, ops.agent_eod_reflection,
                                      ops.agent_daily_journal, ops.agent_strategy_review, ops.agent_premarket_briefing])
def test_review_steps_expose_fact_reads_without_trading_or_memory_mutations(tmp_path, monkeypatch, operation):
    seen = []

    async def run(ctx, prompt, job, **kwargs):
        seen.append(kwargs["tool_whitelist"])
        return StepOutput(message="review")

    monkeypatch.setattr(ops, "run_agent_step", run)
    monkeypatch.setattr("trade_compass_agent.runtime.tools.portfolio.is_historical_journal", lambda *_: False)
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    asyncio.run(operation(StepContext(config=config, date=date(2026, 10, 21))))
    assert "get_bars" in seen[0]
    assert {"analyze_portfolio", "search_decisions", "get_risk_status"} <= seen[0]
    assert not seen[0] & {"place_paper_trade", "batch_paper_trades", "write_memory", "memory_write", "emit_signal"}


def test_historical_journal_portfolio_stops_at_local_report_day(tmp_path, monkeypatch):
    from datetime import datetime
    from trade_compass_agent.domain import AccountKind, PaperTrade
    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.runtime.market_stack import MarketStack
    from trade_compass_agent.runtime.tools import portfolio as tools

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    day = date(2026, 11, 23)
    portfolio = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    for trade_id, symbol, side, stamp in (
        ("original", "000001", "buy", "2026-11-22T16:00:00+00:00"),
        ("future-exit", "000001", "sell", "2026-11-23T16:00:00+00:00"),
        ("future-open", "000002", "buy", "2026-11-23T16:01:00+00:00"),
    ):
        portfolio.record(PaperTrade(symbol=symbol, account=AccountKind.SHORT_STOCK, side=side,
                                    quantity=100, price=10, timestamp=datetime.fromisoformat(stamp),
                                    reason=trade_id, trade_id=trade_id))

    def forbidden(*args, **kwargs):
        pytest.fail("历史账本回放不应读取当前行情或资金")

    monkeypatch.setattr(JsonPaperPortfolio, "positions_with_market_prices", forbidden)
    monkeypatch.setattr(tools, "account_balances", forbidden)
    stack = MarketStack.from_config(config)
    for ledger_only in (True, False):
        with tools.journal_ledger_read(day, ledger_only=ledger_only):
            receipt = json.loads(tools.tool_analyze_portfolio(stack))
        assert receipt["day_trade_count"] == receipt["total_trade_count"] == 1
        assert [row["trade_id"] for row in receipt["recent_trades"]] == ["original"]
        assert receipt["recent_closed_trades"] == []
        assert [(row["symbol"], row["quantity"], row["price_is_fresh"]) for row in receipt["positions"]] == [
            ("000001", 100, False),
        ]
        assert "total_available_cash" not in receipt and "account_balances" not in receipt
    assert len(JsonPaperPortfolio(portfolio.path).trades) == 3


def test_journal_publishes_owned_execution_rows_and_scoped_reentry(tmp_path, monkeypatch):
    from trade_compass_agent.config import AgentConfig, LLMConfig
    from trade_compass_agent.domain import AccountKind, PaperTrade
    from trade_compass_agent.llm.providers import ChatCompletion
    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.runtime import loop
    from trade_compass_agent.runtime.session import SessionStore

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="lmstudio", model="qwen3.8-27b"),
                       agent=AgentConfig(learning_enabled=False, llm_session_titles=False))
    ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    for stamp, account, side, amount, trade_id in (
        ("2026-11-19T09:45", AccountKind.SHORT_STOCK, "buy", 10, "original"),
        ("2026-11-20T09:45", AccountKind.SHORT_STOCK, "sell", 11, "closed"),
        ("2026-11-23T09:35", AccountKind.ETF_ROTATION, "buy", 20, "other-account"),
        ("2026-11-23T09:45", AccountKind.SHORT_STOCK, "buy", 20, "new"),
        ("2026-11-24T09:45", AccountKind.SHORT_STOCK, "sell", 22, "after-cutoff"),
    ):
        ledger.record(PaperTrade(symbol="000001", account=account, side=side, price=amount, quantity=100,
                                 reason="fixture", trade_id=trade_id, timestamp=datetime.fromisoformat(stamp)))
    for i in range(21):
        ledger.record(PaperTrade(symbol="000002", account=AccountKind.SHORT_STOCK, side="buy", price=10,
                                 quantity=100, reason="fixture", trade_id=f"same-day-{i}",
                                 timestamp=datetime(2026, 11, 23, 11, i)))
    ledger_before = ledger.path.read_bytes()
    analysis = "应分别衡量原仓退出和新仓入场的规则。"

    def complete(messages, **kwargs):
        if messages[0].content.startswith("只核对盘后日记"):
            return ChatCompletion(content=journal_review_response(payload=json.loads(messages[-1].content)))
        return ChatCompletion(content=f"## 持仓与复盘\n{analysis}\n\n## 教训与待核实\n择时依据仍待核实。")

    monkeypatch.setattr(loop, "create_chat_client", lambda _: SimpleNamespace(
        name="lmstudio", model="qwen3.8-27b", stream_complete=complete,
    ))
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    day = date(2026, 11, 23)
    observations = [{"symbol": "000001", "account": "short_stock", "status": "closed", "observed_on": "2026-11-21"}]
    output = asyncio.run(ops.agent_daily_journal(StepContext(
        config=config, date=day, run_id="ledger-lines", upstream={
            "reflection": StepOutput("原仓状态已核对", {"position_observations": observations}),
        },
    ))).data

    body = output["analysis"]
    assert "本地账本记录当日成交 23 笔" in body
    lines = [line for line in body.splitlines() if "成交编号" in line]
    assert sum("成交编号 same-day-" in line for line in lines) == 21
    assert "2026-11-20 · 000001（短线股票）· 原仓平仓 100 股，成交价 11" in body
    assert any("成交编号 new，" in line and "对应原仓平仓编号 closed" in line for line in lines)
    assert "2026-11-23 · 000001（ETF 轮动）· 买入 100 股，成交价 20" in body
    assert next(line for line in lines if "成交编号 other-account" in line).endswith("成交编号 other-account。")
    assert "after-cutoff" not in body and "2026-11-21 核验时原仓已平仓" in body
    assert "现价未核实，市值未核实，浮动盈亏未核实" in body
    assert "持仓合计市值" not in body
    assert analysis in body and "模拟委托：未核实" in body and "止损调整：未核实" in body
    assert output["verification"]["report"] == "complete"
    stored = SessionStore(config.data_dir / "agent_sessions").load(output["session_id"])
    artifact = json.loads((config.data_dir / "report_artifacts" / f"{output['verification']['artifact_id']}.json").read_text())
    assert stored.messages[-1].content == artifact["published_text"] == body
    assert "same-day-" not in artifact["composition_input"]["draft"]
    assert ledger.path.read_bytes() == ledger_before


def test_journal_reports_a_known_fill_count_with_missing_execution_details():
    from trade_compass_agent.ops.journal_actions import render_journal_body

    day = "2026-11-24"
    receipt = {"ledger_available": True, "ledger_date": day, "day_trade_count": 1}
    body, findings, _ = render_journal_body(
        "## 持仓与复盘\n已保存的决策仍需回顾。\n\n## 教训与待核实\n择时依据未核实。",
        [("analyze_portfolio", json.dumps(receipt))], day, timezone="Asia/Shanghai", actions={}, reflections={},
        review_call=lambda _, payload, __: journal_review_response(payload=json.loads(payload)),
    )
    assert "当日成交 1 笔" in body and "当日成交明细未核实" in body
    assert "成交编号" not in body
    assert [finding.code for finding in findings] == ["journal_trade_details_unconfirmed"]


@pytest.mark.parametrize(("claim", "fields", "supported"), [
    ("今日无成交。", {"kind": "fills", "count": 0}, True),
    ("今日成交两笔。", {"kind": "fills", "count": 2}, False),
    ("今日无委托。", {"kind": "orders", "count": 0}, False),
    ("600001 今天卖出委托被拒。", {"kind": "orders", "symbol": "600001", "side": "sell", "outcome": "rejected"}, True),
    ("600001 今天的卖出已成交。", {"kind": "orders", "symbol": "600001", "side": "sell", "outcome": "executed"}, False),
    ("600001 止损由 8 元调至 9 元。", {"kind": "stop_loss_adjustments", "symbol": "600001",
                                     "previous_stop": 8, "new_stop": 9}, True),
    ("600001 止损由 8 元调至 10 元。", {"kind": "stop_loss_adjustments", "symbol": "600001",
                                      "previous_stop": 8, "new_stop": 10}, False),
])
def test_journal_program_verifies_extracted_activity(claim, fields, supported):
    from trade_compass_agent.ops.journal_actions import render_journal_body

    day = "2026-11-24"
    receipt = {"ledger_available": True, "ledger_date": day, "day_trade_count": 0}
    actions = {
        "orders": [{"symbol": "600001", "side": "sell", "outcome": "rejected", "account": "short_stock"}],
        "stop_loss_adjustments": [{"symbol": "600001", "previous_stop": 8, "new_stop": 9}],
    }

    def review(_, user, __):
        data = json.loads(user)
        return journal_review_response({"quote": claim, **fields}, payload=data)

    body, findings, _ = render_journal_body(
        f"## 持仓与复盘\n{claim}\n\n## 教训与待核实\n保留原始回执。",
        [("analyze_portfolio", json.dumps(receipt))],
        day, timezone="Asia/Shanghai", actions=actions, reflections={}, review_call=review,
    )
    assert (claim in body) is supported
    assert [finding.code for finding in findings] == ([] if supported else ["journal_activity_unsupported"])


def test_reentry_trading_interval_uses_session_dates(monkeypatch):
    from trade_compass_agent.ops.journal_actions import _reentry_days

    monkeypatch.setattr("trade_compass_agent.ops.trading_calendar.is_trading_day", lambda day: day.weekday() < 5)
    assert _reentry_days({"sold_on": "2026-11-20", "bought_on": "2026-11-23"}, "trading") == 1
    assert _reentry_days({"sold_on": "2026-11-21", "bought_on": "2026-11-23"}, "trading") is None
    assert _reentry_days({"sold_on": "2026-11-20", "bought_on": "2026-11-23"}, "calendar") == 3


def test_journal_retains_ledger_when_reviewer_skips_a_sentence():
    from trade_compass_agent.ops.journal_actions import render_journal_body

    day = "2026-11-24"
    draft = "## 持仓与复盘\n原仓已平。各账户全天无操作。\n\n## 教训与待核实\n核对原始回执。"
    ledger = {"ledger_available": True, "ledger_date": day, "day_trade_count": 0}

    def review(_, user, __):
        payload = json.loads(user)
        response = json.loads(journal_review_response(payload=payload))
        if "sentences" in payload and "numeric_sections" not in payload:
            response["review"].pop()
        return json.dumps(response)

    body, findings, issues = render_journal_body(
        draft, [("analyze_portfolio", json.dumps(ledger))], day, timezone="Asia/Shanghai",
        actions={}, reflections={}, review_call=review,
    )
    assert "本地账本记录当日无成交" in body
    assert "各账户全天无操作" not in body
    assert [finding.code for finding in findings] == ["journal_activity_review_unavailable"]
    assert issues is None


@pytest.mark.parametrize(("lessons", "claims", "unsupported"), [
    (["待核实：新仓策略依据；止损参数。"], [[]], False),
    (["待核实：重新建仓时是否经过技术面确认；两笔持仓的止损阈值是否已设定并纳入监控。"],
     [[{"kind": "overall_activity"}]], False),
    (["待核实：新仓策略依据；各账户全天无操作。"], [[{"kind": "overall_activity"}]], True),
    (["待核实：新仓策略依据；止损参数。", "各账户全天无操作。"], [[], [{"kind": "overall_activity"}]], True),
    (["待核实：新仓策略依据；今日无成交。"], [[{"kind": "fills", "count": 0}]], False),
])
def test_journal_reviews_activity_without_discarding_a_list_of_missing_evidence(lessons, claims, unsupported):
    from trade_compass_agent.ops.journal_actions import render_journal_body

    day = "2026-11-24"
    draft = "## 持仓与复盘\n原仓已平。\n\n## 教训与待核实\n" + "".join(lessons)
    ledger = {"ledger_available": True, "ledger_date": day, "day_trade_count": 0}

    def review(_, user, __):
        payload = json.loads(user)
        if "overall_activity_sentences" in payload:
            assert payload["overall_activity_sentences"] == {"review": [], "lessons": [lessons[-1]]}
            return json.dumps({"review": [], "lessons": [unsupported]})
        if "sentences" in payload and "numeric_sections" not in payload:
            assert payload["sentences"]["lessons"] == lessons
            return json.dumps({"review": [[]], "lessons": claims})
        return journal_review_response(payload=payload)

    body, findings, issues = render_journal_body(
        draft, [("analyze_portfolio", json.dumps(ledger))], day, timezone="Asia/Shanghai",
        actions={}, reflections={}, review_call=review,
    )
    assert "原仓已平" in body and "本地账本记录当日无成交" in body
    assert ("".join(lessons) in body) is (not unsupported)
    if unsupported:
        assert "各账户全天无操作" not in body
        assert issues["activity"]["lessons"]["quote"] == lessons[-1]
    else:
        assert issues["activity"]["lessons"] is None
    assert [finding.code for finding in findings] == (["journal_activity_unsupported"] if unsupported else [])


def test_journal_writer_subdeadline_reuses_saved_receipts(tmp_path, monkeypatch):
    import time

    from trade_compass_agent.config import AgentConfig, LLMConfig
    from trade_compass_agent.llm.providers import (
        ChatCompletion, LLMExecutionCancelled, _request_deadline, llm_request_deadline,
    )
    from trade_compass_agent.runtime import loop
    from trade_compass_agent.runtime.tools.registry import ToolRegistry

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="lmstudio", model="qwen3.8-27b"),
                       agent=AgentConfig(max_tool_rounds=2, llm_session_titles=False))
    day = "2026-11-24"
    reads = []
    attempts = []
    elapsed = [0]
    position = {"symbol": "000001", "account": "short_stock", "quantity": 100,
                "avg_cost": 10, "price_is_fresh": False}

    def execute(_, name, args):
        assert name == "analyze_portfolio"
        reads.append(name)
        result = {"positions": [position]}
        if len(reads) == 1:
            result.update(ledger_available=True, ledger_date=day, day_trade_count=0)
        return json.dumps(result)

    def complete(messages, **kwargs):
        if messages[0].content.startswith("只核对盘后日记"):
            return ChatCompletion(content=journal_review_response(payload=json.loads(messages[-1].content)))
        attempts.append(_request_deadline.get())
        if len(attempts) == 1:
            elapsed[0] = 121
            raise LLMExecutionCancelled("Journal writer subdeadline")
        assert kwargs["tools"] is None and messages[-1].name == "journal_final_sources"
        sources = json.loads(messages[-1].content)
        assert len(sources["receipts"]) == 2
        assert "正文只解释这些反思的意义与限制" in sources["instruction"]
        assert "正文不要重复成交日期、价格、股数或成交编号" in sources["instruction"]
        return ChatCompletion(content=json.dumps({
            "review": "000001 持仓 100 股，当前行情未核实。",
            "lessons": "待核实：有效报价。",
        }, ensure_ascii=False))

    monkeypatch.setattr(loop, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + elapsed[0]))
    monkeypatch.setattr(loop, "create_chat_client", lambda _: SimpleNamespace(
        name="lmstudio", model="qwen3.8-27b", stream_complete=complete,
    ))
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    monkeypatch.setattr(loop.AgentLoop, "_maybe_background_review", lambda *a, **k: None)
    monkeypatch.setattr(ToolRegistry, "execute", execute)
    with llm_request_deadline(time.monotonic() + 240):
        output = asyncio.run(ops.agent_daily_journal(StepContext(
            config=config, date=date.fromisoformat(day), run_id="writer-subdeadline",
        )))
    assert reads == ["analyze_portfolio", "analyze_portfolio"]
    assert len(attempts) == 2 and attempts[0] < attempts[1]
    assert "本地账本记录当日无成交" in output.data["analysis"]
    assert "000001 持仓 100 股，当前行情未核实" in output.data["analysis"]


@pytest.mark.parametrize("mode", ["correct", "wrong_date", "wrong_price", "wrong_account", "wrong_identity_extraction",
                                 "omitted", "correct_unitless", "wrong_unitless",
                                 "correct_id", "wrong_id", "wrong_quantity", "correct_gap", "wrong_gap",
                                 "correct_comparison", "wrong_comparison", "correct_generic_open", "wrong_generic_open"])
def test_journal_checks_plain_close_and_reentry_fact_claims(tmp_path, mode):
    from trade_compass_agent.domain import AccountKind, PaperTrade
    from trade_compass_agent.ops.journal_actions import render_journal_body
    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.runtime.market_stack import MarketStack
    from trade_compass_agent.runtime.tools.portfolio import journal_ledger_read, tool_analyze_portfolio

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    for symbol, account, side, timestamp, price, trade_id in [
        ("000001", AccountKind.SHORT_STOCK, "buy", "2026-11-20", 10, "old"),
        ("000001", AccountKind.SHORT_STOCK, "sell", "2026-11-21", 11, "exit"),
        ("000001", AccountKind.SHORT_STOCK, "buy", "2026-11-23", 20, "new"),
        ("000002", AccountKind.SHORT_STOCK, "buy", "2026-11-20", 10, "other-old"),
        ("000002", AccountKind.SHORT_STOCK, "sell", "2026-11-22", 19, "other-exit"),
        ("000002", AccountKind.SHORT_STOCK, "buy", "2026-11-24", 21, "other-new"),
    ]:
        ledger.record(PaperTrade(symbol=symbol, account=account, side=side, quantity=100,
                                 price=price, timestamp=datetime.fromisoformat(timestamp),
                                 reason="fixture", trade_id=trade_id))
    day = "2026-11-24"
    close_day = "2026-11-22" if mode in ("wrong_date", "wrong_identity_extraction", "omitted") else "2026-11-21"
    sell_price = 19 if mode in ("wrong_price", "wrong_identity_extraction", "omitted", "wrong_unitless") else 11
    label = "ETF 轮动" if mode == "wrong_account" else "短线股票"
    price_text = f"{sell_price}.0" if mode.endswith("unitless") else f"{sell_price} 元"
    old = f"{label} 000001 在 {close_day} 以 {price_text} 平仓"
    if mode.endswith("_comparison"):
        sale = 99 if mode == "wrong_comparison" else 11
        old = f"000001 原仓以 10.0 元成本、{sale}.0 元卖出获利后"
    standalone = mode in {"correct_id", "wrong_id", "wrong_quantity"}
    separator, new = "，", "在 2026-11-23 按 20 元另开新仓"
    if standalone:
        quantity = 200 if mode == "wrong_quantity" else 100
        trade_id = "missing-id" if mode == "wrong_id" else "new"
        separator, new = "。", f"随后 2026-11-23 以 20.0 元重新建仓 {quantity} 股（trade_id: {trade_id}）"
    if mode.endswith("_gap"):
        interval = "次日" if mode == "wrong_gap" else "两天后"
        separator, new = "", f"后{interval}即以 20.0 元重新建仓"
    if mode.endswith("_generic_open"):
        price = 21 if mode == "wrong_generic_open" else 20
        separator, new = "。", f"000001 新仓 2026-11-23 以 {price}.0 元建仓"
    draft = (f"## 持仓与复盘\n{old}{separator}{new}。\n\n## 教训与待核实\n"
             "分别核算原仓和新仓。000001在11.00元平仓后以20.00元重新建仓。")
    with journal_ledger_read(date.fromisoformat(day)):
        receipt = tool_analyze_portfolio(MarketStack.from_config(config))
    claims = [
        {"section": "review", "quote": old, "symbol": "000002" if mode == "wrong_identity_extraction" else "000001", "action": "close",
         "date": close_day, "price": sell_price,
         "account": "etf_rotation" if mode == "wrong_account" else "short_stock"},
        {"section": "review", "quote": new, "symbol": "000001", "action": "reentry",
         "date": "2026-11-23", "price": 20},
    ]
    if mode.endswith("unitless"):
        del claims[0]["price"]
    if standalone or mode.endswith(("_gap", "_generic_open")):
        claims.pop()  # The model may omit a literal claim whose ledger ID is visible.

    def review(_system, message, _schema):
        payload = json.loads(message)
        if "numeric_sections" in payload and not mode.endswith("_comparison"):
            assert any(close_day in quote and price_text in quote
                       for quote in payload["covered_trade_fragments"]["review"])
        return journal_review_response(payload=payload, numbers={
            "trade_facts": [] if mode == "omitted" or mode.endswith("_comparison") else claims
        })

    body, findings, _ = render_journal_body(
        draft, [("analyze_portfolio", receipt)], day, timezone=config.scheduler.timezone,
        actions={}, reflections={}, review_call=review,
    )
    assert "000001在11.00元平仓后以20.00元重新建仓" in body
    supported = mode in {"correct", "correct_unitless", "correct_id", "correct_gap", "correct_comparison", "correct_generic_open"}
    assert (old in body and new in body) is supported
    assert [finding.code for finding in findings] == (
        [] if supported else ["journal_trade_interval_unsupported" if mode == "wrong_gap" else "journal_trade_fact_unsupported"]
    )


@pytest.mark.parametrize("exit_date", ["2026-11-21", "2026-11-22"])
def test_journal_extracts_complete_trades_when_dates_follow_the_price(exit_date):
    from trade_compass_agent.ops.journal_actions import render_journal_body

    day = "2026-11-24"
    entry = "原仓成本 10.0（2026-11-20 买入）"
    exit = f"原仓卖出价 11.0（{exit_date} 卖出）"
    review = f"历史成交（short_stock）：000001 {entry}、{exit}。"
    receipt = {
        "ledger_available": True, "ledger_date": day, "day_trade_count": 0,
        "journal_trade_facts": [
            {"symbol": "000001", "account": "short_stock", "side": "buy", "role": "buy",
             "date": "2026-11-20", "price": 10.0, "trade_id": "old-a"},
            {"symbol": "000001", "account": "short_stock", "side": "sell", "role": "close",
             "date": "2026-11-21", "price": 11.0, "trade_id": "close-a"},
        ],
    }

    def extract(_system, message, _schema):
        payload = json.loads(message)
        claims = []
        if "numeric_sections" in payload:
            assert payload["numeric_sections"]["review"] == review
            assert payload["covered_trade_fragments"]["review"] == []
            claims = [
                {"section": "review", "quote": quote, "symbol": "000001", "account": "short_stock",
                 "action": side, "date": stamp, "price": price}
                for quote, side, stamp, price in ((entry, "buy", "2026-11-20", 10), (exit, "sell", exit_date, 11))
            ]
        return journal_review_response(payload=payload, numbers={"trade_facts": claims})

    body, findings, _ = render_journal_body(
        f"## 持仓与复盘\n{review}\n\n## 教训与待核实\n交易判断仍待复盘。",
        [("analyze_portfolio", json.dumps(receipt))], day, timezone="Asia/Shanghai",
        actions={}, reflections={}, review_call=extract,
    )
    correct = exit_date == "2026-11-21"
    assert (review in body) is correct
    assert "本地账本记录当日无成交" in body and "交易判断仍待复盘" in body
    assert [finding.code for finding in findings] == ([] if correct else ["journal_trade_fact_unsupported"])


@pytest.mark.parametrize(("statement", "asserted_on", "observed_on", "supported"), [
    ("已保存反思显示 000001 在 2026-11-23 核验时原仓已平仓。", "2026-11-23", "2026-11-23", True),
    ("000001 原仓已于 2026-11-23 核验时确认平仓。", "2026-11-23", "2026-11-23", True),
    ("000001 2026-11-23 复核时确认原仓已经清仓。", "2026-11-23", "2026-11-23", True),
    ("000001 原仓已于 2026-11-23 核验时确认平仓。", "2026-11-23", "2026-11-22", False),
    ("000001 原仓已于 2026-11-23 核验时确认平仓。", "2026-11-23", None, False),
    ("000001 在 2026-11-23 已平仓。", "2026-11-23", "2026-11-23", False),
    ("000001 原仓已于 2026-11-23 核验时平仓。", "2026-11-23", "2026-11-23", False),
    ("000001 在 2026-11-23 核验时以11元卖出平仓。", "2026-11-23", "2026-11-23", False),
    ("000001 在 2026-11-21 以11元卖出平仓。", "2026-11-21", "2026-11-23", True),
])
@pytest.mark.parametrize("model_extracts", [True, False])
def test_journal_checks_observed_close_and_execution_dates_against_their_own_records(
    statement, asserted_on, observed_on, supported, model_extracts,
):
    from trade_compass_agent.ops.journal_actions import render_journal_body

    day = "2026-11-24"
    receipt = {"ledger_available": True, "ledger_date": day, "day_trade_count": 0,
               "journal_trade_facts": [{"symbol": "000001", "account": "short_stock", "side": "sell",
                                        "role": "close", "date": "2026-11-21", "trade_id": "real-close", "price": 11}]}
    observations = ([{"symbol": "000001", "account": "short_stock", "status": "closed", "observed_on": observed_on}]
                    if observed_on else [])

    def review(_system, message, _schema):
        # Explicit observation wording has its own source even when the model extracts it as an execution.
        claims = [{"section": "review", "quote": statement, "symbol": "000001", "action": "close",
                   "date": asserted_on}]
        return journal_review_response(payload=json.loads(message), numbers={"trade_facts": claims if model_extracts else []})

    body, findings, _ = render_journal_body(
        f"## 持仓与复盘\n{statement}\n\n## 教训与待核实\n分开核对观察日和成交日。",
        [("analyze_portfolio", json.dumps(receipt))], day, timezone="Asia/Shanghai", actions={},
        reflections={"position_observations": observations}, review_call=review,
    )
    assert (statement in body) is supported
    assert [finding.code for finding in findings] == ([] if supported else ["journal_trade_fact_unsupported"])


@pytest.mark.parametrize(("claim", "scope", "total", "shown", "count", "supported"), [
    ("当日无新增成交（day_trade_count=0）[analyze_portfolio]。", {"account": "short_stock"}, 0, 0, 0, True),
    ("当日无新增成交（day_trade_count=0）[analyze_portfolio]。", {"account": "short_stock"}, 2, 2, 0, False),
    ("当日无新增成交（day_trade_count=0）[analyze_portfolio]。", {"account": "short_stock"}, None, 0, 0, False),
    ("短线股票今日没有成交。", {"account": "short_stock"}, 2, 2, 0, True),
    ("短线股票今日没有成交。", {"account": "short_stock"}, 2, 1, 0, False),
    ("中线 000001 今日买入一笔。", {"account": "mid_term", "symbol": "000001", "side": "buy"}, 2, 2, 1, True),
    ("000001 今日买入一笔。", {"account": "mid_term", "symbol": "000001", "side": "buy"}, 2, 2, 1, True),
    ("今日买入一笔。", {"account": "mid_term", "symbol": "000001", "side": "buy"}, 2, 2, 1, False),
    ("未知账户今日没有成交。", {"account": "unknown"}, 0, 0, 0, False),
])
def test_journal_verifies_scoped_fill_counts_only_from_complete_day(claim, scope, total, shown, count, supported):
    from trade_compass_agent.ops.journal_actions import render_journal_body

    day = "2026-11-24"
    fills = [
        {"symbol": symbol, "account": "mid_term", "side": "buy",
         "timestamp": day + "T10:00:00", "trade_id": "fill-" + symbol}
        for symbol in ("000001", "000002")
    ]
    receipt = {"ledger_available": total is not None, "ledger_date": day,
               "day_trade_count": total, "recent_trades": fills[:shown]}

    def review(_system, message, _schema):
        return journal_review_response({"kind": "fills", "quote": claim, "count": count, **scope},
                                       payload=json.loads(message))

    body, findings, _ = render_journal_body(
        f"## 持仓与复盘\n{claim}\n\n## 教训与待核实\n各账户标记范围。",
        [("analyze_portfolio", json.dumps(receipt))], day, timezone="Asia/Shanghai",
        actions={}, reflections={}, review_call=review,
    )
    assert (claim in body) is supported
    assert ("journal_activity_unsupported" in {finding.code for finding in findings}) is not supported


def test_ledger_only_journal_rejects_placeholder_pnl_even_without_model_extraction():
    from trade_compass_agent.ops.journal_actions import render_journal_body

    day = "2026-11-24"
    receipt = {"ledger_available": True, "ledger_date": day, "day_trade_count": 0,
               "positions": [{"symbol": "000001", "price_is_fresh": False, "avg_cost": 20},
                             {"symbol": "000002", "price_is_fresh": True, "unrealized_pnl": 40}]}
    valid = "000001 持仓成本 20 元，实时行情和浮动盈亏未核实。000002 最新价 10.4 元，浮盈 40 元。"
    placeholder = "000001 未获取实时行情，浮盈亏金额暂记为 0.0 元。"

    def review(_system, message, _schema):
        return journal_review_response(payload=json.loads(message))

    for statement, expected in ((valid, True), (placeholder, False)):
        body, findings, _ = render_journal_body(
            f"## 持仓与复盘\n{statement}\n\n## 教训与待核实\n复核时保留来源。",
            [("analyze_portfolio", json.dumps(receipt))], day, timezone="Asia/Shanghai",
            actions={}, reflections={}, review_call=review,
        )
        assert (statement in body) is expected
        assert [finding.code for finding in findings] == ([] if expected else ["journal_position_pnl_unsupported"])


@pytest.mark.parametrize(("stated", "quantity"), [
    ("一千两百", 1200), ("一千三百", 1300), ("1200", 1200), ("1300", 1300),
    ("1,200", 1200), ("1,300", 1300), ("1，200", 1200), ("1，300", 1300),
])
@pytest.mark.parametrize("model_extracts", [True, False])
@pytest.mark.parametrize("with_price", [True, False])
def test_journal_verifies_quantities_regardless_of_notation(stated, quantity, model_extracts, with_price):
    from trade_compass_agent.ops.journal_actions import render_journal_body

    day = "2026-11-24"
    claim = f"000001{' 11月21日以11元' if with_price else ''}卖出{stated}股。"
    receipt = {"ledger_available": True, "ledger_date": day, "day_trade_count": 0,
               "journal_trade_facts": [{"symbol": "000001", "account": "short_stock", "side": "sell",
                                        "role": "sell", "date": "2026-11-21", "trade_id": "actual",
                                        "quantity": 1200, "price": 11}]}

    def review(_system, message, _schema):
        claims = [{"section": "review", "quote": claim, "symbol": "000001", "action": "sell", "quantity": quantity}]
        return journal_review_response(payload=json.loads(message), numbers={"trade_facts": claims if model_extracts else []})

    body, findings, _ = render_journal_body(
        f"## 持仓与复盘\n{claim}\n\n## 教训与待核实\n核对原始回执。",
        [("analyze_portfolio", json.dumps(receipt))], day, timezone="Asia/Shanghai",
        actions={}, reflections={}, review_call=review,
    )
    publish = quantity == 1200
    assert (claim in body) is publish
    assert [finding.code for finding in findings] == ([] if publish else ["journal_trade_fact_unsupported"])


@pytest.mark.parametrize(("qualifier", "extracted_account", "published"), [
    ("短线股票 ", None, True),
    ("中线 ", "mid_term", True),
    ("ETF 轮动 ", None, False),
    ("短线股票 ", "mid_term", False),
    ("", "short_stock", False),
])
def test_journal_uses_named_account_to_verify_an_otherwise_identical_fill(qualifier, extracted_account, published):
    from trade_compass_agent.ops.journal_actions import render_journal_body

    day = "2026-11-24"
    claim = qualifier + "000001 11月21日以11元买入1,200股。"
    receipt = {"ledger_available": True, "ledger_date": day, "day_trade_count": 0, "journal_trade_facts": [
        {"symbol": "000001", "account": account, "side": "buy", "role": "buy", "quantity": 1200, "price": 11,
         "date": "2026-11-21", "trade_id": account + "-entry"} for account in ("short_stock", "mid_term")
    ]}

    def review(_system, message, _schema):
        claims = [{"section": "review", "symbol": "000001", "account": extracted_account, "action": "buy",
                   "date": "2026-11-21", "price": 11, "quantity": 1200, "quote": claim}] if extracted_account else []
        return journal_review_response(payload=json.loads(message), numbers={"trade_facts": claims})

    body, findings, _ = render_journal_body(
        f"## 持仓与复盘\n{claim}\n\n## 教训与待核实\n按账户核对原始成交。",
        [("analyze_portfolio", json.dumps(receipt))], day, timezone="Asia/Shanghai", actions={},
        reflections={}, review_call=review,
    )
    assert (claim in body) is published
    assert [finding.code for finding in findings] == ([] if published else ["journal_trade_fact_unsupported"])
