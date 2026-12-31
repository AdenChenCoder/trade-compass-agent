import asyncio
from dataclasses import replace
from datetime import date, datetime
import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from trade_compass_agent.config import AgentConfig, AppConfig
from trade_compass_agent.domain import AccountKind, PaperTrade
from trade_compass_agent.llm.providers import ChatCompletion
from trade_compass_agent.ops.job_definition import DeliveryConfig, JobDefinition
from trade_compass_agent.ops.job_executor import JobExecutor
from trade_compass_agent.ops.review_correction import correct_review, generate_review_correction, save_review_correction
from trade_compass_agent.ops.run_store import SqliteRunStore
from trade_compass_agent.portfolio import JsonPaperPortfolio
from trade_compass_agent.runtime.review_period import TOOL, ReviewPeriod
from trade_compass_agent.runtime.workflows import engine


def _config(tmp_path):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       agent=AgentConfig(learning_enabled=False, llm_session_titles=False, max_tool_rounds=3))
    return replace(config, scheduler=replace(config.scheduler, enabled=False),
                   mobile=replace(config.mobile, enabled=False))


def _ledger(config, *, with_sale=False):
    portfolio = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl", costs=config.trading_costs)
    rows = [
        ("2026-11-13T13:00", "001282", "buy", 18.29),
        ("2026-11-16T14:00", "001282", "sell", 17.54),
        ("2026-11-20T10:00", "601598", "buy", 7.42),
        ("2026-11-23T02:00+00:00", "601598", "sell", 7.13),
        ("2026-11-23T11:00", "603236", "buy", 78.52),
        ("2026-11-25T11:00", "603236", "sell", 79.79),
        ("2026-11-26T11:00", "002042", "buy", 3.99),
    ]
    if with_sale:
        rows.append(("2026-12-01T11:00", "002042", "sell", 4.32))
    for i, (stamp, symbol, side, price) in enumerate(rows, 1):
        portfolio.record(PaperTrade(symbol=symbol, account=AccountKind.SHORT_STOCK, side=side,
                                   quantity=100, price=price, timestamp=datetime.fromisoformat(stamp),
                                   reason="observed", trade_id=f"trade-{i}"))
    return portfolio


def _isolate_workflow(monkeypatch, config):
    """Freeze unrelated market and writing stages; run the real review and API."""
    normal_step = engine._run_step

    def run_step(step, *args, **kwargs):
        if step.primary_output:
            return normal_step(step, *args, **kwargs)
        return engine.WorkflowStepResult(step.id, step.type, step.uses, output={"message": "frozen", "data": {}})

    monkeypatch.setattr(engine, "_run_step", run_step)
    monkeypatch.setattr("trade_compass_agent.web.api.load_app_config", lambda: config)
    monkeypatch.setattr("trade_compass_agent.web.app.load_app_config", lambda: config)
    monkeypatch.setattr("trade_compass_agent.ops.delivery.DeliveryRouter.deliver", lambda *_: None)


def _run(config, workflow, day):
    jobs = {"eod_review": "eod_review", "weekend_review": "weekly"}
    job = JobDefinition(jobs[workflow], workflow, "", "daily 15:30", workflow_id=workflow,
                        trading_day_only=False, timeout_seconds=240, delivery=DeliveryConfig(channels=()))
    store = SqliteRunStore(config.data_dir / "scheduler.db")
    run = asyncio.run(JobExecutor(config, store).execute(job, trigger="scheduler", as_of=day))
    from trade_compass_agent.web.app import create_app
    detail = TestClient(create_app()).get(f"/api/jobs/runs/{run.id}").json()
    return run, detail


