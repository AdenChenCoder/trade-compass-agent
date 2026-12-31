"""Issuer-bound guidance and actuals visible before sector selection.

A projection of point-in-time public data, not evidence of an actionable price
gap. Only matched disclosures enter the projection. Keep missing and failed
sources visible, including when another fiscal period was available.
"""
from collections import Counter, defaultdict
from datetime import date, timedelta
import json
from typing import Literal

from pydantic import Field, model_validator
import requests

from trade_compass_agent.evaluation import discovery_expectations as ex
from trade_compass_agent.evaluation import discovery_outlook as outlook
from trade_compass_agent.evaluation import discovery_quarter as quarters
from trade_compass_agent.evaluation import discovery_recurring as recurring
from trade_compass_agent.evaluation import discovery_repricing as repricing
from trade_compass_agent.evaluation import discovery_shadow as shadow
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_valuation import _Data
from trade_compass_agent.llm.providers import check_execution_active
from trade_compass_agent.ops.trading_calendar import prev_trading_day


class Release(_Data):
    subject: str
    period: date
    guidance: date
    issued: date
    visible: date
    low: float = Field(strict=True, allow_inf_nan=False)
    high: float = Field(strict=True, allow_inf_nan=False)
    actual: float = Field(strict=True, allow_inf_nan=False)

    @model_validator(mode="after")
    def aligned(self):
        if (self.period.month, self.period.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}:
            raise ValueError("invalid disclosure period")
        if not (self.period <= self.issued <= self.visible and self.guidance < self.issued and self.low <= self.high):
            raise ValueError("misaligned guidance and report")
        return self


class Survey(_Data):
    day: date
    first: date
    status: Literal["observed", "unavailable", "execution_failed", "partial"]
    reports: int = Field(ge=0, strict=True)
    sources: dict[str, str]
    gaps: dict[str, str]
    matched: dict[str, Release]
    pending: outlook.Panel | None = None

    @model_validator(mode="after")
    def bound(self):
        if (self.first >= self.day or self.reports < len(self.matched)
                or self.pending and self.pending.day != self.day
                or (self.status == "observed") != (not self.gaps)
                or (self.status in ("execution_failed", "unavailable") and self.matched)
                or any(k != r.subject or not self.first <= r.issued <= r.visible < self.day
                       or str(r.period) not in self.sources or "reports" not in self.sources
                       for k, r in self.matched.items())):
            raise ValueError("unbound expectations survey")
        return self


class Unavailable(ValueError):
    pass


def _rows(report, fields, where, order, identity):
    """Check complete pages and stable issuer-period keys before accepting a scan."""
    def page(number):
        params = dict(reportName=report, columns=fields, filter=where, sortColumns=order,
                      sortTypes=",".join(["1"]*len(order.split(","))), pageSize=500, pageNumber=number)
        shadow.rate_limit_domain(shadow.DATA)
        with requests.get(shadow.DATA, params=params, stream=True, timeout=12, allow_redirects=False) as response:
            if response.status_code != 200:
                raise requests.HTTPError("report source unavailable")
            body = bytearray()
            for chunk in response.iter_content(16384):
                check_execution_active()
                body.extend(chunk)
                if len(body) > 1024*1024:
                    raise ValueError("oversized survey page")
        payload = json.loads(body)
        if number == 1 and payload.get("code") == 9201 and not payload.get("result"):
            raise Unavailable("unconfirmed empty source")
        if payload.get("success") is not True:
            raise ValueError("report source rejected request")
        result = payload["result"]
        entries = []
        for row in result["data"]:
            key = tuple(row[field] for field in identity)
            if not all(key):
                raise ValueError("missing disclosure identity")
            entries.append(dict(key=key, row={f: row[f] for f in fields.split(",")}))
        return result["count"], entries

    return [e["row"] for e in shadow._pages(page, "key", 500).values()]


