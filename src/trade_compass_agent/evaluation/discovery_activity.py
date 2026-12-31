"""Dated trading-value observations. No account, cost or portfolio preferences."""
from datetime import date, datetime
from statistics import median

from trade_compass_agent.data.providers import ProviderError
from trade_compass_agent.data.tencent_provider import TencentProvider, TencentRequestError
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_shadow import ZONE, _numeric
from trade_compass_agent.ops.trading_calendar import is_trading_day, prev_trading_day

SESSIONS = 20
HELP = ("证券代码/trading_activity 取截至观察日最近20个交易日未复权收盘与成交额（元），"
        "可加 /YYYY-MM-DD 指定更早交易日截止，按 previous_through 继续向前查。"
        "仅用于分析流动性，不能用作经营依据或 record_review 的资料键。")
BASIS = "按交易日、未复权收盘价（元）、成交额（元）排列。成交额不代表可成交数量或冲击成本。"


def _window(day, tool):
    if tool == "trading_activity":
        end = day
    else:
        end = date.fromisoformat(tool.partition("/")[2])
        if tool != f"trading_activity/{end}" or end >= day:
            raise ValueError("invalid historical trading window")
    if not is_trading_day(end):
        raise ValueError("not a trading day")
    dates = [end]
    for _ in range(SESSIONS-1):
        dates.append(prev_trading_day(dates[-1]))
    return dates[::-1]


def _derive(days, rows, close):
    if not isinstance(rows, list) or len(rows) != len(days):
        return dict(gap="incomplete_trading_series")
    for row, d in zip(rows, days, strict=True):
        if (not isinstance(row, list) or len(row) != 3 or row[0] != str(d)
                or any(not _numeric(x) or x <= 0 for x in row[1:])):
            return dict(gap="invalid_trading_session")
    if close is not None and close != rows[-1][1]:
        return dict(gap="quote_version_mismatch")
    return dict(start=rows[0][0], through=rows[-1][0], sessions=rows, basis=BASIS,
                previous_through=str(prev_trading_day(days[0])), median_amount_yuan=median(row[2] for row in rows))


def _read(code, tool, day, quote, latest):
    days = _window(day, tool)
    if day > latest:
        return dict(gap="unclosed_day")
    close = None
    if days[-1] == day:
        close = quote.get("CLOSE_PRICE")
        if (quote.get("price_gap") or str(quote.get("TRADE_DATE"))[:10] != str(day)
                or not _numeric(close) or close <= 0):
            return dict(gap="missing_quote")
    bars = TencentProvider().get_bars(code, limit=len(days), adjusted=False, through=days[-1])
    rows = []
    for b in bars:
        if (b.symbol != code or b.source != "tencent" or b.adjusted
                or not _numeric(b.amount) or b.amount <= 0 or not _numeric(b.volume) or b.volume <= 0
                or not b.low * b.volume - 100 <= b.amount <= b.high * b.volume + 100):
            # The provider rounds amounts to 0.01 ten-thousand yuan. Never impute from volume.
            return dict(gap="unverified_turnover")
        rows.append([str(b.timestamp.date()), b.close, round(b.amount, 2)])
    return _derive(days, rows, close)


def fetch(subject, tool, day, quote, latest):
    try:
        result = _read(subject, tool, date.fromisoformat(day), quote, latest)
        status = "unavailable" if "gap" in result else "observed"
    except ProviderError as exc:
        status = "execution_failed" if isinstance(exc, TencentRequestError) else "unavailable"
        result = dict(cause=type(exc.__cause__ or exc).__name__, gap="trading_series_unavailable")
    except (ValueError, TypeError, ArithmeticError):
        status, result = "unavailable", dict(gap="invalid_trading_window")
    return dict(source="tencent", subject=subject, as_of=day, tool=tool, captured=datetime.now(ZONE).isoformat(),
                status=status, result=result, digest=_hash(result))


def current(report, code, quote):
    """Never substitute an older read, a different closing price or a cached aggregate."""
    from trade_compass_agent.evaluation.discovery_followup import decision_receipt

    key = code + "/trading_activity"
    attempts = [a for a in report["actions"] if a["tool"] == "research_data" and a.get("key") == key]
    if not attempts:
        return dict(status="not_requested")
    if len(attempts) != 1:
        return dict(status="unverified")
    action, = attempts
    if action["status"] in ("execution_failed", "unavailable"):
        return dict(status=action["status"])
    day = report["day"]
    r = decision_receipt(dict(subject=code, source=key), day, attempts)
    if (not r or r.get("source") != "tencent" or quote.get("price_gap") or quote.get("SECUCODE") != code
            or str(quote.get("TRADE_DATE"))[:10] != day or not _numeric(quote.get("CLOSE_PRICE"))):
        return dict(status="unverified")
    days = _window(date.fromisoformat(day), r["tool"])
    verified = _derive(days, r["result"].get("sessions"), quote["CLOSE_PRICE"])
    if "gap" in verified or _hash(verified) != r["digest"]:
        return dict(status="unverified")
    return dict(status="observed", start=verified["start"], through=day, sessions=len(days),
                median_amount_yuan=verified["median_amount_yuan"])
