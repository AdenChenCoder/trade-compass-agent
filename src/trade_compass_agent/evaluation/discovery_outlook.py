"""Dated, unresolved issuer guidance. Independent of both new filings today and forecast outcomes."""
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from statistics import median
from typing import Literal, NamedTuple

from pydantic import Field, model_serializer, model_validator
import requests

from trade_compass_agent.evaluation import discovery_expectations as estimates, discovery_repricing as prices
from trade_compass_agent.evaluation import discovery_quarter as quarters
from trade_compass_agent.evaluation import discovery_recurring as adjusted
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_shadow import FINANCE, _numeric
from trade_compass_agent.evaluation.discovery_valuation import _Data
from trade_compass_agent.llm.providers import check_execution_active
from trade_compass_agent.ops.trading_calendar import prev_trading_day


class Inputs(NamedTuple):
    period: date
    finance: dict
    history: dict
    bases: dict | None = None
    scan_recurring: bool = False


class Difference(_Data):
    direction: Literal["ahead", "behind", "level"]
    excess_pp: float = Field(strict=True)


def difference(issuer, median):
    """One rounding operation after subtraction, shared by the screen, study and reader."""
    excess = round(issuer-median, 2)
    return Difference(direction="ahead" if excess > 0 else "behind" if excess < 0 else "level",
                      excess_pp=excess or 0.)


class Signal(_Data):
    subject: str = Field(min_length=1)
    board: str = Field(min_length=1)
    period: date
    first_seen: date
    issued: date
    low: float = Field(strict=True)
    high: float = Field(strict=True)
    previous: float | None = Field(default=None, strict=True)
    quarter: quarters.Quarter | None = None
    recurring: adjusted.Recurring | None = None
    before: date
    price_pct: float | None = Field(default=None, strict=True)
    peer_pct: float | None = Field(default=None, strict=True)
    peers: int = Field(default=0, ge=0, strict=True)
    gap: Literal["missing_quote_window", "before_quote_window", "missing_session", "quote_version_mismatch",
                 "classification", "missing_quote_or_shares", "share_base_changed", "price_basis_changed",
                 "thin_peer_sample"] | None = None

    @model_validator(mode="after")
    def linked(self):
        if self.recurring and (self.subject, self.period, self.issued) != (
                self.recurring.subject, self.recurring.period, self.recurring.issued):
            raise ValueError("unbound adjusted guidance")
        if self.quarter and not self.quarter.matches(self.subject, self.period, self.low, self.high):
            raise ValueError("unbound quarterly interval")
        if (self.low > self.high or self.first_seen > self.issued or self.before != prev_trading_day(self.first_seen)
                or (self.period.month, self.period.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}
                or (self.gap is None) != (self.peers >= 5 and self.price_pct is not None and self.peer_pct is not None)
                or (self.gap is not None and (self.peer_pct is not None or self.price_pct is not None))
                or (self.gap == "thin_peer_sample" and self.peers >= 5)
                or (self.gap not in {None, "thin_peer_sample"} and self.peers)):
            raise ValueError("unbound forecast comparison")
        return self

    @model_serializer(mode="wrap")
    def original_shape(self, handler):
        # Inserting a null would also change old screen hashes and signed comparisons.
        data = handler(self)
        if self.quarter is None:
            data.pop("quarter", None)
        if self.recurring is None:
            data.pop("recurring", None)
        return data

    def document(self, *, compare):
        raw = self.model_dump(mode="json")
        if compare and self.gap is None:
            raw["issuer_return_pct"] = raw.pop("price_pct")
            raw["other_peers_median_return_pct"] = raw.pop("peer_pct")
            raw["relative"] = difference(self.price_pct, self.peer_pct).model_dump()
        return raw