def statements(first, day):
    return _rows(shadow.FINANCE, "SECUCODE,REPORTDATE,EITIME,NOTICE_DATE,UPDATE_DATE,PARENT_NETPROFIT",
                 f"(NOTICE_DATE>='{first}')(NOTICE_DATE<'{day}')", "SECURITY_CODE,REPORTDATE",
                 ("SECUCODE", "REPORTDATE"))


def ranges(period, day):
    return _rows(ex.GUIDANCE,
                 "SECUCODE,REPORT_DATE,NOTICE_DATE,PREDICT_FINANCE_CODE,PREDICT_AMT_LOWER,PREDICT_AMT_UPPER",
                 f"""(REPORT_DATE='{period}')(PREDICT_FINANCE_CODE="004")(NOTICE_DATE<'{day}')""",
                 "SECURITY_CODE,NOTICE_DATE", ("SECUCODE", "REPORT_DATE", "NOTICE_DATE"))


def visible(rows, first, day, universe):
    grouped = defaultdict(list)
    seen = set()
    for r in rows:
        code = r["SECUCODE"]
        period = date.fromisoformat(r["REPORTDATE"][:10])
        issued = date.fromisoformat(r["NOTICE_DATE"][:10])
        if not first <= issued < day or (code, period) in seen or period > issued:
            raise ValueError("inconsistent survey statement")
        seen.add((code, period))
        if (code not in universe or (day-period).days > 365 or not shadow._numeric(r["PARENT_NETPROFIT"])
                or not r.get("EITIME") or not r.get("UPDATE_DATE")):
            continue
        if all(period <= date.fromisoformat(r[k][:10]) < day for k in ("EITIME", "UPDATE_DATE")):
            grouped[period].append(r)
    return grouped


def match_period(rows, statements, period, day):
    by_issuer = defaultdict(list)
    for row in rows:
        if (row["REPORT_DATE"][:10] != str(period) or row["PREDICT_FINANCE_CODE"] != "004"
                or row["NOTICE_DATE"][:10] >= str(day)):
            raise ValueError("unbound survey guidance")
        by_issuer[row["SECUCODE"]].append(row)
    matched = {}
    for r in statements:
        code = r["SECUCODE"]
        if not by_issuer.get(code):
            continue
        g = ex.guidance(by_issuer[code], code, day, False)
        inputs = {"s": dict(tool="financials", status="observed", result=dict(rows=[r])),
                  "g": dict(tool="profit_guidance", status="observed", result=g)}
        pair = ex.bridge(inputs, day)["guidance_vs_report"]
        if not pair or pair[0].get("gap"):
            continue
        a = pair[0]
        matched[code] = Release(subject=code, period=period, guidance=a["guidance"], issued=a["issued"],
                                visible=a["visible_version"], low=a["low"], high=a["high"], actual=a["actual"])
    return matched


def capture(day, universe, sessions, *, inputs=None):
    """Collect only dated public records. An optional feed failure cannot erase the market."""
    first = day
    for _ in range(sessions):
        first = prev_trading_day(first)
    first += timedelta(days=1)
    if first >= day:
        first = prev_trading_day(day)
    sources, gaps, matched = {}, {}, {}
    failures = (requests.RequestException, TimeoutError, ValueError, KeyError, TypeError, ArithmeticError)
    try:
        rows = statements(first, day)
        reports = visible(rows, first, day, universe)
    except failures as exc:
        check_execution_active()
        status = "unavailable" if isinstance(exc, Unavailable) else "execution_failed"
        pending = outlook.Panel(day=day, period=inputs.period, status=status, cause="reports_unavailable") if inputs else None
        return Survey(day=day, first=first, status=status, reports=0, sources={}, gaps={"reports": type(exc).__name__},
                      matched={}, pending=pending)
    pending, indexed = outlook.capture(inputs, first, day, universe, rows) if inputs else (None, {})
    sources["reports"] = _hash(rows)
    for period in sorted(reports):
        try:
            data = indexed[period] if period in indexed else ranges(period, day)
            pairs = match_period(data, reports[period], period, day)
        except failures as exc:
            check_execution_active()
            gaps[str(period)] = type(exc).__name__
            continue
        sources[str(period)] = _hash(data)
        # Retain the latest matched fiscal period per issuer, including overlapping annual and Q1 releases.
        matched.update(pairs)
    return Survey(day=day, first=first, status="partial" if gaps else "observed",
                  reports=sum(map(len, reports.values())), sources=sources, gaps=gaps, matched=matched, pending=pending)


