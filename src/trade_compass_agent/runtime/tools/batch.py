"""Batch data retrieval tools for multi-symbol scenarios.

- batch_get_bars: preferred-source prefetch, then bounded parallel reads/fallbacks
- batch_get_fundamentals: configured batch API, then per-symbol fallbacks
- batch_search_news: parallel per-symbol news fetch
"""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from datetime import datetime

import requests

from trade_compass_agent.data import csi_index
from trade_compass_agent.data.metadata import bar_identity, bars_metadata
from trade_compass_agent.data.fundamentals import FundamentalsSnapshot
from trade_compass_agent.data.network import (
    extend_no_proxy_for_eastmoney,
    rate_limit_domain,
    run_with_timeout,
    short_error_message,
)
from trade_compass_agent.runtime.market_stack import MarketStack
from trade_compass_agent.runtime.tools.market import read_market_bars

logger = logging.getLogger(__name__)

_MAX_BARS_SYMBOLS = 20
_MAX_FUNDAMENTALS_SYMBOLS = 30
_MAX_NEWS_SYMBOLS = 10
_BATCH_ITEM_TIMEOUT_SECONDS = 10.0


def _parse_symbols(raw: str, max_count: int) -> list[str]:
    codes = [s.strip() for s in raw.split(",") if s.strip()]
    return codes[:max_count]


def _to_secid(symbol: str) -> str:
    """Convert A-share code to East Money secid (e.g. 600519 -> 1.600519)."""
    return f"0.{symbol}" if symbol.startswith(("0", "3")) else f"1.{symbol}"


# ---------------------------------------------------------------------------
# batch_get_bars
# ---------------------------------------------------------------------------