class Panel(_Data):
    day: date
    period: date
    status: Literal["observed", "unavailable", "execution_failed"]
    cause: str | None = None
    sources: dict[str, str] = Field(default_factory=dict)
    counts: dict[str, int] = Field(default_factory=dict)
    rows: dict[str, Signal] = Field(default_factory=dict)

    @model_validator(mode="after")
    def linked(self):
        if any(r.quarter and (r.quarter.baseline != self.period or r.quarter.visible >= self.day)
               for r in self.rows.values()):
            raise ValueError("quarter outside forecast baseline")
        if "recurring" in self.sources or any(r.recurring for r in self.rows.values()):
            if (self.sources.get("recurring") != adjusted.digest(self.rows)
                    or any(not r.recurring for r in self.rows.values()) or "quarters" not in self.sources):
                raise ValueError("mismatched adjusted guidance")
        if "quarters" in self.sources or any(r.quarter for r in self.rows.values()):
            if self.sources.get("quarters") != _quarter_digest(self.rows):
                raise ValueError("mismatched quarter evidence")
        if ((self.status == "observed") != (not self.cause) or self.period >= self.day
                or (self.period.month, self.period.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}
                or (self.status != "observed" and self.rows)
                or (self.status == "observed" and not {"guidance", "reports"} <= self.sources.keys())
                or any(k != r.subject or r.issued >= self.day or not self.period <= r.period <= self.day
                       or (self.day-r.first_seen).days > 365 for k, r in self.rows.items())):
            raise ValueError("unbound forecast survey")
        return self


def _quarter_digest(rows):
    return _hash({k: r.quarter.model_dump(mode="json") for k, r in rows.items() if r.quarter})


def bound(raw, code, board, day):
    if "relative" in raw:
        values = dict(raw)
        del values["relative"]
        values["price_pct"] = values.pop("issuer_return_pct", None)
        values["peer_pct"] = values.pop("other_peers_median_return_pct", None)
        row = Signal.model_validate(values)
        checked = Difference.model_validate(raw["relative"])
        if row.gap or checked != difference(row.price_pct, row.peer_pct) or raw != row.document(compare=True):
            raise ValueError("inconsistent issuer comparison")
    else:
        row = Signal.model_validate(raw)
    if (row.subject != code or row.board != board or row.issued >= day or row.period > day
            or row.quarter and row.quarter.visible >= day
            or (day-row.first_seen).days > 365):
        raise ValueError("forecast from different observation")
    return row


def _guidance(period, day):
    from trade_compass_agent.evaluation.discovery_survey import _rows
    return _rows(estimates.GUIDANCE,
                 "SECUCODE,REPORT_DATE,NOTICE_DATE,PREDICT_FINANCE_CODE,PREDICT_AMT_LOWER,PREDICT_AMT_UPPER,PREYEAR_SAME_PERIOD",
                 f"""(REPORT_DATE>='{period}')(PREDICT_FINANCE_CODE="004")(NOTICE_DATE<'{day}')""",
                 "SECURITY_CODE,REPORT_DATE,NOTICE_DATE", ("SECUCODE", "REPORT_DATE", "NOTICE_DATE"))


def _issued(inputs, first, day, recent, periods):
    """Reuse the baseline and recent survey. Only fill a disjoint gap between the two."""
    from trade_compass_agent.evaluation.discovery_survey import _rows
    baseline = inputs.period
    known = {}
    for code, row in inputs.finance.items():
        if code != row["SECUCODE"] or row["REPORTDATE"][:10] != str(baseline):
            raise ValueError("invalid financial coverage")
        if row.get("NOTICE_DATE") and str(baseline) <= row["NOTICE_DATE"][:10] < str(day):
            known[code] = baseline
    earlier = [period for period in periods if baseline < period < first]
    extra = []
    if earlier:
        extra = _rows(FINANCE, "SECUCODE,REPORTDATE,NOTICE_DATE",
                      f"(REPORTDATE>='{min(earlier)}')(NOTICE_DATE<'{first}')",
                      "SECURITY_CODE,REPORTDATE", ("SECUCODE", "REPORTDATE"))
    for rows, start, end in ((extra, baseline, first), (recent, first, day)):
        for row in rows:
            code = row["SECUCODE"]
            issued = date.fromisoformat(row["NOTICE_DATE"][:10])
            period = date.fromisoformat(row["REPORTDATE"][:10])
            if not start <= issued < end or period > issued:
                raise ValueError("unbound statement status")
            known[code] = max(period, known.get(code, date.min))
    return known