def by_board(survey, grouped, options, existing):
    if not survey:
        return {}
    return {b: sorted((grouped[b].keys() & survey.matched.keys()) - existing) for b in options}


def bound_release(raw, code, day):
    r = Release.model_validate(raw)
    if r.subject != code or r.visible >= day:
        raise ValueError("unbound company disclosure")
    return r


def attach(data, current, code, day, *, compare=False):
    report = current.get("release_survey", {})
    window = current.get("repricing", {})
    if any(row and row["day"] != str(day) for row in (report, window)):
        raise ValueError("unbound company screen")
    panel = report.get("pending") or {}
    candidate = panel.get("rows", {}).get(code)
    if candidate:
        row = outlook.bound(candidate, code, data["本日"]["BOARD_NAME"], day)
        if row.quarter:
            prior = data.get("财务") or {}
            if (str(row.quarter.baseline) != current["period"] or prior.get("SECUCODE") != code
                    or prior["REPORTDATE"][:10] != current["period"]
                    or prior["NOTICE_DATE"][:10] != str(row.quarter.announced)
                    or prior["UPDATE_DATE"][:10] > str(row.quarter.visible)):
                raise ValueError("unbound quarterly baseline")
        if (panel["status"] != "observed" or panel["day"] != str(day) or panel["period"] != current["period"]
                or str(row.period) < panel["period"] or (row.price_pct is not None and (
                    window.get("status") != "observed" or str(row.before) not in window["sources"]))):
            raise ValueError("unbound company outlook")
        data["待核预告"] = row.document(compare=compare)
        data["口径"] += "待核预告另列累计归母区间及上年同期，元。预告不等于实绩或市场一致预期。"
        if row.recurring:
            data["口径"] += "其中 recurring 是同日同一报告期的累计扣非归母预告，单位元。"
        if row.quarter:
            data["口径"] += "其中 quarter 按已披露的上季末累计归母拆分单季区间，单位元。"
    if code in report.get("matched", {}):
        r = bound_release(report["matched"][code], code, day)
        data["配对披露"] = r.model_dump(mode="json")
        data["口径"] += "配对披露中另列同一期归母预告与实绩，元。"
    if code in window.get("rows", {}):
        movement = repricing.Move.model_validate(window["rows"][code])
        if movement.board != data["本日"]["BOARD_NAME"]:
            raise ValueError("company sector changed")
        data["估值变化"] = dict(first=window["first"], **movement.model_dump())


def advance(book, frame):
    window = frame.window
    book["moves"] = {}
    book["movement"] = dict(status="unavailable", cause="not_captured")
    if window:
        book["movement"] = window.model_dump(mode="json", exclude={"rows", "sources"}, exclude_none=True)
        book["movement"]["comparable"] = len(window.rows)
        book["moves"] = {b: {k: window.rows[k].values() for k in members}
                         for b, members in frame.comparable.items() if members}
    report = frame.releases
    book.pop("outlook", None)
    book.pop("pending_guidance", None)
    if report and report.pending:
        book["outlook"] = report.pending.model_dump(mode="json", exclude={"rows", "sources"}, exclude_none=True)
        if "quarters" in report.pending.sources:
            book["outlook"]["split_quarters"] = True
        if "recurring" in report.pending.sources:
            book["outlook"]["scan_recurring"] = True
            book["outlook"]["recurring_gaps"] = dict(Counter(
                r.recurring.gap for r in report.pending.rows.values() if r.recurring.gap))
        book["pending_guidance"] = {b: {k: report.pending.rows[k].model_dump(mode="json") for k in members}
                                    for b, members in frame.prospects.items() if members}
    if not report:
        book.update(survey=dict(status="unavailable", gaps={"reports": "not_captured"}), matched={})
        return
    book["survey"] = dict(first=str(report.first), status=report.status, reports=report.reports,
                          gaps=report.gaps, matched_issuers=len(report.matched))
    book["matched"] = {b: {k: report.matched[k].model_dump(mode="json") for k in members}
                       for b, members in frame.eligible.items() if members}


