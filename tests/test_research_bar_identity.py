from datetime import datetime
import json
from types import SimpleNamespace

import pytest

from trade_compass_agent.domain import Bar
from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog
from trade_compass_agent.runtime.tools.batch import tool_batch_get_bars
from trade_compass_agent.runtime.tools.market import tool_get_bars
from trade_compass_agent.runtime.tools.ta import tool_compute_ma


def stack_for(calls, wrong=False):
    def get_bars(symbol, **kw):
        calls.append(symbol)
        return [Bar(symbol=("sz000001" if wrong and i == 1 else symbol), timestamp=datetime(2025, 1, i),
                    open=10, high=12, low=9, close=11, volume=100, source="fixture") for i in (1, 2)]
    return SimpleNamespace(provider=SimpleNamespace(name="fixture", get_bars=get_bars))


@pytest.mark.parametrize("code", ["000001", "000922"])
def test_index_request_never_falls_back_to_same_numbered_stock(code):
    calls = []
    stack = stack_for(calls)
    assert json.loads(tool_get_bars(stack, symbol=code, asset_type="index"))["error_type"] == "ambiguous_symbol"
    assert not calls
    stock = json.loads(tool_get_bars(stack, symbol=code))
    assert stock["instrument"]["instrument_id"] == "SZ:" + code and stock["identity_warning"]
    index = "sh" + code
    raw = tool_get_bars(stack, symbol=index, asset_type="index")
    ma = json.loads(tool_compute_ma(stack, symbol=code + ".SH", periods="2"))
    assert ma["instrument"] == json.loads(raw)["instrument"]
    assert ma["price_unit"] == "index_points"
    batch = tool_batch_get_bars(stack, symbols=f"{index},sz{code}", summary_only=False)
    catalog = EvidenceCatalog.build([("batch_get_bars", batch)], run_scope="mixed")
    assert {(f.subject, f.unit) for f in catalog.facts.values() if f.metric == "close"} == {
        (index, "点"), ("sz" + code, "元/股")}


def test_wrong_exchange_in_earlier_bar_invalidates_series_only():
    stack = stack_for([], wrong=True)
    assert json.loads(tool_get_bars(stack, symbol="sh000001"))["error_type"] == "instrument_mismatch"
    with pytest.raises(ValueError, match="市场"):
        tool_compute_ma(stack, symbol="sh000001", periods="2")
    batch = json.loads(tool_batch_get_bars(stack, symbols="sh000001,sz000001"))
    assert set(batch["errors"]) == {"sh000001"} and set(batch["results"]) == {"sz000001"}


@pytest.mark.parametrize("scope", [["SH000001", "SZ000001"], ["SZ000001", "SH000001"]])
def test_research_evidence_uses_market_not_scope_order(scope):
    from datetime import date
    from trade_compass_agent.ops.research_evidence import observations

    payload = json.loads(tool_get_bars(stack_for([]), symbol="000001"))
    rows = [{"tool": "get_bars", "payload": payload}]
    today = date(2025, 1, 2)
    facts, _ = observations(rows, scope, today)
    assert [item["symbol"] for item in facts] == ["SZ000001"] * 2
    assert not observations(rows, ["SH000001"], today)[0]
    payload["instrument"]["instrument_id"] = "SH:000001"
    assert not observations(rows, scope, today)[0]


def test_scoped_bars_reject_wrong_default_market_before_provider(tmp_path):
    from trade_compass_agent.config import AppConfig
    from trade_compass_agent.runtime.tools.registry import ToolRegistry

    calls = []
    stack = stack_for(calls)
    stack.config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    registry = ToolRegistry(stack)
    registry.allowed_symbols = frozenset({"SH000001"})
    assert "error" in json.loads(registry.execute("get_bars", {"symbol": "000001"}))
    assert "error" in json.loads(registry.execute("get_bars", {"symbol": "SZ000001"}))
    assert not calls
    for sym in ("sh000001", "000001.SH"):
        assert json.loads(registry.execute("get_bars", {"symbol": sym}))["price_unit"] == "index_points"
    assert calls == ["sh000001", "000001.SH"]


@pytest.mark.parametrize("symbol", ["600036.SH", "sz000002", "bj920001", "sh000001"])
def test_receipt_identifier_round_trips_through_market_tools(symbol):
    from trade_compass_agent.data.providers import split_symbol

    stack = stack_for([])
    original = json.loads(tool_get_bars(stack, symbol=symbol))["instrument"]
    key = original["instrument_id"]
    assert split_symbol(key) == split_symbol(symbol)
    assert json.loads(tool_get_bars(stack, symbol=key))["instrument"] == original
    assert json.loads(tool_compute_ma(stack, symbol=key, periods="2"))["instrument"] == original
    assert json.loads(tool_batch_get_bars(stack, symbols=key))["results"][key]["instrument"] == original
    if key == "SH:000001":
        assert json.loads(tool_get_bars(stack_for([], wrong=True), symbol=key))["error_type"] == "instrument_mismatch"
