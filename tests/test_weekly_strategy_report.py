"""Weekly analytics from the simulated ledger through the scheduled report consumer."""
from __future__ import annotations

import asyncio
import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from report_contract_helpers import report_facts, report_reply
from trade_compass_agent.config import AppConfig, LLMConfig, NotificationConfig
from trade_compass_agent.domain import AccountKind, PaperTrade
from trade_compass_agent.llm.providers import ChatCompletion
from trade_compass_agent.ops.job_definition import StepContext
from trade_compass_agent.portfolio.simulator import JsonPaperPortfolio
from trade_compass_agent.runtime.report_publication import read_owned_publication
from trade_compass_agent.runtime.session import SessionStore
from trade_compass_agent.runtime.tools.builtin_operations import agent_strategy_review

AS_OF = date(2026, 10, 24)


def fake_model(*, bad_attempts=0):
    events = []

    def complete(messages, *, tools, **kwargs):
        if tools is not None:
            assert not any(row["function"]["name"] in {"place_paper_trade", "batch_paper_trades"} for row in tools)
            assert "已核对的模拟账本" in messages[-1].content
            return ChatCompletion(content="周度复核。按结算样本核对本期业绩。下期补齐决策记录后再评价策略。")
        payload = json.loads(messages[-1].content)
        if "schema" in payload and "facts" in payload:
            events.append(payload)
            assert set(payload["schema"]["$defs"]) == {"WeeklyLimit", "WeeklyOpinion"}
            if len(events) <= bad_attempts:
                # The real failed composition used an equality order condition.
                bad = {"id": "plan_review_strategy", "type": "condition", "section": "plan",
                       "ref": "source/total_positions@undated", "comparison": "eq", "unit": "只",
                       "threshold": "0", "action": "review"}
                narrative = {"schema_version": 1, "items": [bad]}
            else:
                narrative = {
                    "schema_version": 1,
                    "review_refs": [choice["id"] for choice in payload["review_choices"][:2]],
                    "risks": [],
                    "adjustments": [],
                    "gaps": [],
                }
                if narrative["review_refs"]:
                    # A saved proposal previously misread the ledger as showing
                    # fewer market opportunities. Reject this supplementary reference.
                    sample = next(row for row in report_facts(payload) if row["metric"] == "weekly_settlement_count")
                    narrative["risks"].append({
                        "text": "近七日交易标的缺乏催化剂，市场流动性收缩。",
                        "refs": [sample["id"]],
                    })
            return ChatCompletion(content=json.dumps(narrative, ensure_ascii=False))
        reply = report_reply(messages)
        assert reply is not None, payload.keys()
        return reply

    return SimpleNamespace(stream_complete=complete), events


def run_review(tmp_path, monkeypatch, seed, *, bad_attempts=0, data_provider="sample"):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider=data_provider,
                       llm=LLMConfig(provider="disabled"),
                       notifications=NotificationConfig(enabled=False))
    config.data_dir.mkdir()
    path = config.data_dir / "paper_trades.jsonl"
    seed(path)
    before = path.read_bytes() if path.exists() else None
    model, events = fake_model(bad_attempts=bad_attempts)
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda *_: model)
    ctx = StepContext(config=config, date=AS_OF, run_id=uuid4().hex, step_timeout_seconds=30)
    outcome = asyncio.run(agent_strategy_review(ctx))
    verification = outcome.data["verification"]
    proof = read_owned_publication(config.data_dir, verification, ctx.run_id)
    previous = SessionStore(config.data_dir / "agent_sessions").load(outcome.data["session_id"]).messages[-1]
    assert previous.content == outcome.data["analysis"] and previous.verification == verification
    assert (path.read_bytes() if path.exists() else None) == before
    return outcome, proof, events


@pytest.mark.parametrize("bad_attempts", [0, 1, 2])
def test_empty_week_without_misreporting_win_rate(tmp_path, monkeypatch, bad_attempts):
    result, proof, calls = run_review(tmp_path, monkeypatch, lambda _: None, bad_attempts=bad_attempts)
    data = result.data
    assert data["verification"]["status"] == ("incomplete" if bad_attempts == 2 else "complete")
    assert "无结算样本，胜率和盈亏比不适用" in data["analysis"]
    assert "结算胜率（" not in data["analysis"] and "条件计划" not in data["analysis"]
    assert len(calls) == (2 if bad_attempts else 1)
    if bad_attempts:
        assert proof["attempts"][0]["structure_errors"]
    if bad_attempts < 2:
        assert "下周复核入场、继续观察及放弃交易时的依据" in data["analysis"]
        assert "市场流动性收缩" not in data["analysis"]
        assert any(item["code"] == "weekly_review_note_rejected" for item in data["verification"]["rejected_items"])


def seed_trades(path: Path):
    portfolio = JsonPaperPortfolio(path)
    for symbol, side, price, timestamp in [
        ("000001", "buy", 10, "2026-10-08T14:00:00+08:00"),
        ("000002", "buy", 10, "2026-10-16T14:00:00"),
        ("000001", "sell", 12, "2026-10-20T14:00:00+08:00"),
        ("000002", "sell", 9, "2026-10-21T14:00:00+08:00"),
        # A later transaction must not change the historical reporting window or its holdings.
        ("000003", "buy", 19, "2026-10-27T14:00:00+08:00"),
    ]:
        portfolio.record(PaperTrade(
            symbol=symbol, side=side, account=AccountKind.SHORT_STOCK,
            quantity=100, price=price, timestamp=datetime.fromisoformat(timestamp), reason="隔离回归",
            trade_id=uuid4().hex,
        ))


