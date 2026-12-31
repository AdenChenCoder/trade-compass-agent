"""Public analyst publications. Report identity, price targets and EPS are distinct."""
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from math import isfinite
import re

import requests

from trade_compass_agent.data.network import rate_limit_domain


REPORTS = "https://reportapi.eastmoney.com/report/list"
VENUES = {"SH": "SHANGHAI", "SZ": "SHENZHEN", "BJ": "BEIJING"}
MARKET = "MARKET"
_SUFFIX = {venue: suffix for suffix, venue in VENUES.items()}
PAGE_SIZE = 20


def fetch_page(code: str, start: date | None = None, through: date | None = None,
               page: int = 1, size: int = PAGE_SIZE) -> dict:
    """One page, no redirects or implicit page turns. An undated page is for recent searches."""
    if code == MARKET:
        if not start or not through:
            raise ValueError("market publications require an explicit date range")
    elif not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", code):
        raise ValueError("invalid issuer")
    if (start is None) != (through is None) or (start is not None and start > through):
        raise ValueError("invalid publication window")
    if any(type(v) is not int or v < 1 for v in (page, size)):
        raise ValueError("invalid publication page")
    params = dict(industryCode="*", qType=0, pageNo=page, pageSize=size, code="*" if code == MARKET else code[:6],
                  beginTime=str(start or ""), endTime=str(through or ""))
    rate_limit_domain(REPORTS)
    with requests.get(REPORTS, params=params, headers={"Referer": "https://data.eastmoney.com/"},
                      timeout=8, allow_redirects=False, stream=True) as response:
        if response.status_code != 200:
            raise requests.HTTPError("unexpected analyst response")
        raw = bytearray()
        for chunk in response.iter_content(16384):
            raw.extend(chunk)
            if len(raw) > 256000:
                raise ValueError("oversized analyst response")
    return json.loads(raw)


def _page(payload, page, size):
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("missing analyst page")
    for name in ("pageNo", "TotalPage", "size", "hits"):
        if type(payload.get(name)) is not int or payload[name] < 0:
            raise ValueError("invalid analyst page metadata")
    hits = payload["hits"]
    rows = payload["data"]
    pages = (hits + size - 1) // size
    if (payload["pageNo"] != page or payload["TotalPage"] != pages or not 1 <= page <= max(1, pages)
            or payload["size"] != len(rows) or len(rows) != min(size, hits - (page - 1) * size)):
        raise ValueError("incomplete analyst page")
    if any(not isinstance(r, dict) for r in rows):
        raise ValueError("invalid analyst publication")
    return rows


def bound_page(payload, code, page, size=PAGE_SIZE):
    """Reject ambiguous metadata, holes and records for other markets, even for an empty result."""
    rows = _page(payload, page, size)
    if any(r.get("stockCode") != code[:6] or r.get("market") != VENUES[code[-2:]] for r in rows):
        raise ValueError("unbound analyst publication")
    return rows


def point_target(row: dict) -> str:
    """A range, a missing endpoint or an EPS field cannot supply a point target."""
    high, low = (str(row.get(name, "")).strip() for name in ("indvAimPriceT", "indvAimPriceL"))
    if not all(re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", v) for v in (high, low)):
        return ""
    try:
        if isfinite(float(high)) and Decimal(high) == Decimal(low) > 0:
            return high
    except (InvalidOperation, ValueError, OverflowError):
        pass
    return ""


def _eps(row, year):
    values = {}
    for offset, name in enumerate(("predictThisYearEps", "predictNextYearEps", "predictNextTwoYearEps")):
        value = row.get(name)
        if value is None or value == "":
            continue
        if isinstance(value, bool) or not isfinite(float(value)):
            raise ValueError("invalid analyst EPS")
        values[str(year + offset)] = float(value)
    return values


def _issuer(row, data, symbols):
    ticker = row["stockCode"]
    if not re.fullmatch(r"[0-9]{6}", ticker) or row["market"] not in _SUFFIX:
        raise ValueError("invalid market publication")
    subject = ticker + "." + _SUFFIX[row["market"]]
    if ticker not in symbols:
        return None
    if subject not in data or data[subject]["today"].get("SECUCODE", subject) != subject:
        raise ValueError("publication does not match the observed venue")
    return subject


def publications(payload, code, start, through, page, year, previous, *, market=None):
    """Preserve revisions as separate publications, including different calls by the same institution."""
    if (code == MARKET) != (market is not None):
        raise ValueError("missing or unexpected market scope")
    raw = _page(payload, page, PAGE_SIZE) if market is not None else bound_page(payload, code, page)
    if not raw:
        return dict(gap="no_reports", start=str(start), through=str(through))
    base = str(payload.get("currentYear") or "")
    base_year = int(base) if re.fullmatch(r"[1-9][0-9]{3}", base) else None
    symbols = {c[:6] for c in market} if market is not None else set()
    seen, excluded = set(), []
    last = str(through)
    for earlier in previous:
        if (earlier["base_year"], earlier["hits"]) != (base_year, payload["hits"]):
            raise ValueError("publication set changed")
        seen.update(sha256(row["id"].encode()).hexdigest() for row in earlier["rows"])
        if market is not None:
            seen.update(earlier["outside_digests"])
            last = earlier["last_published"]
        else:
            last = earlier["rows"][-1]["published"]
    rows = []
    for row in raw:
        report, org = row["infoCode"], row["orgCode"]
        published = row["publishDate"][:10]
        if not re.fullmatch(r"AP[0-9]+", report) or not re.fullmatch(r"[0-9]+", org):
            raise ValueError("invalid analyst identity")
        identity = sha256(report.encode()).hexdigest()
        if (identity in seen
                or str(date.fromisoformat(published)) != published or not str(start) <= published <= last):
            raise ValueError("unbound analyst publication")
        seen.add(identity)
        last = published
        if market is not None and not (subject := _issuer(row, market, symbols)):
            # Check *all* pages for drift, including rows excluded from the research universe.
            excluded.append(identity)
            continue
        # The vendor rolls the column names when the calendar year changes. Do not infer a
        # fiscal year from publication date or include actual earnings added retrospectively.
        rows.append(dict(id=report, org_id=org, org=str(row.get("orgSName") or "").strip(), published=published,
                         title=str(row.get("title") or "").strip(), target_price=point_target(row),
                         eps=_eps(row, year) if year == base_year else {}))
        if market is not None:
            rows[-1]["subject"] = subject
    result = dict(start=str(start), through=str(through), page=page, hits=payload["hits"], base_year=base_year,
                  next_page=page+1 if page < payload["TotalPage"] else None, rows=rows,
                  basis="按发布日期回溯，缺少历史入库时刻，记录可能修订。EPS 按数据源财年列示，元/股。"
                        "同一机构可有多篇，样本不能代表一致预期。空目标价表示无明确单点。")
    if year != base_year:
        result["eps_gap"] = "ambiguous_forecast_year"
    if market is not None:
        result.update(outside=len(excluded), outside_digests=excluded, last_published=last)
    return result
