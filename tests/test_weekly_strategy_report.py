"""Weekly account and sector evidence on the same ledger used by the scheduler."""
import asyncio
from datetime import date, datetime
import json
from pathlib import Path
from uuid import uuid4

import pytest

from trade_compass_agent.config import AppConfig
from trade_compass_agent.domain import AccountKind, PaperTrade
from trade_compass_agent.ops.job_definition import StepContext, StepOutput
from trade_compass_agent.portfolio.simulator import JsonPaperPortfolio
from trade_compass_agent.runtime.tools import builtin_operations

AS_OF = date(2026, 10, 24)


def run_review(tmp_path, monkeypatch, seed, *, data_provider="sample"):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider=data_provider)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    seed(config.data_dir / "paper_trades.jsonl")
    ctx = StepContext(config=config, date=AS_OF)

    async def answer(step, prompt, job_id, **kwargs):
        assert job_id == "weekly" and step.review_period.prompt() in prompt
        return StepOutput(message="", data={"analysis": "本周分析"})

    monkeypatch.setattr(builtin_operations, "run_agent_step", answer)
    output = asyncio.run(builtin_operations.agent_strategy_review(ctx))
    assert output.data["analysis"] == "本周分析"
    assert json.loads(dict(ctx.report_evidence)["review_period_ledger"]) == ctx.review_period.evidence
    return ctx.review_period.evidence


def test_empty_week_without_misreporting_win_rate(tmp_path, monkeypatch):
    packet = run_review(tmp_path, monkeypatch, lambda path: None)
    assert packet["current"]["win_rate_pct"] is None and packet["current"]["payoff_ratio"] is None
    assert packet["exposure"]["state"] == "empty"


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
    snapshot = run_review(tmp_path, monkeypatch, seed_trades)
    prior, current = snapshot["prior"], snapshot["current"]
    assert prior["from_date"] == "2026-10-11" and prior["through_date"] == "2026-10-17"
    assert current["from_date"] == "2026-10-18" and current["through_date"] == "2026-10-24"
    assert prior["trade_count"] == 1 and prior["win_rate_pct"] is None and prior["payoff_ratio"] is None
    assert current["trade_count"] == 2 and current["settlement_count"] == 2 and current["win_rate_pct"] == "50.00"
    assert current["payoff_ratio"] == "1.6898" and not snapshot["holdings"]
    assert sorted(float(row["pnl_after_fees"]) for row in current["settlements"]) == [-111.42, 188.28]


def test_unreadable_ledger_is_an_explicit_data_gap(tmp_path, monkeypatch):
    result = run_review(tmp_path, monkeypatch, lambda path: path.write_text("{broken ledger"))
    assert result["available"] is False and "exposure" not in result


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
    packet = run_review(tmp_path, monkeypatch, seed_positions, data_provider="sina")
    exposure = packet["exposure"]
    assert exposure["valuation_day"] == "2026-10-23"
    assert {row["account"] for row in exposure["holdings"] if row["symbol"] == "000001"} == {"mid_term", "short_stock"}
    if gap is None:
        assert exposure["state"] == "verified"
        assert [row["industry"] for row in exposure["sectors"]] == ["货币金融服务", "酒、饮料制造业"]
        assert [round(float(row["share_pct"]), 2) for row in exposure["sectors"]] == [66.67, 33.33]
    else:
        assert exposure["state"] == "partial" and exposure["total_market_value"] is None
        assert all(row["share_pct"] is None for row in exposure["sectors"])
