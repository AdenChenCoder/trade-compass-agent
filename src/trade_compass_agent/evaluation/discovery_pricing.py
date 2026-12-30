"""Opt-in, single-cutoff earnings screen for isolated BotDiscovery books."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
import json
from statistics import median

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_allocation import candidates
from trade_compass_agent.evaluation.discovery_ranking import earnings_hurdles, rank_pool
from trade_compass_agent.evaluation.discovery_schedule import (
    AllocationScreen, Disclosure, EarningsScreen, ExplorationScreen, ScreenFrame,
)
from trade_compass_agent.evaluation.discovery_shadow import _numeric


def _date(row, field):
    return date.fromisoformat(row[field][:10])


def _table(rows, field):
    dates = {_date(row, field) for row in rows}
    index = {row["SECUCODE"]: row for row in rows}
    if len(dates) != 1 or not all(index) or len(index) != len(rows):
        raise ValueError("empty, mixed or ambiguous cross-section")
    return dates.pop(), index


def _available(row, cutoff):
    return all(row.get(field) and _date(row, field) <= cutoff
               for field in ("EITIME", "NOTICE_DATE", "UPDATE_DATE"))


def _benchmark(rows, actual, pre, released):
    """Use an explicit parent-profit range only. Other profit bases are not interchangeable."""
    if not rows:
        return "continuation"
    if len(rows) != 1:
        return "ambiguous_guidance"
    row = rows[0]
    lo, hi = row["PREDICT_AMT_LOWER"], row["PREDICT_AMT_UPPER"]
    if (row["PREDICT_FINANCE_CODE"] != "004" or not _numeric(lo) or not _numeric(hi)
            or lo > hi or hi <= 0 or _date(row, "NOTICE_DATE") > pre or pre >= released):
        return "ambiguous_guidance"
    return "above_range" if actual > hi else "within_or_below"


def _returns(a, b):
    return (b["CLOSE_PRICE"]/a["CLOSE_PRICE"]-1)*100


def pricing_screen(*, early, pre, now, h, q, guide, minimum_beat_pct=5, balanced=False,
                   allocation_due=None, state=None, explore=False):
    """Build one frame and diagnostics from dated Eastmoney rows, without future returns.

    h and q are successive cumulative releases in the same fiscal year.
    Pass a complete profit guidance feed. An unavailable feed is not an empty one.
    """
    if explore and allocation_due is None:
        raise ValueError("exploration requires a feedback window")
    if not _numeric(minimum_beat_pct) or minimum_beat_pct < 0:
        raise ValueError("invalid guidance sensitivity")
    start, early = _table(early, "TRADE_DATE")
    base, pre = _table(pre, "TRADE_DATE")
    cutoff, now = _table(now, "TRADE_DATE")
    prior, h = _table(h, "REPORTDATE")
    period, q = _table(q, "REPORTDATE")
    if not (start < base < cutoff and prior.year == period.year and period.month-prior.month == 3
            and prior.month in (3, 6, 9) and period <= base):
        raise ValueError("incompatible earnings or observation dates")
    forecasts = defaultdict(list)
    if not guide:
        raise ValueError("missing guidance feed")
    for row in guide:
        if not isinstance(row["PREDICT_FINANCE_CODE"], str) or _date(row, "REPORT_DATE") != period:
            raise ValueError("wrong guidance period")
        if row["PREDICT_FINANCE_CODE"] in {"002", "004"} and _date(row, "NOTICE_DATE") <= cutoff:
            forecasts[row["SECUCODE"]].append(row)

    counts = Counter()
    groups = defaultdict(dict)
    for code, r in now.items():
        if code not in early or code not in pre:
            counts["missing_price"] += 1
            continue
        quotes = early[code], pre[code], r
        if (not r["BOARD_NAME"] or any(x["BOARD_NAME"] != r["BOARD_NAME"]
                or not _numeric(x["TOTAL_SHARES"]) or x["TOTAL_SHARES"] <= 0
                or x["TOTAL_SHARES"] != r["TOTAL_SHARES"]
                or not _numeric(x["CLOSE_PRICE"]) or x["CLOSE_PRICE"] <= 0 for x in quotes)):
            counts["incomparable"] += 1
            continue
        groups[r["BOARD_NAME"]][code] = (_returns(*quotes[:2]), _returns(*quotes[1:]), r["PE_TTM"])

    facts, ranking = {}, []
    for board, group in groups.items():
        for code, (lead, reaction, pe) in group.items():
            f, old = q.get(code), h.get(code)
            if not f or not old or not _available(f, cutoff) or not _available(old, base):
                counts["missing_or_later_revision"] += 1
                continue
            release = _date(f, "EITIME")
            if not (prior <= _date(old, "EITIME") and base < release < cutoff
                    and base < _date(f, "NOTICE_DATE") <= cutoff):
                counts["outside_window"] += 1
                continue
            peers = [x for other, x in group.items() if other != code]
            multiples = [x[2] for x in peers if _numeric(x[2]) and x[2] > 0]
            if len(multiples) < 5:
                counts["thin_peers"] += 1
                continue
            values = (old["YSTZ"], old["SJLTZ"], f["YSTZ"], f["SJLTZ"],
                      f["MGJYXJJE"], f["BASIC_EPS"], f["PARENT_NETPROFIT"], pe)
            if not all(map(_numeric, values)) or pe <= 0:
                counts["missing_or_nonpositive_multiple"] += 1
                continue
            sales, profit = f["YSTZ"], f["SJLTZ"]
            delta = min(sales-old["YSTZ"], profit-old["SJLTZ"])
            prior_gap = lead-median(x[0] for x in peers)
            after_gap = reaction-median(x[1] for x in peers)
            peer_pe = median(multiples)
            anchor = _benchmark(forecasts[code], f["PARENT_NETPROFIT"], base, release)
            beat = None
            if anchor == "above_range":
                beat = (f["PARENT_NETPROFIT"]/forecasts[code][0]["PREDICT_AMT_UPPER"]-1)*100
            reason = "eligible"
            if min(sales, profit, delta) <= 0:
                reason = "no_acceleration"
            elif min(f["BASIC_EPS"], f["MGJYXJJE"], f["PARENT_NETPROFIT"]) <= 0:
                reason = "cash_or_earnings"
            elif anchor not in {"continuation", "above_range"}:
                reason = anchor
            elif beat is not None and beat < minimum_beat_pct:
                reason = "small_beat"
            elif max(prior_gap, after_gap) > 0 or pe >= peer_pe:
                reason = "pricing_filter"
            counts[reason] += 1
            facts[code] = dict(board=board, peers=len(peers), positive_pe_peers=len(multiples),
                               pre_excess_pp=prior_gap, post_excess_pp=after_gap, reaction_pct=reaction,
                               pe=pe, peer_pe=peer_pe, anchor=anchor, beat_pct=beat, sales=sales, profit=profit, reason=reason)
            if reason == "eligible":
                ranking.append((anchor == "above_range", delta, code))

    summaries, details, occupied = {}, {}, set()
    diagnostics = dict(counts=dict(counts), facts=facts)
    order = [code for _, _, code in sorted(ranking, reverse=True)]
    pool = None
    if allocation_due is not None:
        if state is None:
            raise ValueError("allocation requires a book snapshot")
        seen = {t["subject"] for t in state["topics"].values()}
        for batch in state.get("cohorts", {}).values():
            if batch["period"] == str(period):
                seen.update(batch["pool"])
        pool, order = candidates(facts, h, q, seen, minimum_beat_pct)
    elif balanced:
        diagnostics["ranking"] = rank_pool(facts, h, q)
        order = diagnostics["ranking"]["orders"].get("balanced", [])
    for code in order:
        item = facts[code]
        if pool is None and item["board"] in occupied:
            continue
        occupied.add(item["board"])
        old, f = h[code], q[code]
        anchor = (f"归母超公司预告上限{item['beat_pct']:.2f}%" if item["anchor"] == "above_range"
                  else "仅超过前期增速延续假设，表内无归母预告")
        if pool is not None:
            anchor = pool[code] + " " + (anchor if item["anchor"] == "above_range" else "表内无同口径预告")
        summaries[code] = (
            f"{item['board']} {anchor}，均非市场共识，须反证低基数和合理折价。累计营收同比% {old['YSTZ']:.2f}→{f['YSTZ']:.2f}，"
            f"归母同比% {old['SJLTZ']:.2f}→{f['SJLTZ']:.2f}，经营现金/股 {f['MGJYXJJE']}，EPS {f['BASIC_EPS']}，"
            f"PE {item['pe']:.2f} 同行正PE中位 {item['peer_pe']:.2f}，披露前段及含披露段相对同行中位涨跌幅差"
            f" {item['pre_excess_pp']:.2f}/{item['post_excess_pp']:.2f}个百分点。")
        if pool is not None:
            summaries[code] += f" 前次经营现金/股 {old.get('MGJYXJJE')}，前次EPS {old.get('BASIC_EPS')}。"
        data = dict(summary=summaries[code], source="东方财富，历史回填，未复权。相对弱势可能来自风险折价，"
                    "同行并非同质。预告不代表一致预期，未核实一次性损益和快报，不据此断定未定价。",
                    facts=item, previous=old, actual=f, guidance=forecasts[code],
                    quotes=[x[code] for x in (early, pre, now)])
        if balanced or pool is not None:
            data["eps_hurdles"] = earnings_hurdles(item["pe"], item["peer_pe"])
            data["assumptions"] = "12个月股本不变、不计分红。flat_pct和plus_ten_pct分别为价格持平和涨10%所需EPS增速%，非预测。"
        details[code] = Disclosure(id=f"{cutoff}/{code}", subject=code, available=cutoff,
                                   text=json.dumps(data, ensure_ascii=False, allow_nan=False))
        if pool is None and len(details) == 3:
            break
    receipts = [_hash([early, pre, h, minimum_beat_pct]), _hash([now, q, sorted(guide, key=_hash)])]
    fields = dict(day=cutoff, closes={}, summaries=summaries, details=details, receipts=receipts)
    if pool is not None:
        fields.update(period=period, due=allocation_due, pool=pool, market_digest=_hash(now))
        if explore:
            from trade_compass_agent.evaluation.discovery_explore import collect_peers
            peers = {code: collect_peers(code, now, q, cutoff) for code in details}
            frame = ExplorationScreen(peers=peers, **fields)
        else:
            frame = AllocationScreen(**fields)
    else:
        frame = EarningsScreen(period=period, **fields) if balanced else ScreenFrame(**fields)
    return frame, diagnostics


def report_frame(day, rows, state):
    """Filter a complete dated financial feed to waiting subjects. Never infer a filing from a price."""
    from trade_compass_agent.evaluation.discovery_schedule import FinancialReport, ReportFrame

    period, reports = _table(rows, "REPORTDATE")
    incoming = []
    for topic in state["topics"].values():
        if (not topic.get("report_period") or topic["status"] != "open" or topic["pending"]
                or not topic.get("waiting_for")
                or period <= date.fromisoformat(topic["report_period"])):
            continue
        row = reports.get(topic["subject"])
        if row is None or not _available(row, day):
            continue
        # Day-only snapshots conservatively wait until the day after ingestion.
        observed = _date(row, "EITIME")
        if observed < period or _date(row, "NOTICE_DATE") < period:
            raise ValueError("report predates period")
        if observed >= day:
            continue
        incoming.append(FinancialReport(
            subject=row["SECUCODE"], period=period, available=max(
                date.fromordinal(observed.toordinal()+1), _date(row, "NOTICE_DATE"), _date(row, "UPDATE_DATE")),
            source=f"东方财富 RPT_LICO_FN_CPD {_hash(row)}，年初至今，金额元，EPS及经营现金按元/股",
            revenue=row["TOTAL_OPERATE_INCOME"], parent_profit=row["PARENT_NETPROFIT"],
            eps=row["BASIC_EPS"], operating_cash_per_share=row["MGJYXJJE"]))
    return ReportFrame(day=day, closes={}, reports=sorted(incoming, key=lambda r: r.subject))
