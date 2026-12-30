"""A new daily observation can see late filings without editing an earlier receipt."""
from datetime import date, datetime, time
import re

import requests

from trade_compass_agent.data.announcements import equity_issuers
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_shadow import ZONE


class NoticeWindowUnavailable(requests.RequestException):
    """A changing public listing may be retried before committing the observation."""


def entry_time(row):
    stamp = row.get("eiTime")
    if not isinstance(stamp, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.:][0-9]{1,6})?", stamp):
        return None
    # The exchange feed uses a colon before milliseconds.
    try:
        return datetime.fromisoformat(stamp[:19] + stamp[19:].replace(":", ".")).replace(tzinfo=ZONE)
    except ValueError:
        return None


def _version(row):
    return (row["notice_date"][:10], entry_time(row), row["title"], sorted(equity_issuers(row["codes"])))


def select(day: date, baseline, rows, captured):
    cutoff = min(captured.astimezone(ZONE), datetime.combine(day, time.max, ZONE))
    seen = baseline["notices"]
    entries, revised = {}, []
    missing = earlier = 0
    for article, row in rows.items():
        stamp = entry_time(row)
        if stamp is None:
            missing += 1
            continue
        if stamp > cutoff:
            continue
        issued = row["notice_date"][:10]
        old = seen.get(article)
        # Older day-only receipts may contain raw, later timestamps that never
        # reached the agent. Never count those as prior knowledge.
        if old and old.get("eiTime") and old["eiTime"][:10] <= baseline["day"]:
            if _version(old) == _version(row):
                continue
            revised.append(article)
        if issued < str(day):
            earlier += 1
        entries[article] = row
    window = dict(start=baseline["day"], cutoff=cutoff.isoformat(), earlier=earlier,
                  missing_time=missing, revised=len(revised))
    return dict(notices=entries, notice_window=window, notice_baseline=_hash(baseline),
                revised_notices=sorted(revised))
