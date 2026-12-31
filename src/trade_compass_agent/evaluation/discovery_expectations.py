"""Dated, issuer-bound earnings expectations for opt-in public research.

Keep the source series separate from derived comparisons. A quotation after
publication measures a window, never attribution or a market consensus.
"""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
import json
from statistics import median

from trade_compass_agent.data.announcements import announcement_page, document_url, equity_issuers
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_competition import categories
from trade_compass_agent.evaluation.discovery_guidance import INDEXES, alternatives
from trade_compass_agent.evaluation.discovery_shadow import _numeric
from trade_compass_agent.ops.trading_calendar import is_trading_day, prev_trading_day

GUIDANCE = "RPT_PUBLIC_OP_NEWPREDICT"
OFFERS = {
    "profit_guidance": "近一年按报告期披露的归母净利润预告上下界，需与同期间正式财务比较",
    "price_path": "观察日及此前共60条收盘价、涨跌幅与总股本，核验披露后价格窗口和可比性",
    "report_index": "同一公司近一年定期报告、业绩预告和快报原件目录，含更正，供继续按 PDF 核验",
}
TARGETS = {"profit_guidance": "parent_range", "price_path": "price_response", "report_index": "articles",
           "distribution_index": "articles",
           **dict.fromkeys(INDEXES, "articles")}


def guidance(rows, code, day, partial):
    """No latest-only flag. Preserve superseded ranges as they were issued."""
    by_period = defaultdict(lambda: defaultdict(set))
    for row in rows:
        issued = date.fromisoformat(row["NOTICE_DATE"][:10])
        if row["SECUCODE"] != code or issued > day:
            raise ValueError("unbound guidance")
        if row["PREDICT_FINANCE_CODE"] != "004" or issued == day or (day-issued).days > 365:
            continue
        period = date.fromisoformat(row["REPORT_DATE"][:10])
        if (period.month, period.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}:
            raise ValueError("invalid guidance period")
        lo, hi = row["PREDICT_AMT_LOWER"], row["PREDICT_AMT_UPPER"]
        pair = (lo, hi) if _numeric(lo) and _numeric(hi) and lo <= hi else None
        by_period[str(period)][str(issued)].add(pair)
    ranges, gaps = [], []
    for period, history in sorted(by_period.items(), reverse=True):
        for issued, values in sorted(history.items(), reverse=True):
            if len(values) != 1 or None in values:
                gaps.append([period, issued, "ambiguous_or_incomplete_range"])
            else:
                ranges.append([period, issued, *next(iter(values))])
    data = dict(ranges=ranges, gaps=gaps, partial=partial,
                basis="年初至报告期末归母净利润元。[期末,预告日,下限,上限]。限观察日前，来源无版本入库时间。")
    if not ranges:
        data["gap"] = "no_comparable_guidance"
    return data


def report_index(code, day, period=None):
    """Resolve links from a dated, issuer-filtered index, never from model text."""
    from trade_compass_agent.evaluation.discovery_guidance import window
    start, last = window(period) if period else (day - timedelta(days=365), day)
    if period and last >= day:
        raise ValueError("incomplete prior period")
    page = announcement_page(code[:6], size=100, page=1, markets="A", first=start, last=last)
    rows = page["list"]
    count = int(page["total_hits"])
    if len(rows) != min(count, 100):
        raise ValueError("truncated disclosure index")
    items, announced, guides = {}, {}, {}
    gaps = 0
    for row in rows:
        article = row["art_code"]
        if not document_url(article) or code[:6] not in equity_issuers(row["codes"]):
            raise ValueError("unbound periodic report")
        labels = categories(row)
        if not row.get("columns") or not row.get("eiTime"):
            gaps += 1
            continue
        if not labels or period and "periodic" not in labels:
            continue
        issued = date.fromisoformat(row["notice_date"][:10])
        ingested = date.fromisoformat(row["eiTime"][:10])
        if not start <= issued <= last:
            raise ValueError("misdated periodic report")
        if max(issued, ingested) >= day:
            gaps += 1
            continue
        if article in items:
            raise ValueError("duplicate article")
        items[article] = [article, row["title"][:100], row["eiTime"][:19]]
        announced[article] = str(issued)
        if "guidance" in labels:
            guides[article] = str(issued)
    articles = sorted(items.values(), key=lambda a: (a[2], a[0]), reverse=True)
    result = dict(articles=articles[:24], partial=count > len(rows) or len(articles) > 24 or bool(gaps),
                  since=str(start), basis="最近100份公告中符合分类且观察日前可见的原件目录，标题不是正文。")
    if guides:
        result["guidance_dates"] = {a: guides[a] for a, *_ in result["articles"] if a in guides}
    if period:
        result.update(period=str(period), until=str(last), announced={a: announced[a] for a, *_ in result["articles"]},
                      basis="仅列相应报告期后窗口中的定期披露原件。须另查正文、期间和更正。")
    if not articles:
        result["gap"] = "no_visible_report_in_index"
    return result


