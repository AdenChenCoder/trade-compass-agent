"""Dated valuation changes for choosing questions, independent of filing density."""
from collections import Counter
from datetime import date, datetime
import json
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import Field, model_validator
import requests

from trade_compass_agent.evaluation import discovery_shadow as shadow
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_valuation import _Data
from trade_compass_agent.llm.providers import check_execution_active
from trade_compass_agent.ops.trading_calendar import prev_trading_day

_COLUMNS = "SECUCODE,TRADE_DATE,CLOSE_PRICE,CHANGE_RATE,PE_TTM,TOTAL_SHARES,BOARD_NAME"
_SEALED = ("CLOSE_PRICE", "CHANGE_RATE", "PE_TTM", "BOARD_NAME")


class Move(_Data):
    board: str = Field(min_length=1)
    price: float = Field(strict=True)
    multiple: float = Field(strict=True)
    implied: float = Field(strict=True)

    def values(self):
        return [self.price, self.multiple, self.implied]


class Window(_Data):
    day: date
    first: date
    status: Literal["observed", "unavailable", "execution_failed"]
    sources: dict[date, str]
    gaps: dict[str, int] = Field(default_factory=dict)
    rows: dict[str, Move] = Field(default_factory=dict)
    failed: date | None = None
    cause: str | None = None

    @model_validator(mode="after")
    def covered(self):
        if self.first >= self.day or any(n <= 0 for n in self.gaps.values()):
            raise ValueError("invalid movement coverage")
        d = self.day
        available = set()
        while d > self.first and d != self.failed:
            available.add(d)
            d = prev_trading_day(d)
        if d < self.first or (self.failed and d != self.failed):
            raise ValueError("unaligned valuation dates")
        if self.status == "observed":
            if self.failed or self.cause:
                raise ValueError("failed valuation source")
            available.add(d)
        elif self.rows or self.gaps or not self.failed or not self.cause:
            raise ValueError("incomplete valuation failure")
        if self.sources.keys() != available:
            raise ValueError("missing valuation source")
        return self


class Unavailable(ValueError):
    pass