def test_compares_dated_fifo_settlements_and_excludes_later_trades(tmp_path, monkeypatch):
    result, proof, _ = run_review(tmp_path, monkeypatch, seed_trades)
    assert result.data["verification"]["status"] == "complete"
    snapshot = json.loads(next(row["result"] for row in proof["receipts"] if row["tool"] == "weekly_strategy_ledger"))
    prior, current = snapshot["periods"]
    assert prior["from_date"] == "2026-10-11" and prior["through_date"] == "2026-10-17"
    assert current["from_date"] == "2026-10-18" and current["through_date"] == "2026-10-24"
    assert prior["trade_count"] == 1 and prior["win_rate_pct"] is None and prior["payoff_ratio"] is None
    assert current["trade_count"] == 2 and current["settlement_count"] == 2 and current["win_rate_pct"] == "50"
    assert current["win_total_after_fees"] == "188.28" and current["non_win_total_after_fees"] == "-111.42"
    assert "两期不可比较" in snapshot["comparisons"]["结算胜率"]
    assert current["payoff_ratio"] == "1.6898" and snapshot["holding_count"] == 0
    text = result.data["analysis"]
    assert "本期结算胜率（2026-10-18 至 2026-10-24） 50.00%" in text
    assert "本期结算盈亏比（2026-10-18 至 2026-10-24） 1.6898倍" in text


def test_unreadable_ledger_is_an_explicit_data_gap(tmp_path, monkeypatch):
    result, proof, _ = run_review(tmp_path, monkeypatch, lambda path: path.write_text("{broken ledger"))
    state = result.data["verification"]
    assert state["execution"] == "completed" and state["data"] == "insufficient" and state["status"] == "incomplete"
    assert not any(row["metric"].startswith("weekly_") for row in proof["facts"])
    assert "本地模拟成交账本暂时无法完整读取" in result.data["analysis"]


def seed_positions(path):
    portfolio = JsonPaperPortfolio(path)
    for symbol, account in [("000001", AccountKind.SHORT_STOCK), ("000001", AccountKind.MID_TERM),
                            ("600519", AccountKind.MID_TERM)]:
        portfolio.record(PaperTrade(
            symbol=symbol, side="buy", account=account, quantity=100, price=9.0,
            timestamp=datetime.fromisoformat("2026-10-22T14:00:00+08:00"), reason="隔离回归",
        ))


def sector_rows(codes, day):
    assert codes == ["sh.600519", "sz.000001"]
    assert day == date(2026, 10, 23)
    return {code: {
        "bars": [{"code": code, "date": day.isoformat(), "close": "10.00", "adjustflag": "3", "tradestatus": "1"}],
        "classifications": [{"code": code, "updateDate": "2026-10-19", "industryClassification": "证监会行业分类",
                             "industry": "货币金融服务" if code.startswith("sz") else "酒、饮料制造业"}],
    } for code in codes}


@pytest.mark.parametrize("gap", [None, "date", "adjustment", "symbol", "classification", "scheme"])
def test_workspace_report_uses_whole_dated_portfolio_or_exposes_gaps(tmp_path, monkeypatch, gap):
    def fetch(self, codes, day):
        data = sector_rows(codes, day)
        observed = data["sh.600519"]
        if gap == "date":
            observed["bars"][0]["date"] = "2026-10-22"
        elif gap == "adjustment":
            observed["bars"][0]["adjustflag"] = "2"
        elif gap == "symbol":
            observed["bars"][0]["code"] = "sz.600519"
        elif gap == "classification":
            observed["classifications"][0]["updateDate"] = "2026-10-26"
        elif gap == "scheme":
            observed["classifications"][0]["industryClassification"] = "申万一级"
        return data

    monkeypatch.setattr("trade_compass_agent.runtime.weekly_exposure.BaostockProvider.get_sector_snapshot", fetch)
    outcome, proof, _ = run_review(tmp_path, monkeypatch, seed_positions, data_provider="sina")
    report = outcome.data["analysis"]
    packet = json.loads(next(r["result"] for r in proof["receipts"] if r["tool"] == "weekly_strategy_ledger"))
    exposure = packet["exposure"]
    assert exposure["valuation_day"] == "2026-10-23"
    assert {row["account"] for row in exposure["holdings"] if row["symbol"] == "000001"} == {"mid_term", "short_stock"}
    assert "货币金融服务" in report
    if gap is None:
        assert outcome.data["verification"]["status"] == "complete"
        assert [row["industry"] for row in exposure["sectors"]] == ["货币金融服务", "酒、饮料制造业"]
        assert "占期末持仓总市值 66.67%" in report and "占期末持仓总市值 33.33%" in report
        assert "货币金融服务是期末最大的行业敞口" in report
        assert "下周先复核货币金融服务持仓是否依赖同一行业驱动" in report
    else:
        assert outcome.data["verification"]["data"] == "insufficient"
        assert exposure["total_market_value"] is None
        assert "占期末持仓总市值" not in report
        assert "未取得 2026-10-23 可核对的" in report