def price_path(rows, code, day, quote):
    series = []
    previous = None
    if quote["SECUCODE"] != code or quote["TRADE_DATE"][:10] != str(day):
        raise ValueError("wrong comparison close")
    for row in rows:
        d = date.fromisoformat(row["TRADE_DATE"][:10])
        if row["SECUCODE"] != code or d > day or (previous and d >= previous):
            raise ValueError("unbound price history")
        previous = d
        values = (row["CLOSE_PRICE"], row["CHANGE_RATE"], row["TOTAL_SHARES"])
        if not all(_numeric(v) for v in values) or min(values[0], values[2]) <= 0:
            continue
        series.append([str(d), *values])
    if not series or series[0][:3] != [str(day), quote["CLOSE_PRICE"], quote["CHANGE_RATE"]]:
        return dict(gap="quote_version_mismatch")
    return dict(closes=series, basis="[交易日,未复权收盘元,日涨跌幅%,总股本股]，最近60条，缺失不补零。")


def response(closes, published, day):
    """Include a separate return excluding publication day, whose timing may be unknown."""
    event = date.fromisoformat(published)
    if event >= day:
        return dict(gap="no_post_publication_session")
    first = prev_trading_day(event)
    if not closes or first < date.fromisoformat(closes[-1][0]):
        return dict(gap="insufficient_price_history")
    by_day = {date.fromisoformat(d): (p, rate, shares) for d, p, rate, shares in closes}
    if len(by_day) != len(closes) or max(by_day) != day:
        raise ValueError("invalid price history")
    steps = [first + timedelta(days=i) for i in range((day-first).days+1)]
    sessions = [d for d in steps if is_trading_day(d)]
    if any(d not in by_day for d in sessions):
        return dict(gap="missing_session")
    for prev, d in zip(sessions, sessions[1:]):
        price, change, shares = by_day[d]
        if shares != by_day[prev][2]:
            return dict(gap="share_base_changed")
        if abs(100*(price/by_day[prev][0]-1)-change) > 0.02:
            return dict(gap="price_basis_changed")
    p0 = by_day[first][0]
    p1 = by_day[event][0] if event in sessions else p0
    closing = by_day[day][0]
    return dict(before=str(first), before_close=p0, through=str(day), close=closing,
                sessions_after=sum(d > event for d in sessions),
                window_pct=100*(closing/p0-1), after_pct=100*(closing/p1-1))


def fiscal_sample(rows, year, close):
    """Annual EPS estimates from the same report page. No rolling-year interpolation."""
    from trade_compass_agent.evaluation.discovery_gap import revisions

    history = []
    for row in rows:
        value = row.get("predictThisYearEps")
        if value in ("", None):
            continue
        if isinstance(value, bool) or not _numeric(float(value)):
            raise ValueError("invalid current-year EPS")
        history.append([row["orgCode"], row["publishDate"][:10], row["infoCode"], float(value)])
    by_org = defaultdict(lambda: defaultdict(set))
    for org, issued, report, eps in history:
        by_org[org][issued].add((report, eps))
    latest, conflicts = [], []
    for org, dates in sorted(by_org.items()):
        issued = max(dates)
        if len({v for _, v in dates[issued]}) != 1:
            conflicts.append(org)
            continue
        latest.append([org, issued, *max(dates[issued])])
    values = [item[3] for item in latest]
    mid = median(values) if values else None
    return dict(fiscal_year=year, sample=latest, conflicts=conflicts, revisions=revisions(history),
                median_eps=mid, price_to_median_eps=close/mid if close is not None and mid and mid > 0 else None)