def tool_batch_get_bars(
    stack: MarketStack,
    *,
    symbols: str,
    timeframe: str = "1d",
    limit: int = 60,
    summary_only: bool = True,
) -> str:
    """Fetch OHLCV bars for multiple symbols in parallel.

    symbols: comma-separated stock codes, e.g. "600519,300750,000001"
    summary_only: if true, return compact per-symbol summaries instead of full bar data
    """
    codes = _parse_symbols(symbols, _MAX_BARS_SYMBOLS)
    if not codes:
        return json.dumps({"error": "no valid symbols"}, ensure_ascii=False)

    results: dict[str, dict] = {}
    errors: dict[str, str] = {}
    prefetch = getattr(stack.provider, "prefetch_bars", None)
    provider_codes = [code for code in codes if not csi_index.is_csi_symbol(code)]
    if provider_codes and callable(prefetch):
        prefetch(provider_codes, timeframe=timeframe, limit=limit, timeout=20)

    def fetch_one(sym: str) -> tuple[str, list | None, str | None]:
        try:
            if csi_index.is_csi_symbol(sym):
                # The publisher adapter already bounds its own wait.
                return sym, read_market_bars(stack, sym, timeframe=timeframe, limit=limit), None
            bars = run_with_timeout(
                lambda: stack.provider.get_bars(sym, timeframe=timeframe, limit=limit),
                _BATCH_ITEM_TIMEOUT_SECONDS, f"batch bars {sym}",
            )
            return sym, bars, None
        except Exception as exc:
            return sym, None, str(exc) if isinstance(exc, TimeoutError) else short_error_message(exc)

    workers = min(8, len(codes))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(copy_context().run, fetch_one, c): c for c in codes}
        for fut in as_completed(futures):
            sym, bars, err = fut.result()
            if err or not bars:
                errors[sym] = err or "no data"
                continue
            try:
                identity = bar_identity(sym, bars)
            except ValueError as exc:
                errors[sym] = str(exc)
                continue
            provider_name = "csindex" if csi_index.is_csi_symbol(sym) else getattr(stack.provider, "name", "unknown")
            if summary_only:
                latest = bars[-1]
                metadata = bars_metadata(bars, provider_name, timeframe)
                if provider_name in {"chain", "unknown"}:
                    # Shared last_resolved_provider can belong to another batch
                    # worker. Bar sources prove origin, not cache traversal.
                    metadata["is_cached"] = None
                if provider_name == "csindex" and len(bars) == 1:
                    change_pct = None  # An opening level cannot establish the previous close.
                else:
                    prev_close = bars[-2].close if len(bars) >= 2 else latest.open
                    change_pct = round((latest.close - prev_close) / prev_close * 100, 2) if prev_close else 0
                results[sym] = {
                    **identity,
                    "close": latest.close,
                    "change_pct": change_pct,
                    "high": max(b.high for b in bars[-5:]),
                    "low": min(b.low for b in bars[-5:]),
                    "high_low_basis": "recent_5_bars",
                    "range_bars": min(5, len(bars)),
                    "last_bar": {"open": latest.open, "high": latest.high, "low": latest.low,
                                 "close": latest.close, "volume": latest.volume},
                    "_meta": metadata,
                    "volume": latest.volume,
                    "date": latest.timestamp.strftime("%Y-%m-%d"),
                    "bars_count": len(bars),
                    "as_of": latest.timestamp.isoformat(),
                    "source": latest.source,
                    "adjusted": latest.adjusted,
                }
            else:
                tail = bars[-min(limit, 30):]
                results[sym] = {
                    **identity,
                    "bars_count": len(bars),
                    "returned_count": len(tail),
                    "bars_truncated": len(tail) < len(bars),
                    "_meta": bars_metadata(bars, provider_name, timeframe),
                    "as_of": bars[-1].timestamp.isoformat(),
                    "source": bars[-1].source,
                    "adjusted": bars[-1].adjusted,
                    "bars": [
                        {
                            "date": b.timestamp.strftime("%Y-%m-%d"),
                            "O": b.open, "H": b.high, "L": b.low, "C": b.close,
                            "V": b.volume,
                        }
                        for b in tail
                    ],
                }

    return json.dumps(
        {
            "timeframe": timeframe,
            "summary_only": summary_only,
            "count": len(results),
            "results": results,
            **({"errors": errors} if errors else {}),
        },
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# batch_get_fundamentals  (native East Money ulist.np/get)
# ---------------------------------------------------------------------------

_ULIST_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
_ULIST_FIELDS = "f2,f3,f12,f14,f116,f117,f127,f162,f167"
_ULIST_FIELD_MAP = {
    "f12": "symbol",
    "f14": "name",
    "f2": "price",
    "f3": "change_pct",
    "f116": "total_market_cap",
    "f117": "float_market_cap",
    "f127": "industry",
    "f162": "pe_ttm",
    "f167": "pb",
}


def _fetch_ulist_batch(secids: list[str]) -> list[dict] | None:
    """One HTTP call to East Money ulist for multiple secids."""
    extend_no_proxy_for_eastmoney()
    rate_limit_domain(_ULIST_URL)
    params = {
        "fltt": "2",
        "secids": ",".join(secids),
        "fields": _ULIST_FIELDS,
    }
    try:
        resp = requests.get(
            _ULIST_URL,
            params=params,
            timeout=8,
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.eastmoney.com"},
            proxies={"http": None, "https": None},
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.warning("ulist batch failed: %s", short_error_message(exc))
        return None

    diff = (data.get("data") or {}).get("diff")
    if not diff:
        return None

    rows: list[dict] = []
    for item in diff:
        row = {}
        for field_key, name in _ULIST_FIELD_MAP.items():
            val = item.get(field_key)
            if val == "-" or val is None:
                row[name] = None
            elif isinstance(val, (int, float)) and name in ("pe_ttm", "pb", "change_pct"):
                row[name] = round(float(val), 2)
            elif isinstance(val, (int, float)):
                row[name] = val
            else:
                row[name] = val
        rows.append(row)
    return rows


def _fallback_fundamentals(stack: MarketStack, codes: list[str], *, provider=None) -> dict[str, dict]:
    """Parallel per-symbol fallback via existing ChainFundamentalsProvider."""
    results: dict[str, dict] = {}

    def fetch_one(sym: str):
        def fetch():
            bars = stack.provider.get_bars(sym, timeframe="1d", limit=120)
            return (provider or stack.fundamentals_provider).get_snapshot(sym, bars=bars)

        try:
            snap = run_with_timeout(fetch, _BATCH_ITEM_TIMEOUT_SECONDS, f"batch fundamentals {sym}")
            return sym, {
                "symbol": sym,
                "pe_ttm": snap.pe_ttm,
                "pb": snap.pb,
                "total_market_cap": snap.market_cap,
                "industry": snap.industry,
                "provider": snap.provider_name,
                "roe": getattr(snap, "roe", None),
                "as_of": getattr(snap, "as_of", None),
                "notes": list(getattr(snap, "notes", ())),
            }, None
        except Exception as exc:
            return sym, None, short_error_message(exc)

    workers = min(6, len(codes))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fetch_one, c) for c in codes]
        for fut in as_completed(futures):
            sym, data, err = fut.result()
            if data:
                results[sym] = data
            else:
                results[sym] = {"symbol": sym, "error": err or "no data"}
    return results


def _fundamentals_payload(source: str, results: dict[str, dict], warnings: list[str] | None = None) -> str:
    notices = list(warnings or [])
    missing = []
    for symbol, result in results.items():
        snapshot = FundamentalsSnapshot(
            symbol=symbol, pe_ttm=result.get("pe_ttm"), pb=result.get("pb"),
            market_cap=result.get("total_market_cap"), roe=result.get("roe"),
            industry=result.get("industry"), provider_name=result.get("provider", source),
            as_of=result.get("as_of"), notes=tuple(result.get("notes") or ()),
        )
        result.update(pe_ttm=snapshot.pe_ttm, pb=snapshot.pb,
                      total_market_cap=snapshot.market_cap, roe=snapshot.roe,
                      industry=snapshot.industry, provider=snapshot.provider_name,
                      as_of=snapshot.as_of, notes=list(snapshot.notes),
                      has_real_fundamentals=snapshot.has_real_fundamentals,
                      data_status=snapshot.data_status)
        if "float_market_cap" in result:
            result["float_market_cap"] = FundamentalsSnapshot(
                symbol=symbol, market_cap=result["float_market_cap"],
            ).market_cap
        if not snapshot.has_real_fundamentals:
            missing.append(symbol)
    if missing:
        notices.append(f"以下标的未取得真实基本面数据：{'、'.join(missing)}。")
    return json.dumps({"source": source, "count": len(results),
                       "timestamp": datetime.now().isoformat(timespec="seconds"), "results": results,
                       **({"warnings": notices} if notices else {})}, ensure_ascii=False)