@pytest.mark.parametrize(("workflow", "day", "draft", "expected", "headline"), [
    ("eod_review", date(2026, 12, 2), "今日无成交，账本未记录拒单数，无法判断有无拒单。", "accepted", "当日模拟成交 **0 笔**"),
    ("eod_review", date(2026, 12, 2), "今日模拟成交两笔。", "ledger", "当日模拟成交 **0 笔**"),
    ("eod_review", date(2026, 12, 2), "账本没有成交，因此今天没有拒单。", "unsupported", "当日模拟成交 **0 笔**"),
    ("eod_review", date(2026, 12, 2), "## 今日做错\n001282 在 11 月 13 日追高入场，11 月 16 日清仓。", "conflict", "当日模拟成交 **0 笔**"),
    ("eod_review", date(2026, 12, 2), "<tool_call><function=get_bars></function></tool_call>", "missing", "当日模拟成交 **0 笔**"),
    ("eod_review", date(2026, 12, 2), "002042 是当日仍在手的持仓。11 月 26 日买入价是本期成本背景。", "accepted", "当日模拟成交 **0 笔**"),
    ("eod_review", date(2026, 12, 1), "002042 今日卖出，原买入在上周，属于当日的已实现结算。", "accepted", "当日模拟成交 **1 笔**"),
    ("eod_review", date(2026, 12, 1), "当日卖出 002042 一笔。离场后，该股于 11 月 27 日下跌，说明这笔卖出避开回撤。", "conflict", "当日模拟成交 **1 笔**"),
    ("weekend_review", date(2026, 11, 28), "当周只有两笔成交，一进一出。", "conflict", "4 笔（2 买 2 卖）"),
    ("weekend_review", date(2026, 11, 28), "本期 601598 的卖出结算来自上周买入，002042 是期末持仓。", "accepted", "4 笔（2 买 2 卖）"),
])
def test_period_review_through_scheduled_workflow_and_reopened_api(tmp_path, monkeypatch, workflow, day, draft, expected, headline):
    category = expected if expected in {"ledger", "unsupported"} else None
    if category:
        expected = "conflict"
    accepted = expected == "accepted"
    config = _config(tmp_path)
    _ledger(config, with_sale=day == date(2026, 12, 1))
    _isolate_workflow(monkeypatch, config)
    requests = []

    class Model:
        name = model = "mock"

        def stream_complete(self, messages, *, tools=None, **kwargs):
            if messages[0].content.startswith("只核对定时复盘正文"):
                assert tools is None
                assert '{"decision":"accepted"}' in messages[0].content
                requests.append(json.loads(messages[-1].content))
                if category:
                    return ChatCompletion(content=json.dumps({"decision": expected, "category": category}))
                return ChatCompletion(content=json.dumps({"decision": expected}))
            names = {entry["function"]["name"] for entry in tools or []}
            assert {"analyze_portfolio", "search_decisions", "get_risk_status"} <= names
            assert not names & {"place_paper_trade", "write_memory"}
            return ChatCompletion(content=draft)

        complete = stream_complete

    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda _: Model())
    run, detail = _run(config, workflow, day)
    if category == "ledger":
        assert "部分绩效数字与复盘期间的成交或结算记录不符" in detail["analysis"]
    if category == "unsupported":
        assert "部分统计结论缺少对应的账本依据" in detail["analysis"]
    assert headline in detail["analysis"], detail
    assert (draft in detail["analysis"]) is accepted
    assert detail["status"] == ("completed" if accepted else "degraded")
    assert len(requests) == 1
    assert "001282" not in json.dumps(requests[0]["ledger"])
    stored = json.loads(Path(run.artifact).read_text())
    verification = stored["data"]["verification"]
    assert verification["execution"] == "completed"
    proof = json.loads((config.data_dir / "report_artifacts" / f"{verification['artifact_id']}.json").read_text())
    assert detail["analysis"] == proof["published_text"]
    assert proof["period_scope_review"]["original_analysis"] == draft
    assert proof["period_scope_review"]["status"] == ("passed" if accepted else expected)
    packet = json.loads(next(r["result"] for r in proof["receipts"] if r["tool"] == TOOL))
    assert packet == requests[0]["ledger"]
    if day == date(2026, 12, 1):
        lot = packet["current"]["settlements"][0]
        assert lot["buy_at"].startswith("2026-11-26") and lot["sell_at"].startswith("2026-12-01")
        assert "2026-11-26 买入，2026-12-01 卖出" in detail["analysis"]
        assert 0 < lot["pnl_after_fees"] < 33
    if workflow == "weekend_review":
        assert packet["current"]["settlement_count"] == 2
        assert packet["current"]["win_rate_pct"] == "50.00"
        assert packet["prior"]["through_date"] == "2026-11-21"


def test_unreadable_ledger_is_not_a_zero_trade_day(tmp_path):
    config = _config(tmp_path)
    config.data_dir.mkdir()
    (config.data_dir / "paper_trades.jsonl").write_text("malformed ledger row\n")
    period = ReviewPeriod.read(config, date(2026, 12, 2))
    assert period.evidence["available"] is False
    assert "无法完整核对" in period.render() and "0 笔" not in period.render()
    status, finding = period.check_analysis("零成交", lambda *_: pytest.fail("Unnecessary model call"))
    assert status == "data_unavailable" and finding.category == "data"