def revision_basis(closes, earliest, day):
    """Require continuous, unchanged share units back to the prior estimate too."""
    start = date.fromisoformat(earliest)
    series = {date.fromisoformat(d): (p, rate, n) for d, p, rate, n in closes}
    if not is_trading_day(start):
        start = prev_trading_day(start)
    if not series or start < min(series):
        return "insufficient_revision_history"
    required = [start + timedelta(days=i) for i in range((day-start).days+1)]
    required = [d for d in required if is_trading_day(d)]
    if not required or any(d not in series for d in required):
        return "missing_session"
    for before, current in zip(required, required[1:]):
        p, rate, n = series[current]
        if n != series[before][2]:
            return "share_base_changed"
        if abs(100*(p/series[before][0]-1)-rate) > .02:
            return "price_basis_changed"
    return None


def sources(receipts):
    """Keep citations minimal. A supplement is usable only alongside its dated directory."""
    picked = {k: r for k, r in receipts.items()
              if r["tool"] in {"profit_guidance", "financials", "analyst_eps", "price_path"}}
    catalogues = {k: r for k, r in receipts.items() if r["tool"] in INDEXES}
    ids = {"pdf/"+a for r in catalogues.values() if r["status"] == "observed"
           for a, *_ in r["result"]["articles"]}
    for key, r in receipts.items():
        if r["tool"] == "distribution_index":
            picked[key] = r
            if r["status"] == "observed":
                ids_in_scope = {"pdf/"+a for a, *_ in r["result"]["articles"]}
                picked.update({k: v for k, v in receipts.items() if v["tool"] in ids_in_scope})
        if r["tool"] == "report_index" and r["status"] == "observed":
            matches = {"pdf/"+a for a in r["result"].get("guidance_dates", {})}
            current = {k: f for k, f in receipts.items()
                       if f["tool"] in matches and "guidance_comparison" in f["result"]}
            if current:
                picked[key] = r
                picked.update(current)
    picked.update(catalogues)
    picked.update({k: r for k, r in receipts.items() if r["tool"] in ids and "filed_profit" in r["result"]})
    return picked


def bridge(receipts, day, *, choice=None, test_price_basis=False):
    """Only the runtime can join the day's receipts. One event per key, no hindsight."""
    items = {r["tool"]: r["result"] for r in receipts.values() if r["status"] == "observed"}
    path = items.get("price_path", {}).get("closes", [])
    guides = items.get("profit_guidance", {})
    statements = items.get("financials", {}).get("rows", [])
    comparisons, windows, estimates = [], {}, []

    def window(d):
        if d not in windows:
            windows[d] = response(path, d, day)
        return windows[d]

    for row in statements:
        period, issued = row["REPORTDATE"][:10], row["NOTICE_DATE"][:10]
        actual = row.get("PARENT_NETPROFIT")
        if not _numeric(actual):
            continue
        event = max(issued, row["UPDATE_DATE"][:10], row["EITIME"][:10])
        window(event)
        candidates = [r for r in guides.get("ranges", []) if r[0] == period and r[1] < issued]
        if not candidates:
            continue
        _, published, lo, hi = max(candidates, key=lambda r: r[1])
        if any(p == period and published <= d < issued for p, d, _ in guides["gaps"]):
            comparisons.append(dict(period=period, gap="ambiguous_later_guidance"))
            continue
        distance = Decimal(str(actual)) - Decimal(str(max(lo, min(hi, actual))))
        comparisons.append(dict(period=period, issued=issued, visible_version=event, guidance=published,
                                low=lo, high=hi, actual=actual, outside_range_yuan=float(distance)))
    if guides.get("ranges"):
        window(max(r[1] for r in guides["ranges"]))
    panel = items.get("analyst_eps", {})
    for sample in (panel.get("current", {}), panel):
        if not sample.get("sample"):
            continue
        pairs = sample.get("revisions", {}).get("pairs", [])
        row = dict(fiscal_year=sample["fiscal_year"], institutions=len(sample["sample"]),
                   paired=len(pairs), up=sum(r[6] > r[3] for r in pairs), down=sum(r[6] < r[3] for r in pairs),
                   partial=panel["partial"], latest=max(s[1] for s in sample["sample"]))
        if pairs:
            latest = max(p[4] for p in pairs)
            row["last_revision"] = latest
            wave = [p for p in pairs if p[4] == latest and min(p[3], p[6]) > 0]
            prices = window(latest)
            problem = prices.get("gap")
            if wave and not problem:
                row["paired_since"] = min(p[1] for p in wave)
                problem = revision_basis(path, row["paired_since"], day)
            if wave and problem:
                row["scenario_gap"] = problem
            elif wave:
                old, new = (median(p[i] for p in wave) for i in (3, 6))
                row["positive_pair_scenario"] = dict(
                    institutions=len(wave), old_eps=old, new_eps=new,
                    before_forward_pe=prices["before_close"]/old, current_forward_pe=prices["close"]/new,
                    eps_change_pct=100*(new/old-1),
                    multiple_change_pct=100*(prices["close"]*old/(prices["before_close"]*new)-1))
        estimates.append(row)
    result = dict(guidance_vs_report=comparisons, fiscal_revisions=estimates, price_windows=windows)
    if "rolling" in items.get("financials", {}) and "price_path" in items:
        from trade_compass_agent.evaluation.discovery_baseline import sensitivity
        result["report_sensitivity"] = sensitivity(items["financials"]["rolling"], items["price_path"], comparisons, day)
        if "profit_guidance" in items:
            from trade_compass_agent.evaluation.discovery_guidance import sensitivity as forecast
            if scenario := forecast(items, day):
                if choice and (selected := alternatives(receipts, scenario).get(choice["sessions"])):
                    scenario["selected"] = dict(**choice, **selected)
                result["guidance_sensitivity"] = scenario
    if test_price_basis:
        from trade_compass_agent.evaluation.discovery_pressure import checks
        if scenarios := checks(items, result, day):
            result["pricing_tests"] = scenarios
    return result