def tool_batch_get_fundamentals(stack: MarketStack, *, symbols: str) -> str:
    """Fetch fundamentals (PE, PB, market cap, industry) for multiple symbols.

    Uses the configured preferred source, then free batch/per-symbol fallbacks.
    symbols: comma-separated stock codes, e.g. "600519,300750,000001"
    """
    codes = _parse_symbols(symbols, _MAX_FUNDAMENTALS_SYMBOLS)
    if not codes:
        return json.dumps({"error": "no valid symbols"}, ensure_ascii=False)

    chain = getattr(stack.fundamentals_provider, "providers", [])
    preferred = chain[0] if chain else None
    fetch_batch = getattr(preferred, "get_snapshots", None)
    if getattr(preferred, "name", None) == "tushare" and callable(fetch_batch):
        from trade_compass_agent.data.fundamentals import ChainFundamentalsProvider
        results = {}
        warnings = []
        try:
            for symbol, snap in fetch_batch(codes).items():
                results[symbol] = {"symbol": symbol, "pe_ttm": snap.pe_ttm, "pb": snap.pb,
                                   "total_market_cap": snap.market_cap, "industry": snap.industry,
                                   "provider": snap.provider_name, "roe": snap.roe,
                                   "as_of": snap.as_of, "notes": list(snap.notes)}
        except Exception as exc:
            warnings.append(f"Tushare: {short_error_message(exc)}")
        missing = [c for c in codes if c not in results]
        rows = _fetch_ulist_batch([_to_secid(c) for c in missing]) if missing else []
        for row in rows or []:
            symbol = str(row.get("symbol") or "")
            if symbol in missing:
                results[symbol] = {**row, "provider": "eastmoney_ulist_batch"}
        missing = [c for c in codes if c not in results]
        if missing:
            results.update(_fallback_fundamentals(stack, missing, provider=ChainFundamentalsProvider(chain[1:])))
        return _fundamentals_payload("configured_chain", results, warnings)

    secids = [_to_secid(c) for c in codes]
    rows = _fetch_ulist_batch(secids)

    if rows:
        result_map: dict[str, dict] = {}
        for row in rows:
            sym = str(row.get("symbol") or "")
            if sym in codes:
                result_map[sym] = row
        missing = [c for c in codes if c not in result_map]
        if missing:
            fallback = _fallback_fundamentals(stack, missing)
            result_map.update(fallback)
        return _fundamentals_payload("eastmoney_ulist_batch", result_map)

    logger.info("ulist batch unavailable, falling back to parallel per-symbol fetch")
    fallback = _fallback_fundamentals(stack, codes)
    return _fundamentals_payload("fallback_parallel", fallback)


# ---------------------------------------------------------------------------
# batch_search_news
# ---------------------------------------------------------------------------

def tool_batch_search_news(stack: MarketStack, *, symbols: str, limit_per_symbol: int = 5) -> str:
    """Search recent news for multiple symbols in parallel.

    symbols: comma-separated stock codes, e.g. "600519,300750"
    limit_per_symbol: max news items per symbol (default 5)
    """
    from trade_compass_agent.runtime.tools.search import tool_search_stock_news

    codes = _parse_symbols(symbols, _MAX_NEWS_SYMBOLS)
    if not codes:
        return json.dumps({"error": "no valid symbols"}, ensure_ascii=False)

    results: dict[str, list] = {}
    errors: dict[str, str] = {}

    def fetch_news(sym: str):
        try:
            raw = run_with_timeout(
                lambda: tool_search_stock_news(stack, symbol=sym, limit=limit_per_symbol),
                timeout=8.0,
                description=f"search-news:{sym}",
            )
            parsed = json.loads(raw)
            if error := parsed.get("error"):
                return sym, None, short_error_message(RuntimeError(str(error)))
            items = parsed.get("news", parsed.get("articles"))
            if not isinstance(items, list):
                raise ValueError("新闻来源返回格式不完整")
            compact = []
            for item in items[:limit_per_symbol]:
                published_at = item.get("published_at") or item.get("time") or item.get("date") or ""
                compact.append({"title": item.get("title", ""), "date": published_at, "published_at": published_at,
                                "source": item.get("source", ""), "url": item.get("url", "")})
            return sym, compact, None
        except Exception as exc:
            return sym, None, short_error_message(exc)

    workers = min(4, len(codes))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fetch_news, c): c for c in codes}
        for fut in as_completed(futures):
            sym, items, err = fut.result()
            if err:
                errors[sym] = err
            else:
                results[sym] = items or []

    return json.dumps(
        {
            "count": len(results),
            "limit_per_symbol": limit_per_symbol,
            "results": results,
            **({"errors": errors} if errors else {}),
        },
        ensure_ascii=False,
    )