def _load(day):
    def page(number):
        params = dict(reportName=shadow.MARKET, columns=_COLUMNS, pageNumber=number, pageSize=6000,
                      sortColumns="SECURITY_CODE", sortTypes=1, filter=f"(TRADE_DATE='{day}')")
        shadow.rate_limit_domain(shadow.DATA)
        with requests.get(shadow.DATA, params=params, timeout=12, stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                raise requests.HTTPError("quote source unavailable")
            body = bytearray()
            for chunk in response.iter_content(32768):
                check_execution_active()
                body.extend(chunk)
                if len(body) > 4*1024*1024:
                    raise ValueError("oversized quote page")
        payload = json.loads(body)
        if payload.get("code") == 9201 and not payload.get("result"):
            raise Unavailable("no quote history")
        if payload.get("success") is not True:
            raise ValueError("quote source rejected request")
        return payload["result"]["count"], payload["result"]["data"]

    return shadow._pages(page, "SECUCODE", 6000)


def _validate(rows, day):
    fields = set(_COLUMNS.split(","))
    if not isinstance(rows, dict) or not rows or any(
            not isinstance(r, dict) or not code or r["SECUCODE"] != code or r["TRADE_DATE"][:10] != str(day)
            or not r.keys() >= fields for code, r in rows.items()):
        raise ValueError("invalid quote identity")


def _snapshot(day, root):
    check_execution_active()
    if root is None:
        rows = _load(day)
        _validate(rows, day)
        return rows, _hash(rows)
    root.mkdir(exist_ok=True, parents=True)
    path = root / f"{day}.json"
    if not path.exists():
        rows = _load(day)
        _validate(rows, day)
        data = dict(date=str(day), captured=datetime.now(shadow.ZONE).isoformat(), data=rows, digest=_hash(rows))
        with NamedTemporaryFile(dir=root, mode="w", encoding="utf8", delete=False) as f:
            json.dump(data, f, ensure_ascii=False, allow_nan=False)
        try:
            path.hardlink_to(f.name)
        except FileExistsError:
            pass
        finally:
            Path(f.name).unlink()
    record = json.loads(path.read_text(encoding="utf8"))
    if record["date"] != str(day) or _hash(record["data"]) != record["digest"]:
        raise ValueError("changed valuation snapshot")
    _validate(record["data"], day)
    return record["data"], record["digest"]


def price_gap(quote, history, *, require_pe=False):
    """Paired price responses also admit issuers with a non-positive PE."""
    latest = history[0]
    if any(not row for row in history):
        return "missing_session"
    if any(quote[k] != latest[k] for k in _SEALED):
        return "quote_version_mismatch"
    if not quote["BOARD_NAME"] or any(r["BOARD_NAME"] != quote["BOARD_NAME"] for r in history):
        return "classification"
    if any(not shadow._numeric(r[k]) or r[k] <= 0 for r in history for k in ("CLOSE_PRICE", "TOTAL_SHARES")):
        return "missing_quote_or_shares"
    if any(latest["TOTAL_SHARES"] != row["TOTAL_SHARES"] for row in history):
        return "share_base_changed"
    if require_pe and any(not shadow._numeric(r["PE_TTM"]) or r["PE_TTM"] <= 0 for r in history):
        return "nonpositive_or_missing_multiple"
    for row, old in zip(history, history[1:]):
        if (not shadow._numeric(row["CHANGE_RATE"])
                or abs(100*(row["CLOSE_PRICE"]/old["CLOSE_PRICE"]-1)-row["CHANGE_RATE"]) > .02):
            return "price_basis_changed"
    return None


def movement(quote, history):
    """Descending daily series. Do not mix bases, bridge a suspension or infer reported EPS."""
    if reason := price_gap(quote, history, require_pe=True):
        return reason
    latest, first = history[0], history[-1]
    price = latest["CLOSE_PRICE"]/first["CLOSE_PRICE"]
    multiple = latest["PE_TTM"]/first["PE_TTM"]
    return Move(board=latest["BOARD_NAME"], price=round(100*(price-1), 2), multiple=round(100*(multiple-1), 2),
                implied=round(100*(price/multiple-1), 2))


def capture(day, market, sessions, root=None, *, history=None):
    dates = [day]
    for _ in range(sessions):
        dates.append(prev_trading_day(dates[-1]))
    tables, sources = [], {}
    for d in dates:
        try:
            table, digest = _snapshot(d, root)
        except (requests.RequestException, ValueError, KeyError, TypeError, OSError, ArithmeticError) as exc:
            check_execution_active()
            status = "unavailable" if isinstance(exc, Unavailable) else "execution_failed"
            return Window(day=day, first=dates[-1], status=status, sources=sources, failed=d, cause=type(exc).__name__)
        tables.append(table)
        sources[d] = digest
    rows, gaps = {}, Counter()
    for code, quote in market.items():
        check_execution_active()
        if quote["SECUCODE"] != code or quote["TRADE_DATE"][:10] != str(day):
            raise ValueError("unbound terminal quote")
        result = movement(quote, [t.get(code) for t in tables])
        if isinstance(result, str):
            gaps[result] += 1
        else:
            rows[code] = result
    if history is not None:
        history.update(zip(dates, tables, strict=True))
    return Window(day=day, first=dates[-1], status="observed", sources=sources, rows=rows, gaps=dict(gaps))


def summary(rows, bulletins):
    divergent = [k for k, (_, pe, den) in rows.items() if den > 0 and pe < 0]
    return [len(rows), median(p for p, _, _ in rows.values()), len(divergent),
            sum(den < 0 and pe > 0 for _, pe, den in rows.values()), sum(k not in bulletins for k in divergent)]