def _persist_legacy_report(config, workflow, issued, original, *, extra_receipts=()):
    store = SqliteRunStore(config.data_dir / "scheduler.db")
    run = store.create_run("weekly" if workflow == "weekend_review" else "eod_review")
    stamp = datetime.fromisoformat(issued)
    date_string = stamp.date().isoformat()
    report_path = config.data_dir / "workflows" / workflow / f"{date_string}.jsonl"
    report_path.parent.mkdir(parents=True)
    saved_path = config.data_dir / "report_artifacts" / ("a" * 32 + ".json")
    saved_path.parent.mkdir(exist_ok=True)
    portfolio = _ledger(config) if not (config.data_dir / "paper_trades.jsonl").exists() else JsonPaperPortfolio(
        config.data_dir / "paper_trades.jsonl", costs=config.trading_costs)
    # Normalise the mixed legacy stamps for snapshot reconstruction.
    from zoneinfo import ZoneInfo
    zone = ZoneInfo("Asia/Shanghai")
    portfolio.trades = [replace(t, timestamp=t.timestamp.astimezone(zone) if t.timestamp.tzinfo
                               else t.timestamp.replace(tzinfo=zone)) for t in portfolio.trades]
    portfolio.trades = [t for t in portfolio.trades if t.timestamp < stamp]
    result = json.dumps({"recent_trades": portfolio.trade_history(), "trade_history_truncated": False,
                         "trades_as_of": issued, "recent_closed_trades": [{"symbol": lot.symbol, "closed_at": lot.closed_at.isoformat()}
                                                   for lot in portfolio.realized_trades()]})
    def digest(data):
        return hashlib.sha256(data).hexdigest()

    receipts = [("analyze_portfolio", result), *extra_receipts]
    saved = json.dumps({"run_id": run.id, "published_text": original, "report_context": {"reference_date": date_string, "reference_timezone": "Asia/Shanghai"},
                        "receipts": [{"tool": name, "sha256": digest(body.encode()), "result": body}
                                     for name, body in receipts]})
    saved_path.write_text(saved)
    row = {"run_id": run.id, "workflow_id": workflow, "as_of": date_string, "created_at": issued,
           "data": {"analysis": original, "verification": {"artifact_id": "a" * 32,
                                                            "artifact_sha256": digest(saved.encode())}}}
    report_path.write_text(json.dumps(row) + "\n")
    with store._conn() as connection:
        connection.execute("UPDATE job_runs SET status='completed', artifact=? WHERE id=?", (str(report_path), run.id))
    return run, report_path, saved_path


def test_correction_replays_latest_report_operation_with_frozen_inputs(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _isolate_workflow(monkeypatch, config)
    original = "## 当日做错\n001282 在 11 月 13 日买入，是今天需要归因的交易。"
    run, path, receipt_path = _persist_legacy_report(config, "eod_review", "2026-12-02T15:30:00+08:00", original)
    original_bytes = path.read_bytes(), receipt_path.read_bytes()
    read_calls = []
    day_plan = config.data_dir / "workflows" / "morning_plan" / "2026-12-02.jsonl"
    day_plan.parent.mkdir()
    day_plan.write_text("\n".join(json.dumps({"workflow_id": "morning_plan", "as_of": "2026-12-02", "created_at": stamp,
                                            "data": {"analysis": label, "short_stock_candidates": {"candidates": [{"note": label}]}}}) for stamp, label in (
        ("2026-12-02T09:00:00+08:00", "届时观察盘中信号"),
        ("2026-12-03T09:00:00+08:00", "禁止提前知道的计划"),
    )))

    class Model:
        name = model = "mock"
        def stream_complete(self, messages, *, tools=None, **kwargs):
            assert not tools
            request = messages[-1].content
            read_calls.append(request)
            if messages[0].content.startswith("只核对定时复盘正文"):
                packet = json.loads(request)
                assert "本期仍持有 002042" in packet["analysis"]
                assert packet["original_sources"]["morning_plan_background"]["候选"]["candidates"][0]["note"] == "届时观察盘中信号"
                assert "候选判断条数与任务轮次分别核对" in messages[0].content
                return ChatCompletion(content='{"decision":"accepted"}')
            assert "届时观察盘中信号" in request and "禁止提前知道的计划" not in request
            assert "【定时任务输出规范】" not in request
            assert not any("本轮禁止自主模拟交易" in m.content for m in messages)
            assert "001282" not in request
            assert "请分析：1) 哪些决策做对了？" in request
            assert "## 当日做错" in request and "四个简短段落" not in request
            return ChatCompletion(content="## 当日做错\n\n本期仍持有 002042。未保存足以判断候选表现的行情，暂无法归因。")
        complete = stream_complete

    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda _: Model())
    old_stages = "trade_compass_agent.runtime.tools.builtin_operations."
    for name in ("review_pnl", "update_signal_tracker", "reflect_decisions", "run_weekly_dreaming"):
        monkeypatch.setattr(old_stages+name, lambda *_, **kw: pytest.fail("Never rerun workflow mutations"))
    record = generate_review_correction(config, run.id, work_dir=tmp_path)
    assert len(read_calls) == 2
    assert not (config.data_dir / "review_corrections").exists()
    assert record["generation_id"] != run.id and record["schema_version"] == 2
    generated = save_review_correction(config, record)
    assert generated == correct_review(config, run.id, apply=True)
    assert len(read_calls) == 2
    assert "**0 笔**" in generated and "本期仍持有 002042" in generated
    assert generated.startswith("## 当日做错\n\n当日模拟成交")
    from trade_compass_agent.web.app import create_app
    detail = TestClient(create_app()).get(f"/api/jobs/runs/{run.id}").json()
    assert detail["analysis"] == "## 报告更正 · 按原期重跑\n\n" + generated + "\n\n---\n\n" + original
    assert detail["status"] == "completed"
    assert (path.read_bytes(), receipt_path.read_bytes()) == original_bytes

    from trade_compass_agent.ops.review_correction import _record_path, with_review_correction
    current = _record_path(config.data_dir, run.id)
    previous = current.read_bytes()
    revision = hashlib.sha256(previous).hexdigest()
    second = generate_review_correction(config, run.id, work_dir=tmp_path)
    with pytest.raises(ValueError, match="待替换版本不一致"):
        save_review_correction(config, second, supersedes="0" * 64)
    assert current.read_bytes() == previous
    save_review_correction(config, second, supersedes=revision)
    assert json.loads(current.read_bytes())["generation_id"] == second["generation_id"]
    archived = current.parent / "revisions" / run.id / f"{revision}.json"
    assert archived.read_bytes() == previous
    assert with_review_correction(config.data_dir, run.id, original) == detail["analysis"]