def _relative(history, groups, cache, code, board, before, day):
    """Same event window, same industry, no self-inclusion and no positive-PE selection bias."""
    if not history:
        return dict(gap="missing_quote_window")
    if before < min(history):
        return dict(gap="before_quote_window")
    key = before, board
    if key not in cache:
        dates = [day]
        while dates[-1] > before:
            dates.append(prev_trading_day(dates[-1]))
        if not set(dates) <= history.keys() or dates[-1] != before:
            return dict(gap="missing_session")
        values, gaps = {}, {}
        for ticker, quote in groups[board].items():
            chain = [history[d].get(ticker) for d in dates]
            reason = prices.price_gap(quote, chain)
            if reason:
                gaps[ticker] = reason
            else:
                values[ticker] = 100*(chain[0]["CLOSE_PRICE"]/chain[-1]["CLOSE_PRICE"]-1)
        cache[key] = values, gaps
    values, gaps = cache[key]
    if code not in values:
        return dict(gap=gaps[code])
    others = [r for k, r in values.items() if k != code]
    if len(others) < 5:
        return dict(gap="thin_peer_sample", peers=len(others))
    return dict(price_pct=values[code], peer_pct=median(others), peers=len(others))


def assemble(inputs, day, market, raw, known):
    groups, unpaired, counts = defaultdict(dict), defaultdict(list), Counter()
    for code, quote in market.items():
        if quote["SECUCODE"] != code or quote["TRADE_DATE"][:10] != str(day):
            raise ValueError("unbound terminal quote")
        if quote["BOARD_NAME"] and _numeric(quote["CHANGE_RATE"]) and quote["CHANGE_RATE"] >= -100 and (
                _numeric(quote["CLOSE_PRICE"]) and quote["CLOSE_PRICE"] > 0):
            groups[quote["BOARD_NAME"]][code] = quote
    for r in raw:
        code = r["SECUCODE"]
        period, notice = (date.fromisoformat(r[k][:10]) for k in ("REPORT_DATE", "NOTICE_DATE"))
        if (period < inputs.period or notice >= day or r["PREDICT_FINANCE_CODE"] != "004"):
            raise ValueError("unbound guidance cohort")
        if period > day:
            counts["period_open"] += 1
        elif (day-notice).days > 365:
            counts["outside_history"] += 1
        elif period <= known.get(code, date.min):
            counts["already_issued"] += 1
        elif code not in groups.get(market.get(code, {}).get("BOARD_NAME"), {}):
            counts["outside_market"] += 1
        else:
            unpaired[(code, period)].append(r)
    selected, cache = {}, {}
    for (code, period), records in sorted(unpaired.items()):
        check_execution_active()
        if code in selected:
            counts["overlapping_periods"] += 1
            continue
        current = estimates.guidance(records, code, day, False)
        latest = max(records, key=lambda r: r["NOTICE_DATE"])
        if not current["ranges"] or current["ranges"][0][1] != latest["NOTICE_DATE"][:10]:
            counts["ambiguous_range"] += 1
            continue
        _, issued, lo, hi = current["ranges"][0]
        start = min(date.fromisoformat(r["NOTICE_DATE"][:10]) for r in records)
        before = prev_trading_day(start)
        board = market[code]["BOARD_NAME"]
        prior = latest["PREYEAR_SAME_PERIOD"]
        if not _numeric(prior):
            counts["missing_previous"] += 1
            prior = None
        comparison = _relative(inputs.history, groups, cache, code, board, before, day)
        if comparison.get("gap"):
            counts[comparison["gap"]] += 1
        part = quarters.derive((inputs.bases or {}).get(code), code, period, day, lo, hi)
        selected[code] = Signal(subject=code, board=board, period=period, first_seen=start, issued=issued,
                                low=lo, high=hi, previous=prior, quarter=part, before=before, **comparison)
    sources = dict(guidance=_hash(raw), reports=_hash({k: str(v) for k, v in known.items()}))
    if inputs.bases is not None:
        sources["quarters"] = _quarter_digest(selected)
        if inputs.scan_recurring:
            adjusted.attach(selected, day, sources)
    return Panel(day=day, period=inputs.period, status="observed", rows=selected, counts=counts, sources=sources)