def configure(packet, *, test_price_basis=False):
    day, code = packet["day"], packet["subject"]
    picked = {}
    for key, doc in packet["disclosures"].items():
        if doc["available"] != day or "/online/" not in key:
            continue
        r = json.loads(doc["text"])
        if (r["as_of"] != day or r["subject"] != code or r["digest"] != _hash(r["result"])
                or key != f"{day}/{code}/online/{r['tool']}"):
            raise ValueError("mismatched expectation receipt")
        picked[key] = r
    picked = sources(picked)
    joined = bridge(picked, date.fromisoformat(day), test_price_basis=test_price_basis)
    packet["expectations"] = dict(sources=list(picked), **joined)
    choices = alternatives(picked, packet["expectations"].get("guidance_sensitivity"))
    packet.pop("valuation_windows", None)
    if choices:
        packet["valuation_windows"] = [[n, row["first"], row["pe"], row["required_cumulative_yuan"],
                                        row["required_vs_guidance"]] for n, row in choices.items()]


PROMPT = """
只依据本次可见材料，分开回答基准、变化、价格反应、尚未兑现的经营依据。先判断哪项能改变行动，再按需取证。
profit_guidance 的归母区间与 financials 同期实际数可配对。report_index 可追查原件、快报和更正，禁止从标题推断金额。
analyst_eps.current 为当年预测，其余为下一财年，next_year_gap 表示没有次年可用值。
scenario_gap 表示修正前后不能确认股本和价格口径可比。两期均按公开报告样本，不代表市场一致预期。不要与未来12个月直接相减。
price_path 可补齐 expectations.price_windows。window_pct 为公开日前收盘至观察日，after_pct 排除公开日，
非交易日按此前收盘比较。无法确定日内时点，不能归因。股本变化、报价断档及除权疑点均留缺口。
expectations.guidance_vs_report 的 outside_range_yuan 是实际归母减最近区间边界，区间内为零，注意更正和财报前已公开的快报。
fiscal_revisions 按财年列修正机构数，positive_pair_scenario 只比较最近修正日有成对正值的同一批机构。
比较前收盘/旧EPS与现价/新EPS的倍数变化。上修未跟涨是分歧线索，也可能是风险增加，不能推出低估。
说明资料不足时什么事实值得等、可以立即核查的反证和何时放弃。机会复核仍须新增经营事实和独立定价证据。
引用推导时在 evidence 同时列出实际使用的原始回执 ID。不要把条件假设、标题或单一预测当成事实。
"""