def summary(rows):
    above = [r for r in rows.values() if r["actual"] > r["high"]]
    below = [r for r in rows.values() if r["actual"] < r["low"]]
    return [len(rows), len(above), len(below), sum(r["low"] == r["high"] for r in above),
            sum(r["low"] == r["high"] for r in below)]


def deviation(r):
    if not r:
        return None
    base = max(abs(r["low"]), abs(r["high"]))
    if not base:
        return None
    outside = r["actual"] - max(r["low"], min(r["high"], r["actual"]))
    return round(100*outside/base, 2)


def measurements(state, board, members):
    book = state.get("frontier", {})
    if "survey" not in book:
        return None
    moves = book["moves"].get(board, {})
    releases = book["matched"].get(board, {})
    data = {k: [*moves.get(k, [None]*3), deviation(releases.get(k))] for k in members}
    if "outlook" in book:
        forecasts = book["pending_guidance"].get(board, {})
        for k, record in data.items():
            record.extend(outlook.metrics(forecasts.get(k)))
            if book["outlook"].get("split_quarters"):
                record.extend(quarters.bounds(forecasts.get(k), include_first="sector_checks" in book))
            if book["outlook"].get("scan_recurring"):
                record.extend(recurring.metrics(forecasts.get(k)))
    return data


def context(s, packet):
    book = s["frontier"]
    if "survey" not in book:
        return
    view = dict(book["survey"], movement=book["movement"])
    if "market" in packet or "checkpoint" in packet:
        from trade_compass_agent.evaluation.discovery_marginal import feedback
        cohorts = defaultdict(list)
        for row in book["forecasts"]:
            if "entry" in row and row["after"] < book["day"]:
                for k, v in row["entry"].items():
                    cohorts[f"{k}/{v}"].append(row)
        view["prior"] = {k: feedback({"forecasts": v}) for k, v in cohorts.items()}
    rows, moves = book["matched"], book["moves"]
    boards = packet.get("outside", packet.get("summaries", {}))
    if "checkpoint" in packet:
        visited = {r["board"] for r in book["history"]}
        boards = sorted((rows.keys() | moves.keys() | book.get("pending_guidance", {}).keys()) - visited)
    if "online" in packet:
        boards = []
        key = f"{packet['day']}/{packet['subject']}"
        source = json.loads(packet["disclosures"][key]["text"])
        if (candidate := source.get("待核预告")) and ("relative" in candidate or candidate.get("quarter")):
            checked = outlook.bound(candidate, packet["subject"], source["本日"]["BOARD_NAME"],
                                    date.fromisoformat(packet["day"]))
            if "relative" in candidate:
                packet["peer_comparison"] = outlook.difference(checked.price_pct, checked.peer_pct).model_dump()
            if checked.quarter:
                prior = quarters.comparison(checked, date.fromisoformat(packet["day"]),
                                            packet["disclosures"], packet["expectations"]["sources"])
                if prior:
                    view["quarter_comparison"] = prior
                adjusted = recurring.comparison(checked, date.fromisoformat(packet["day"]),
                                                packet["disclosures"], packet["disclosures"])
                if adjusted:
                    view["recurring_quarter"] = adjusted
        if release := source.get("配对披露"):
            view["matched_report"] = release
            view["price_response"] = ex.response(
                _closes(packet), release["visible"], date.fromisoformat(packet["day"]))
        if "估值变化" in source:
            view["company"] = source["估值变化"]
    view["changes"] = {b: repricing.summary(moves[b], book["bulletins"].get(b, {}))
                       for b in boards if moves.get(b)}
    view["sectors"] = {b: summary(rows[b]) for b in boards if rows.get(b)}
    if "direction" in packet and "summaries" in packet and "market" not in packet:
        sector = packet["direction"]["board"]
        view["moves"] = {k: r for k, r in moves.get(sector, {}).items() if k in packet["summaries"]}
        view["issuers"] = {k: [r["period"], r["guidance"], r["issued"], r["visible"], r["low"], r["high"], r["actual"]]
                           for k, r in rows.get(sector, {}).items() if k in packet["summaries"]}
    if "outlook" in book:
        forecasts = book["pending_guidance"]
        view["outlook"] = dict(book["outlook"], sectors={
            b: outlook.summary(forecasts[b]) for b in boards if forecasts.get(b)})
        if book["outlook"].get("split_quarters"):
            view["outlook"]["quarters"] = {
                b: summary_row for b in boards if forecasts.get(b)
                and (summary_row := quarters.summary(forecasts[b]))[0]}
            if "sector_checks" in book:
                view["outlook"]["first_quarters"] = {
                    b: n for b in boards if (n := sum(quarters.first_quarter(r) for r in forecasts.get(b, {}).values()))}
        if book["outlook"].get("scan_recurring"):
            view["outlook"]["recurring"] = {
                b: recurring.summary(forecasts[b]) for b in boards if forecasts.get(b)}
        if "direction" in packet and "summaries" in packet and "market" not in packet:
            view["outlook"]["issuers"] = {
                k: [r["period"], r["first_seen"], r["issued"], *outlook.metrics(r), r.get("gap")]
                for k, r in forecasts.get(packet["direction"]["board"], {}).items() if k in packet["summaries"]}
            if "quarters" in view["outlook"]:
                include_first = "first_quarters" in view["outlook"]
                view["outlook"]["quarter_ranges"] = {
                    k: quarters.bounds(r, include_first=include_first)
                    for k, r in forecasts.get(packet["direction"]["board"], {}).items()
                    if k in packet["summaries"] and (r.get("quarter") or include_first and quarters.first_quarter(r))}
            if "recurring" in view["outlook"]:
                view["outlook"]["recurring_ranges"] = {
                    k: [*recurring.metrics(r), r["recurring"]["gap"]]
                    for k, r in forecasts.get(packet["direction"]["board"], {}).items()
                    if k in packet["summaries"]}
    packet["release_survey"] = view


