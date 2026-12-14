"""Bounded, reproducible note validation. No model-generated Python or eval."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from pydantic import Field, model_validator

from trade_compass_agent.bots.models import Contract
from trade_compass_agent.bots.store import digest
from trade_compass_agent.data.metadata import bars_metadata
from trade_compass_agent.data.quality import DataQualityLayer
from trade_compass_agent.evaluation.research import BreakoutParameters, ResearchRequest, ResearchStore, StrategyDefinition, run_strategy_research


class ExperimentRequest(Contract):
    claim_id: str = Field(min_length=1, max_length=80)
    source_id: str = Field(min_length=1, max_length=80)
    method: Literal["event_statistics", "trend_breakout"]
    symbol: str = Field(pattern=r"^[0-9]{6}$")
    limit: int = Field(250, ge=30, le=1000)
    start_date: date
    end_date: date
    condition: Literal["close_above_prior_high", "volume_above_average", "close_above_average"] = "close_above_prior_high"
    window: int = Field(20, ge=2, le=250)
    ratio: float = Field(1.0, gt=0, le=10, allow_inf_nan=False)
    horizon: int = Field(5, ge=1, le=60)
    breakout: BreakoutParameters = Field(default_factory=BreakoutParameters)

    @model_validator(mode="after")
    def dates(self):
        if self.start_date >= self.end_date or self.end_date >= datetime.now(ZoneInfo("Asia/Shanghai")).date():
            raise ValueError("需要明确的历史起止日期，不包含未完成交易日")
        return self

    def effective_parameters(self):
        """The selected calculator owns which parameters affect this run."""
        unused = {"breakout"} if self.method == "event_statistics" else {"condition", "window", "ratio", "horizon"}
        return self.model_dump(mode="json", exclude=unused)


class ExperimentIntent(Contract):
    """Runtime-owned proposal saved before spending a new review batch."""

    id: str = Field(min_length=1, max_length=80)
    request: ExperimentRequest


def run_experiment(stack, request: ExperimentRequest, root):
    if request.method == "trend_breakout":
        isolated = replace(stack, config=replace(stack.config, data_dir=root))
        definition = StrategyDefinition(strategy_id="note-" + digest(request.model_dump(mode="json"))[:16],
                                        name="笔记突破验证", hypothesis=request.claim_id,
                                        invalidation="对照样本与成本后重新判断，不将历史表现视为未来结果",
                                        parameters=request.breakout)
        stored = ResearchStore(root).save_strategy(definition)
        result = run_strategy_research(isolated, ResearchRequest(
            strategy_id=definition.strategy_id, version=stored["version"], symbol=request.symbol,
            limit=request.limit, start_date=request.start_date, end_date=request.end_date))
        return {"method": request.method, "parameters": request.effective_parameters(),
                "is_sample": result["metadata"]["is_sample"], "result": result,
                "claim_id": request.claim_id, "source_id": request.source_id}
    bars = stack.provider.get_bars(request.symbol, timeframe="1d", limit=request.limit)
    # Bar is the provider's domain record; the requested timeframe is owned by
    # get_bars(). Adapters that also declare it must agree with that request.
    if any(b.symbol != request.symbol or getattr(b, "timeframe", "1d") != "1d" for b in bars):
        raise ValueError("行情标的或周期与验证请求不一致")
    bars = sorted((b for b in bars if b.timestamp.date() <= request.end_date), key=lambda b: b.timestamp)
    quality = DataQualityLayer().check_bars(bars)
    if not quality.ok or len(bars) < request.window + request.horizon + 2:
        raise ValueError("有效日线不足或质量检查失败：" + "; ".join(quality.warnings))
    if len({b.timestamp.date() for b in bars}) != len(bars) or len({b.adjusted for b in bars}) != 1:
        raise ValueError("日线日期重复或复权口径混杂")
    rows = [{"date": b.timestamp.date().isoformat(), "open": b.open, "high": b.high,
             "low": b.low, "close": b.close, "volume": b.volume, "adjusted": b.adjusted,
             "source": b.source} for b in bars]
    frame = pd.DataFrame(rows)
    numbers = frame[["open", "high", "low", "close", "volume"]].to_numpy(dtype=float)
    if not np.isfinite(numbers).all() or (numbers[:, :4] <= 0).any() or (numbers[:, 4] < 0).any():
        raise ValueError("价格或成交量无效，不能补零后验证")
    if request.condition == "close_above_prior_high":
        signal = frame.close > frame.high.shift(1).rolling(request.window).max() * request.ratio
    elif request.condition == "volume_above_average":
        signal = frame.volume > frame.volume.shift(1).rolling(request.window).mean() * request.ratio
    else:
        signal = frame.close > frame.close.shift(1).rolling(request.window).mean() * request.ratio
    # Signal known after t close; enter t+1 open, observe t+1+h close.
    forward = frame.close.shift(-(request.horizon + 1)) / frame.open.shift(-1) - 1
    eligible = (frame.date >= request.start_date.isoformat()) & (frame.index >= request.window) & forward.notna()
    selected = forward[eligible & signal]
    baseline = forward[eligible]
    def stats(series):
        if len(series) == 0:
            return {"count": 0, "mean_return": None, "median_return": None, "positive_fraction": None}
        return {"count": len(series), "mean_return": float(series.mean()), "median_return": float(series.median()),
                "positive_fraction": float((series > 0).mean()), "p10": float(series.quantile(.1)), "p90": float(series.quantile(.9))}
    provider = getattr(stack.provider, "last_resolved_provider", None) or getattr(stack.provider, "name", "unknown")
    metadata = bars_metadata(bars, provider, "1d")
    return {"engine_version": "note-event-next-open-v1", "method": request.method,
            "parameters": request.effective_parameters(), "claim_id": request.claim_id, "source_id": request.source_id,
            "dataset": rows, "dataset_sha256": digest(rows), "metadata": metadata, "is_sample": metadata["is_sample"],
            "coverage": {"first_bar": rows[0]["date"], "last_bar": rows[-1]["date"], "bar_count": len(rows)},
            "events": stats(selected), "baseline": stats(baseline), "event_dates": frame.loc[eligible & signal, "date"].tolist(),
            "limitations": ["单标的探索性事件统计，样本窗口可能重叠，不能推断因果或横截面有效性。",
                            "使用下一交易日开盘至持有窗口结束收盘的理论毛收益，未扣费用，也未模拟可成交性、停牌及涨跌停。",
                            "未做参数选择校正、样本外检验和历史股票池还原。",
                            "复权数据不证明历史时点可见，需独立核实。"],
            "status": "computed" if len(selected) else "no_events"}
