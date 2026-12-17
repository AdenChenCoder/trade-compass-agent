"""Describe observations separately from the time an API/tool returns them."""

from datetime import datetime, timezone
from enum import Enum
from zoneinfo import ZoneInfo

from trade_compass_agent.domain import Bar


class EvidenceStatus(str, Enum):
    AVAILABLE = "available"
    SAMPLE = "sample"
    SYNTHETIC = "synthetic"
    UNAVAILABLE = "unavailable"


def evidence_status(record: dict) -> EvidenceStatus:
    """Normalize producer metadata before any extraction or interpretation.

    These are protocol fields, never words searched in a report or source text.
    A parent that is ineligible cannot be rehabilitated by a nested payload.
    Absence of a negative marker preserves legacy producers; it does not certify
    that their observations or an interpretation of them are true.
    """
    meta = record.get("_meta")
    layers = (record, meta) if isinstance(meta, dict) else (record,)
    tags = {layer[key] for layer in layers
            for key in ("source", "provider", "data_status", "status")
            if isinstance(layer.get(key), str)}
    if "sample" in tags or any(layer.get("is_sample") for layer in layers):
        return EvidenceStatus.SAMPLE
    if "synthetic" in tags or any(layer.get("is_synthetic") or layer.get("synthetic") for layer in layers):
        return EvidenceStatus.SYNTHETIC
    if (tags & {"disabled", "unavailable"}
            or any(layer.get("error") or layer.get("unavailable")
                   or layer.get("has_real_fundamentals") is False for layer in layers)):
        return EvidenceStatus.UNAVAILABLE
    return EvidenceStatus.AVAILABLE


def bars_metadata(bars: list[Bar], provider: str, timeframe: str) -> dict:
    sources = sorted({bar.source for bar in bars if bar.source})
    sample = bool({provider, *sources} & {"sample", "synthetic"})
    # These adapters normalize lots to shares. Other sources do not establish
    # a common volume unit, so consumers must not infer one from the number.
    volume_sources = set(sources) or {provider}
    volume_unit = "shares" if volume_sources <= {"tencent", "tushare"} else "unknown"
    cached = provider == "cache"
    observations = [bar.timestamp.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
                    if bar.timestamp.tzinfo is None else bar.timestamp for bar in bars]
    as_of = max(observations).isoformat() if observations else None
    adjustments = {bar.adjusted for bar in bars}
    adjusted = next(iter(adjustments)) if len(adjustments) == 1 else None
    retrieved_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return {
        "source": provider, "sources": sources, "timeframe": timeframe,
        "timestamp": retrieved_at,  # Compatibility: response generation time only.
        "retrieved_at": retrieved_at, "data_as_of": as_of,
        "origin_fetched_at": None,  # Providers do not expose this reliably.
        "timezone": "Asia/Shanghai", "adjusted": adjusted,
        "adjustment": "mixed" if len(adjustments) > 1 else (
            "adjusted" if adjusted else "unadjusted" if adjusted is False else "unknown"),
        "is_sample": sample, "is_cached": cached,
        "volume_unit": volume_unit,
        "freshness": "sample" if sample else "cached" if cached else "historical" if bars else "unknown",
    }


def bar_identity(symbol: str, bars: list[Bar]) -> dict:
    """Bind the whole series to one provider identity, preserving non-A-share adapters."""
    from trade_compass_agent.data import csi_index
    from trade_compass_agent.data.providers import ProviderError, infer_instrument_kind, is_index_symbol, split_symbol

    if csi_index.is_csi_symbol(symbol):
        code = csi_index.index_code(symbol)
        canonical = f"CSI:{code}"
        if any(bar.symbol != canonical or bar.source != "csindex" for bar in bars):
            raise ValueError("中证指数回执与请求标的或来源不一致")
        return {"symbol": canonical, "price_unit": "index_points",
                "instrument": {"instrument_id": canonical, "asset_type": "index", "market": "CSI",
                               "code": code, "market_inferred": False}}

    try:
        market, code = split_symbol(symbol)
    except ProviderError:
        if any(bar.symbol.strip().upper() != symbol.strip().upper() for bar in bars):
            raise ValueError("行情回执与请求标的不一致")
        return {}
    for bar in bars:
        try:
            matches = split_symbol(bar.symbol) == (market, code)
        except ProviderError:
            matches = False
        if not matches:
            raise ValueError("行情回执与请求市场或证券代码不一致")
    kind = "index" if is_index_symbol(symbol) else infer_instrument_kind(symbol).value
    identity = {"instrument_id": f"{market.upper()}:{code}", "asset_type": kind,
                "market": market.upper(), "code": code, "market_inferred": symbol.strip().isdigit()}
    result = {"instrument": identity}
    if kind == "index":
        result["price_unit"] = "index_points"
    elif identity["market_inferred"] and is_index_symbol("sh" + code):
        result["identity_warning"] = "未指定市场，按深市证券取数。若研究同码沪市指数，请显式指定交易所。"
    return result