def _closes(packet):
    key = f"{packet['day']}/{packet['subject']}/online/price_path"
    if key not in packet["expectations"]["sources"]:
        return []
    receipt = json.loads(packet["disclosures"][key]["text"])
    return receipt["result"]["closes"] if receipt["status"] == "observed" else []


def settle(base, result, receipts):
    """Bind the screen and any later conflicting records to the decision, even if not cited."""
    raw = json.loads(base["text"])
    release, movement = raw.get("配对披露"), raw.get("估值变化")
    candidate = raw.get("待核预告")
    if not release and not movement and not candidate:
        return
    observed = {r["tool"]: (k, r["result"]) for k, r in receipts.items() if r["status"] == "observed"}
    view = dict(base=base["id"], movement=movement, matched=release, conflicts=[])
    if candidate:
        row = outlook.bound(candidate, base["subject"], raw["本日"]["BOARD_NAME"], date.fromisoformat(base["available"]))
        view["outlook"] = candidate
        view["conflicts"].extend(outlook.conflicts(row, observed))
        if row.quarter and "financials" in observed:
            key, financials = observed["financials"]
            prior = quarters.check_financials(row, financials, date.fromisoformat(base["available"]))
            if prior and prior.get("gap"):
                view["conflicts"].append(key)
            if prior and key in result["evidence"]:
                view["quarter_comparison"] = prior
        if row.recurring and "quality_yoy" in observed:
            key, quality = observed["quality_yoy"]
            adjusted = recurring.check_quality(row, quality, date.fromisoformat(base["available"]))
            if adjusted and adjusted.get("gap"):
                view["conflicts"].append(key)
            if adjusted and key in result["evidence"]:
                view["recurring_quarter"] = adjusted
    if release:
        day = date.fromisoformat(base["available"])
        bound_release(release, base["subject"], day)
        key, path = observed.get("price_path", (None, {}))
        if key in result["evidence"]:
            view["price_response"] = ex.response(path["closes"], release["visible"], day)
        key, statements = observed.get("financials", (None, {}))
        for r in statements.get("rows", []):
            if r["REPORTDATE"][:10] == release["period"] and (
                    r.get("PARENT_NETPROFIT") != release["actual"] or r["NOTICE_DATE"][:10] != release["issued"]
                    or max(r[k][:10] for k in ("NOTICE_DATE", "EITIME", "UPDATE_DATE")) != release["visible"]):
                view["conflicts"].append(key)
        key, guides = observed.get("profit_guidance", (None, {}))
        for p, d, lo, hi in guides.get("ranges", []):
            if (p == release["period"] and release["guidance"] <= d < release["issued"] and
                    [d, lo, hi] != [release["guidance"], release["low"], release["high"]]):
                view["conflicts"].append(key)
        for p, d, _ in guides.get("gaps", []):
            if p == release["period"] and release["guidance"] <= d < release["issued"]:
                view["conflicts"].append(key)
    view["conflicts"] = sorted(set(view["conflicts"]))
    result["screen"] = view
    if view["conflicts"] and result["assessment"]["signal"] == "opportunity":
        result["assessment"].update(attention="silent", basis="conflicting_public_versions")


