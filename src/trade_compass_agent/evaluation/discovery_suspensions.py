"""Day-bound gaps in valuation quotes, independent of intraday order and alert checks."""
from datetime import datetime, time
import requests

from trade_compass_agent.data.network import rate_limit_domain
from trade_compass_agent.data.suspensions import stock_exchange
from trade_compass_agent.evaluation.discovery_shadow import DATA, _pages
from trade_compass_agent.llm.providers import check_execution_active


def _listing(day):
    def fetch(page):
        rate_limit_domain(DATA)
        response = requests.get(DATA, params=dict(
            reportName="RPT_CUSTOM_SUSPEND_DATA_INTERFACE",
            columns="SECUCODE,SECURITY_CODE,SUSPEND_START_DATE,SUSPEND_START_TIME,SUSPEND_END_TIME",
            pageNumber=page, pageSize=500, sortColumns="SECURITY_CODE,SUSPEND_START_DATE", sortTypes="1,-1",
            filter=f"""(MARKET="全部")(DATETIME='{day}')(SUSPEND_START_DATE<='{day}')"""),
            timeout=12, allow_redirects=False)
        response.raise_for_status()
        result = response.json()["result"]
        rows = result["data"]
        if not isinstance(rows, list):
            raise ValueError("missing suspension rows")
        return result["count"], [dict(r, event=(r["SECUCODE"], r["SUSPEND_START_TIME"])) for r in rows]
    return _pages(fetch, "event", 500).values()


def _active(day, rows, market):
    # This feed can include future starts, later resume dates and yesterday's
    # last suspended session. Keep only today's full-session coverage.
    opening, close = (datetime.combine(day, t) for t in (time(9, 30), time(15)))
    active = {}
    for row in rows:
        start = datetime.strptime(row["SUSPEND_START_TIME"], "%Y-%m-%d %H:%M:%S")
        if start > opening:
            continue
        if row["SUSPEND_START_DATE"] != str(start.date()) + " 00:00:00":
            raise ValueError("inconsistent suspension date")
        code, symbol = row["SECUCODE"], row["SECURITY_CODE"]
        venue = stock_exchange(symbol)
        if (venue is None and code not in market and len(symbol) == 6 and symbol.isascii() and symbol.isdigit()
                and code in (symbol+".SH", symbol+".SZ", symbol+".BJ")):
            # The combined listing also contains non-A shares.
            continue
        if not venue or code != f"{symbol}.{venue.upper()}":
            raise ValueError("inconsistent security or exchange")
        end = row["SUSPEND_END_TIME"]
        if end is not None:
            end = datetime.strptime(end, "%Y-%m-%d %H:%M:%S")
            if end <= start:
                raise ValueError("inconsistent suspension interval")
            if end < close:
                continue
        active[code] = "suspended" if end and code not in active else "unconfirmed"
    return active


def check(day, market):
    """Preserve the provider's raw numbers. A directory miss is not proof of a trade."""
    try:
        active = _active(day, _listing(day), market)
        status = "observed"
    except (requests.RequestException, OSError):
        check_execution_active()
        status, active = "execution_failed", {}
    except (ValueError, TypeError, KeyError, OverflowError):
        check_execution_active()
        status, active = "unavailable", {}

    counts = dict(suspended=0, unconfirmed=0)
    for code, quote in market.items():
        zero = quote.get("CHANGE_RATE") == 0
        if code in active:
            gap = active[code] if zero else "unconfirmed"
        elif zero and status != "observed":
            gap = "unconfirmed"
        else:
            continue
        market[code] = dict(quote, price_gap=gap)
        counts[gap] += 1
    return dict(day=str(day), status=status, **counts)
