"""Optional, issuer-bound investigation of discontinuities in unadjusted quotes."""
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import json
import re
from statistics import median

from trade_compass_agent.data import issuer_calendar
from trade_compass_agent.data.announcements import announcement_page, document_url, equity_issuers
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_baseline import _before
from trade_compass_agent.evaluation.discovery_shadow import _numeric
from trade_compass_agent.ops.trading_calendar import prev_trading_day


def _window(items, day):
    """Require one unbroken share basis and a positive pre-report anchor across the entire interval."""
    from trade_compass_agent.evaluation.discovery_expectations import response

    report = items.get("financials", {}).get("rolling", {})
    path = items.get("price_path", {})
    profit = report.get("trailing_yuan")
    if not _numeric(profit) or profit <= 0 or "pe_ttm" not in path or report.get("gap"):
        return
    rows = path["closes"]
    if response(rows, report["issued"], day).get("gap") != "price_basis_changed":
        return
    before = str(prev_trading_day(date.fromisoformat(report["issued"])))
    if not _before(path, before):
        return
    breaks = {}
    for current, previous in zip(rows, rows[1:]):
        stamp, price, change, shares = current
        if stamp <= before:
            break
        if shares != previous[3] or str(prev_trading_day(date.fromisoformat(stamp))) != previous[0]:
            return
        if abs(100*(price/previous[1]-1)-change) > .02:
            breaks[stamp] = previous, current
    if breaks:
        return before, breaks


def eligibility(state, topic, base):
    day, code = base.split("/")
    items = {}
    for tool in ("financials", "price_path"):
        key = base+"/online/"+tool
        if key not in topic["documents"]:
            return
        doc = state["docs"][key]
        r = json.loads(doc["text"])
        if (doc["id"] != key or r["tool"] != tool or doc["available"] != day or doc["subject"] != code
                or r["as_of"] != day or r["subject"] != code or r["digest"] != _hash(r["result"])):
            raise ValueError("unbound price discontinuity")
        if r["status"] != "observed":
            return
        items[tool] = r["result"]
    if found := _window(items, date.fromisoformat(day)):
        return found[0]


def catalogue(code, day, before):
    """Titles authorize a separate PDF read. No user-supplied ticker, dates or document URLs."""
    first, last = date.fromisoformat(before) - issuer_calendar._LOOKBACK, day - timedelta(days=1)
    if not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", code) or first > last:
        raise ValueError("invalid distribution window")
    page = announcement_page(code[:6], size=100, page=1, markets="A", first=first, last=last)
    if len(page["list"]) != int(page["total_hits"]):
        return dict(gap="incomplete_listing")
    articles, dates = [], {}
    for row in page["list"]:
        article, title = row["art_code"], row["title"]
        issued = date.fromisoformat(row["notice_date"][:10])
        if (not document_url(article) or code[:6] not in equity_issuers(row["codes"])
                or not first <= issued <= last or article in dates):
            raise ValueError("unbound distribution article")
        if not row.get("columns"):
            return dict(gap="incomplete_listing")
        typed = any(c["column_code"] == "001002002001005" for c in row["columns"])
        if (typed or issuer_calendar._TITLES["dividend"].search(title)) and issuer_calendar._CORRECTION.search(title):
            return dict(gap="distribution_amendment")
        if not typed:
            continue
        if not row.get("eiTime") or date.fromisoformat(row["eiTime"][:10]) >= day:
            return dict(gap="incomplete_listing")
        dates[article] = str(issued)
        articles.append([article, title[:100], row["eiTime"][:19]])
    if not articles:
        return dict(gap="no_visible_distribution")
    return dict(articles=articles, announced=dates, since=str(first), until=str(last), before=before)


def _matches(terms, previous, current):
    # The vendor's rate is relative to a reference price rounded in fen. Never infer cash from it.
    if terms["record"] != previous[0] or terms["ex"] != current[0]:
        return
    units = terms["per_shares"]
    if type(units) is not int or units not in (1, 10) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", terms["amount"]):
        raise ValueError("invalid cash units")
    cash = Decimal(terms["amount"])/units
    base = Decimal(str(previous[1]))-cash
    if base <= 0 or cash <= 0 or current[2] <= -100:
        return
    implied = Decimal(str(current[1]))/(1 + Decimal(str(current[2]))/100)
    fen = Decimal(".01")
    reference = base.quantize(fen, ROUND_HALF_UP)
    if (reference > 0 and reference == implied.quantize(fen, ROUND_HALF_UP)
            and abs(100*(current[1]/float(reference)-1)-current[2]) <= .02):
        return float(cash)


def conditional(items, day):
    """Use the same endpoint capitalization. Never replace a missing price response or infer a total return."""
    catalogue = items.get("distribution_index")
    found = _window(items, day) if catalogue else None
    if not found:
        return
    before, breaks = found
    if (catalogue["before"] != before or catalogue["until"] != str(day-timedelta(days=1))
            or catalogue["since"] != str(date.fromisoformat(before)-issuer_calendar._LOOKBACK)):
        raise ValueError("changed distribution window")
    events = {}
    for article, _, ingested in catalogue["articles"]:
        published = catalogue["announced"][article]
        pdf = items.get("pdf/"+article, {})
        terms = pdf.get("cash_terms")
        if not terms or pdf.get("limitations"):
            return
        ex = terms["ex"]
        if (ex not in breaks or ex in events or not catalogue["since"] <= published <= terms["record"]
                or max(published, ingested[:10]) > catalogue["until"]):
            return
        cash = _matches(terms, *breaks[ex])
        if not cash:
            return
        events[ex] = dict(article=article, issued=published, sha256=pdf["sha256"], cash_per_share=cash,
                          record=terms["record"], ex=ex, amount_page=terms["amount_page"],
                          record_page=terms["record_page"], ex_page=terms["ex_page"])
    if events.keys() != breaks.keys():
        return
    path = items["price_path"]
    history = _before(path, before)
    _, close, _, shares = path["closes"][0]
    case = dict(trailing_yuan=items["financials"]["rolling"]["trailing_yuan"],
                market_cap_yuan=float(Decimal(str(shares))*Decimal(str(close))), observations=len(history),
                prior_close=dict(pe=history[0][1]), prior_median=dict(pe=median(v for _, v in history)))
    return case, dict(before=before, events=[events[k] for k in sorted(events)])


STUDY = """
distribution_index 可按需查找披露后未复权报价断点可能对应的分配实施公告。目录不证明金额。
若能改变研究判断，再读对应 pdf/公告ID 核对股权登记日、除息日及税前分配。若引用 cash_basis，
必须同时列出 financials、price_path、distribution_index 和对应原件。该情景只问如果现金分配可以
解释断点，按观察日市值与实绩需要多高的倍数。原价格仍不可比，不能当成复权涨幅或独立机会证据。
"""
