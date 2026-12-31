"""Point-in-time statements by issuer alongside the plan's common reporting period."""
from datetime import date, datetime, time, timedelta

import requests

from trade_compass_agent.evaluation import discovery_shadow as shadow
from trade_compass_agent.evaluation.discovery_notice_window import entry_time

FIELDS = ("SECUCODE", "REPORTDATE", *shadow.STATEMENT_FIELDS.split(","))
METRICS = set(FIELDS) - {"SECUCODE", "REPORTDATE", "EITIME", "NOTICE_DATE", "UPDATE_DATE"}


class StatementsUnavailable(requests.RequestException):
    """The plan's primary dataset could not be fetched consistently."""


def routine(day):
    if day.month <= 4:
        return date(day.year - 1, 9, 30)
    if day.month <= 8:
        return date(day.year, 3, 31)
    return date(day.year, 6, 30) if day.month <= 10 else date(day.year, 9, 30)


def previous_end(day):
    return date(day.year, (day.month - 1) // 3 * 3 + 1, 1) - timedelta(days=1)


def _read(end, cache):
    # One observation only. A probing read for the next common period and the
    # eventual frozen observation must agree even during a provider update.
    if end not in cache:
        try:
            rows = shadow._report(shadow.FINANCE, end, statements=True)
            if any(r["SECUCODE"] != k or r["REPORTDATE"][:10] != str(end) for k, r in rows.items()):
                raise ValueError("inconsistent statements")
            if any(r[k] is not None and not shadow._numeric(r[k]) for r in rows.values() for k in METRICS):
                raise ValueError("inconsistent statement amounts")
            cache[end] = (rows, None)
        except shadow.EmptyReport:
            cache[end] = ({}, None)
        except (requests.RequestException, TimeoutError, KeyError, TypeError, ValueError) as exc:
            cache[end] = ({}, type(exc).__name__)
    return cache[end]


def _dates(row, end, cutoff):
    try:
        return all(end <= date.fromisoformat(row[key][:10]) <= cutoff.date()
                   for key in ("NOTICE_DATE", "UPDATE_DATE"))
    except (KeyError, TypeError, ValueError):
        return False


def _visible(row, end, cutoff):
    stamp = entry_time({"eiTime": row.get("EITIME")})
    return stamp is not None and end <= stamp.date() and stamp <= cutoff and _dates(row, end, cutoff)


def available(end, day, cutoff, cache):
    """A disclosure outside today's research inventory cannot change the common period."""
    rows, _ = _read(end, cache)
    cutoff = min(cutoff, datetime.combine(day, time.max, shadow.ZONE))
    visible = {code for code, row in rows.items() if _visible(row, end, cutoff)}
    if not visible:
        return False
    market = shadow.observation_market(day, cache)
    inventory = shadow.current_returns(dict(day=str(day), market=market), require_date=True)
    return not visible.isdisjoint(inventory)


def select(period, market, window, cache):
    """Freeze eligible provider rows only. Missing periods never imply zero earnings."""
    cutoff = datetime.fromisoformat(window["cutoff"]).astimezone(shadow.ZONE)
    recent = previous_end(cutoff.date())
    # An annual report and Q1 can both arrive in spring. Preserve the common
    # comparison period even when the first new filing moves the plan forward.
    ends = {period, routine(cutoff.date()), recent, previous_end(recent)}
    sources, tables = {}, {}
    for end in sorted(ends):
        rows, failure = _read(end, cache)
        if failure:
            if end == period:
                raise StatementsUnavailable("inconsistent common statements")
            sources[str(end)] = dict(status="execution_failed", cause=failure)
            continue
        visible = {}
        missing = 0
        for code in sorted(rows.keys() & market.keys()):
            row = rows[code]
            if _visible(row, end, cutoff):
                visible[code] = {key: row.get(key) for key in FIELDS}
            elif _dates(row, end, cutoff) and not entry_time({"eiTime": row.get("EITIME")}):
                missing += 1
        sources[str(end)] = dict(status="observed" if visible else "unavailable",
                                 count=len(visible), missing_time=missing)
        tables[str(end)] = visible
    return dict(finance=tables.pop(str(period)), supplementary=tables, statement_sources=sources)


def for_issuer(frame, code):
    cutoff = datetime.fromisoformat(frame["notice_window"]["cutoff"])
    rows = {}
    for key in sorted(frame["statement_sources"]):
        table = frame["finance"] if key == frame["period"] else frame["supplementary"].get(key, {})
        if code in table:
            row = table[code]
            end = date.fromisoformat(key)
            if (row.get("SECUCODE") != code or row["REPORTDATE"][:10] != key
                    or not _visible(row, end, cutoff)):
                raise ValueError("财报与观察资料不匹配。")
            rows[key] = row
    return rows