PROMPT = """
release_survey 是观察日前实际披露与此前同一公司、同一报告期的归母预告比较。每家公司只保留最新可配对报告期。
sectors 仅列有配对的可选行业，依次为[匹配家数,高于上界,低于下界,高于上界中单点预告数,低于下界中单点预告数]。
issuers 各行是[期末,预告日,财报公告日,可见版本日,下界元,上界元,实际元]。与行业概览基期可不同。
缺失可能源于样本、时间或数据源限制；partial 表示部分期间不可用。预告不代表市场预期，注意取整、快报、更正及低基数。
有配对时比较差额量级、盈利质量和已反映程度；没有配对仍可从其他证据选题。复核前须独立核实原始资料和定价。
matched_report 若有，给出本公司的同口径配对，price_response 使用 price_path 按可见版本日期计算。
若早于该版本已有快报、财报或入库记录，谨防把修订反应归因于首次披露。不能从缺少交易窗口推出价格未反应。
prior 按研究当日是否有公告 bulletin、预告配对 matched、分母升倍数降 up_discount 或相反 down_expansion 分别统计，
各维度重叠、不可相加，仅限已研究的历史样本。未到期、弃报概率和缺失保持区分。不可外推为成功率。
movement 为回看窗口和全市场可比性缺口。changes 按可新研究公司列[可比数,收盘变动中位%,分母升且倍数降数,
分母降且倍数升数,前述分母升倍数降中无当日公告数]。moves 各行是[价格变动%,滚动市盈率变动%,隐含分母变动%]。
company 同口径为 price、multiple、implied。分母是收盘价除以正滚动市盈率，不是财报EPS、预测或共识。
仅覆盖窗口内行情可比且股本、行业稳定公司。无数据不等于无变化。勿因公告多就优先，反向组合、无公告或无配对也可研究。
结合已变的盈利和价格，比较提前反应、一次性损益、低基数和可持续变化，不要按单个象限机械决策。
"""

CONTRAST = """
test 的 group、where、match 还可以使用 window_return、pe_change、implied_change（依次对应 moves 三列）、
guidance_gap（实际归母减最近预告边界，区间内为零，除以预告两端绝对值较大者的百分比；基准为零则未知）。
上述四项均四舍至两位小数。无可比数据、未配对均为未知，先关注可用数和偏差。
"""