def test_weekly_replay_keeps_original_research_receipts_and_scopes_performance(tmp_path):
    from trade_compass_agent.ops.review_correction import _original, _replay_context

    config = _config(tmp_path)
    indices = {"indices": [{"name": "上证指数", "date": "2026-11-27", "change_pct": 1.0}]}
    flows = {"note": "接口未提供行情时点", "industry_flow": [{"name": "电子信息", "net_inflow_yi": 23.4}]}
    risk = {"total_realized_trades": 39, "recent_10_pnl": -100}
    outline = "# 周度策略复盘\n\n## 一、本周胜率与盈亏比趋势\n\n## 二、行业暴露分析"
    run, _, _ = _persist_legacy_report(
        config, "weekend_review", "2026-11-28T10:06:41+08:00", outline,
        extra_receipts=[("get_market_pulse", json.dumps(indices)), ("get_fund_flow", json.dumps(flows)),
                        ("get_risk_status", json.dumps(risk)), ("search_decisions", "[]")],
    )
    row, _, output = _original(config.data_dir, run.id)
    replay, _ = _replay_context(config, row, output)
    assert replay.receipts["get_market_pulse"] == [indices]
    assert replay.receipts["get_fund_flow"] == [flows]
    assert replay.receipts["get_risk_status"] == [risk]
    assert replay.receipts["search_decisions"] == [[]]
    assert "recent_trades" not in replay.receipts["analyze_portfolio"]
    assert replay.period.evidence["current"]["trade_count"] == 4
    assert replay.period.evidence["prior"]["through_date"] == "2026-11-21"
    assert replay.outline == ("# 周度策略复盘", "## 一、本周胜率与盈亏比趋势", "## 二、行业暴露分析")
    assert "累计风控和账户数据只作注明分母的背景" in replay.writer_context()
    assert "1 批盈利、1 批亏损、0 批持平" in replay.period.prompt()
    assert "1 批盈利、1 批亏损、0 批持平" in replay.period.render()
    draft = "\n\n".join((*replay.outline, "行业分析正文", "## 数据缺口", "行业快照缺时点"))
    text = replay.period.with_ledger(draft)
    assert "### 数据缺口" in text
    assert text.index("## 二、行业暴露分析") < text.index("电子信息 23.40 亿元") < text.index("行业分析正文")
    assert "行情时点未披露" in text


def test_replay_disabled_tools_do_not_dispatch_unadvertised_workflows(tmp_path, monkeypatch):
    from trade_compass_agent.runtime.market_stack import MarketStack
    from trade_compass_agent.runtime.tools.registry import ToolRegistry
    registry = ToolRegistry(MarketStack.from_config(_config(tmp_path)))
    registry.disable_tools()
    monkeypatch.setattr(registry, "_execute", lambda *_: pytest.fail("No tool may execute during replay"))
    assert registry.schemas == []
    for name in ("get_bars", "builtin.reflect_decisions", "mcp_external_tool"):
        assert "not available" in json.loads(registry.execute(name, {}))["error"]