def capture(inputs, first, day, market, recent):
    from trade_compass_agent.evaluation.discovery_survey import Unavailable
    indexed = defaultdict(list)
    try:
        raw = _guidance(inputs.period, day)
        for r in raw:
            p = date.fromisoformat(r["REPORT_DATE"][:10])
            if r["NOTICE_DATE"][:10] >= str(day) or p < inputs.period or r["PREDICT_FINANCE_CODE"] != "004":
                raise ValueError("unbound outlook range")
            indexed[p].append(r)
        known = _issued(inputs, first, day, recent, indexed)
        result = assemble(inputs, day, market, raw, known)
        return result, indexed
    except (requests.RequestException, TimeoutError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
        check_execution_active()
        status = "unavailable" if isinstance(exc, Unavailable) else "execution_failed"
        return Panel(day=day, period=inputs.period, status=status, cause=type(exc).__name__), {}


def metrics(row):
    if not row:
        return [None, None, None]
    previous = row.get("previous")

    def change(value):
        if not previous:
            return None
        base = Decimal(str(previous))
        return round(float((Decimal(str(value))-base)*100/abs(base)), 2)
    return [change(row["low"]), change(row["high"]),
            difference(row["price_pct"], row["peer_pct"]).excess_pp if row.get("peer_pct") is not None else None]


def summary(rows):
    signals = [metrics(row) for row in rows.values()]
    above = [d for low, _, d in signals if low is not None and low > 0]
    below = [d for _, high, d in signals if high is not None and high < 0]
    return [len(rows), len(above), len(below), sum(d is not None for _, _, d in signals),
            sum(d is not None and d < 0 for d in above), sum(d is not None and d > 0 for d in below)]


def conflicts(row, observed):
    key, guides = observed.get("profit_guidance", (None, {}))
    for period, issued, lo, hi in guides.get("ranges", []):
        if period == str(row.period) and issued >= str(row.issued) and (issued, lo, hi) != (str(row.issued), row.low, row.high):
            yield key
    if any(p == str(row.period) and d >= str(row.issued) for p, d, _ in guides.get("gaps", [])):
        yield key
    key, statements = observed.get("financials", (None, {}))
    if (statements.get("issued_through") or "") >= str(row.period):
        yield key
    key, path = observed.get("price_path", (None, {}))
    if row.price_pct is not None:
        # A shorter second history cannot disprove a comparable frozen window.
        if path.get("closes"):
            day = date.fromisoformat(path["closes"][0][0])
            path = estimates.response(path["closes"], str(row.first_seen), day)
        if (path.get("gap") in {"quote_version_mismatch", "price_basis_changed", "share_base_changed"}
                or ("window_pct" in path and abs(path["window_pct"]-row.price_pct) > 1e-8)):
            yield key


PROMPT = """
release_survey.outlook 是按观察日前可见公告筛选的待核预告，覆盖计划基期以来已结束的报告期。
未查到同一或更新报告可能是资料缺口。若有多个期间，保留较早待核期。公告日期不能证明版本未变。
sectors 按行业列[待核数,下限高于上年同期,上限低于上年同期,价格可比数,前述改善中落后同行数,前述回落中领先同行数]。
issuers 各行是[期末,首份可见预告日,本次预告日,下限变化%,上限变化%,同期相对同行百分点,价格缺口]。
变化是上下限减上年同期再除以同期绝对值。同期缺失或为零则未知。相对同行按首份可见预告日前收盘至研究日，
减去剔除自身后至少五家可比同行中位数。before_quote_window 是时间不覆盖，不可当作未反应。
公司快照中的待核预告金额为累计归母元。与本日公告、实绩配对、价格窗口分开。线索不证明低估或消息导致股价变化。
可按需用 profit_guidance、financials、price_path、report_index 与原件检查预告、更正、快报、估值门槛及经营反证。
没有预告也可研究。先比较不同方向最有价值的未决问题和可取得的证据，不按线索数或固定比例分配。
历史 prior 中 pending_guidance 仅表示当时是否出现该线索。未覆盖的历史不计入该项。
"""

CONTRAST = """
test 还可用 guidance_floor_change、guidance_ceiling_change、guidance_peer_return，对应待核预告下限变化、
上限变化和披露窗口相对同行百分点。缺数据时未知。不得把累计同比当作预期收益。
"""

COMPARISON = """
待核预告中 issuer_return_pct 是公司自身区间涨跌幅，other_peers_median_return_pct 是其他可比公司涨跌幅中位数。
两者的差值见 peer_comparison，excess_pp 是带符号的百分点。ahead 领先，behind 落后，level 在显示精度下持平。
仅终局判断时必须另给顶层 peer_comparison。若依据该比较，原样填入所给对象。未用则填字符串 "unused"。
数值与方向将随行情单独列出，文字只需解释判断依据和局限，不要再转写这项比较的数字或方向。
"""
