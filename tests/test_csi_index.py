"""Check the public market tool surface, including mixed-source receipts."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import requests

from trade_compass_agent.config import AppConfig
from trade_compass_agent.domain import Bar
from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog
from trade_compass_agent.runtime.tools.registry import ToolRegistry


@pytest.fixture
def market(monkeypatch, tmp_path):
    calls = []
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    rows = [
        dict(tradeDate=(today - timedelta(days=i)).strftime("%Y%m%d"),
             open=10, high=13, low=9, close=10 + i % 2, tradingVol=25 + i)
        for i in range(1, 41)
    ]

    def get(url, *, params, timeout, allow_redirects):
        code = params["indexCode"]
        calls.append(("publisher", code))
        assert url == "https://www.csindex.com.cn/csindex-home/perf/index-perf"
        assert timeout == (3, 6) and not allow_redirects
        assert params["startDate"] < params["endDate"] <= today.strftime("%Y%m%d")
        data = [{"indexCode": code, **r} for r in rows if r["tradeDate"] >= params["startDate"]]
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                               json=lambda: {"code": "200", "success": True, "data": data})

    def stocks(symbol, **kwargs):
        calls.append(("stock", symbol))
        return [Bar(symbol, datetime(2025, 1, 1, 15), 10, 13, 9, 11, 10, source="fixture")]

    def prefetch(symbols, **kwargs):
        calls.append(("prefetch", symbols))

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr("trade_compass_agent.data.network.rate_limit_domain", lambda url: None)
    provider = SimpleNamespace(get_bars=stocks, prefetch_bars=prefetch, name="chain", last_resolved_provider="cache")
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="auto")
    return ToolRegistry(SimpleNamespace(provider=provider, config=config)), calls, rows


def test_index_series_and_indicators_share_identity(market):
    registry, calls, rows = market
    schemas = {s["function"]["name"]: s["function"] for s in registry.schemas}
    result = json.loads(registry.execute("get_bars", {"symbol": "000300.csi", "asset_type": "index", "limit": 2}))
    assert result["symbol"] == result["instrument"]["instrument_id"] == "CSI:000300"
    assert result["instrument"]["asset_type"] == "index"
    assert result["price_unit"] == "index_points"
    assert result["provider"] == result["_meta"]["source"] == "csindex"
    assert result["_meta"]["volume_unit"] == "unknown"
    assert not result["_meta"]["is_cached"] and not result["_meta"]["is_sample"]
    assert [b["close"] for b in result["bars"]] == [10, 11]
    assert result["_meta"]["data_as_of"] == datetime.strptime(rows[0]["tradeDate"], "%Y%m%d").strftime(
        "%Y-%m-%dT15:00:00+08:00")
    for tool in ("compute_ma", "compute_rsi", "compute_macd", "compute_bollinger", "compute_volume_ratio"):
        args = {"symbol": "csi:000300"}
        if tool == "compute_ma":
            args["periods"] = "2"
        value = json.loads(registry.execute(tool, args))
        assert value["instrument"] == result["instrument"] and value["symbol"] == result["symbol"]
        assert value["price_unit"] == "index_points" and value["_meta"]["source"] == "csindex"
        if tool == "compute_ma":
            assert value["ma"] == {"MA2": 10.5}
        assert "CSI:" in str(schemas[tool])
    assert all("CSI:" in str(schemas[t]) for t in ("get_bars", "batch_get_bars"))
    assert calls == [("publisher", "000300")] * 6


@pytest.mark.parametrize("summary", [True, False])
def test_stock_prefetch_and_equal_price_evidence_are_isolated(market, summary):
    registry, calls, _ = market
    raw = registry.execute("batch_get_bars", {"symbols": "000905.CSI,sz000905", "summary_only": summary})
    result = json.loads(raw)["results"]
    series = result["000905.CSI"]
    assert series["instrument"]["instrument_id"] == "CSI:000905"
    assert series["source"] == series["_meta"]["source"] == "csindex"
    assert series["bars_count"] == 40
    if not summary:
        assert series["bars_truncated"] and len(series["bars"]) == 30
    assert calls[0] == ("prefetch", ["sz000905"])
    assert sorted(calls[1:]) == [("publisher", "000905"), ("stock", "sz000905")]
    catalog = EvidenceCatalog.build([("batch_get_bars", raw)], run_scope="mixed")
    assert {(f.subject, f.unit) for f in catalog.facts.values() if f.metric == "close"} == {
        ("CSI:000905", "点"), ("sz000905", "元/股")}


@pytest.mark.parametrize("change", [
    {"indexCode": "000905"}, {"open": True}, {"high": 9}, {"close": "inf"}, {"low": -1},
    {"tradeDate": "20990101"}, {"tradeDate": "invalid"}, {"tradingVol": None}, {"tradingVol": -1},
])
def test_bad_earlier_observation_invalidates_only_its_index(market, change):
    registry, calls, rows = market
    rows[2].update(change)
    batch = json.loads(registry.execute("batch_get_bars", {"symbols": "CSI:000300,sz000300", "limit": 1}))
    assert set(batch["errors"]) == {"CSI:000300"}
    assert set(batch["results"]) == {"sz000300"}
    assert "error" in json.loads(registry.execute("compute_ma", {"symbol": "CSI:000300"}))
    assert [s for op, s in calls if op == "stock"] == ["sz000300"]


def test_unavailable_day_or_provider_never_falls_back(market, monkeypatch):
    registry, calls, rows = market
    args = {"symbol": "CSI:000300"}
    rows[1]["tradeDate"] = rows[0]["tradeDate"]
    assert "error" in json.loads(registry.execute("get_bars", args))
    rows.clear()
    assert "error" in json.loads(registry.execute("get_bars", args))

    def fail(*a, **kw):
        raise requests.Timeout()

    monkeypatch.setattr(requests, "get", fail)
    assert "error" in json.loads(registry.execute("get_bars", args))
    assert calls == [("publisher", "000300")] * 2


def test_rejected_requests_do_not_access_either_provider(market):
    registry, calls, _ = market
    for extra in ({"asset_type": "stock"}, {"limit": 0}, {"limit": 251}, {"timeframe": "1m"},
                  {"symbol": "CSI:123"}, {"symbol": "000300", "asset_type": "index"}):
        assert "error" in json.loads(registry.execute("get_bars", {"symbol": "CSI:000300", **extra}))
    registry.allowed_symbols = frozenset({"SH000300"})
    for tool, key in (("get_bars", "symbol"), ("compute_ma", "symbol"), ("batch_get_bars", "symbols")):
        assert "error" in json.loads(registry.execute(tool, {key: "000300.CSI"}))
    registry.allowed_symbols = None
    registry.stack.provider.name = "sample"
    assert "error" in json.loads(registry.execute("get_bars", {"symbol": "CSI:000300"}))
    assert not calls


@pytest.mark.parametrize("tool,key", [("get_bars", "symbol"), ("batch_get_bars", "symbols")])
def test_cancelled_while_queued_never_opens_a_connection(market, monkeypatch, tool, key):
    from threading import Event

    from trade_compass_agent.llm.providers import LLMExecutionCancelled, llm_request_deadline

    registry, calls, _ = market
    cancel = Event()
    monkeypatch.setattr("trade_compass_agent.data.network.rate_limit_domain", lambda url: cancel.set())
    with llm_request_deadline(None, is_cancelled=cancel.is_set), pytest.raises(LLMExecutionCancelled):
        registry.execute(tool, {key: "CSI:000300"})
    assert not calls


@pytest.mark.parametrize("status,body", [
    (302, {}), (503, {}), (200, {"code": 500, "data": []}),
    (200, {"code": 200, "success": False, "data": []}), (200, []),
])
def test_publisher_failure_is_not_an_empty_market(market, monkeypatch, status, body):
    registry, calls, _ = market
    monkeypatch.setattr(requests, "get", lambda *a, **kw: SimpleNamespace(status_code=status, json=lambda: body))
    result = json.loads(registry.execute("get_bars", {"symbol": "000905.CSI"}))
    assert "error" in result and "bars" not in result and not calls


def test_realtime_quote_directs_explicit_index_to_daily_bars_without_network(market):
    registry, calls, _ = market
    result = json.loads(registry.execute("sina_realtime_quote", {"symbols": "CSI:000300,000905.CSI"}))
    assert result["error_type"] == "invalid_arguments"
    assert all("get_bars" in result["errors"][s] for s in ("CSI:000300", "000905.CSI"))
    assert not calls


@pytest.mark.parametrize("hour", [11, 15])
def test_daily_cutoff_and_missing_preceding_close(market, monkeypatch, hour):
    from trade_compass_agent.data import csi_index

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 3, 17, hour, tzinfo=tz)

    registry, _, rows = market
    fetch = requests.get

    def completed_dates(url, **kwargs):
        end = kwargs["params"]["endDate"]
        assert end == ("20260316" if hour < 15 else "20260317")
        rows[:] = [dict(rows[0], tradeDate=end)]
        return fetch(url, **kwargs)

    monkeypatch.setattr(requests, "get", completed_dates)
    monkeypatch.setattr(csi_index, "datetime", Clock)
    result = json.loads(registry.execute("batch_get_bars", {"symbols": "CSI:000905", "limit": 1}))
    row = result["results"]["CSI:000905"]
    assert row["date"] == ("2026-03-16" if hour < 15 else "2026-03-17")
    assert row["change_pct"] is None
