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
