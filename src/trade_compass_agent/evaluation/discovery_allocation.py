"""Evidence-specific exploration, bounded review allocation and dated feedback."""
from collections import defaultdict
from datetime import date
from itertools import zip_longest
from statistics import median
from typing import Literal

from pydantic import Field

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_shadow import _numeric
from trade_compass_agent.evaluation.discovery_valuation import _Data


class Pick(_Data):
    subject: str = Field(min_length=1)
    question: str = Field(min_length=1, max_length=500)
    check: Literal["cash_cover", "positive_eps", "positive_cash"]


class Allocation(_Data):
    reason: str = Field(min_length=1)
    picks: list[Pick] = Field(max_length=2)
    feedback_ids: list[str]


PROMPT = """
你有一次初筛和至多 slots 个独立深研名额。对比各机制的新增事实、定价分歧和反证价值。
按优先级选择零至 slots 个不同对象，可留空。每题提出下一期财报可检验的问题和一个必要条件 check：
cash_cover 为下期累计每股经营现金流不低于正 EPS，positive_eps 为下期累计 EPS 为正，
positive_cash 为下期累计每股经营现金流为正。单项通过不等于整个假设成立。
feedback 是此前已到期的记录。selected 为已分配，passed 为看过未选，unseen 为未展示。
报价为未复权行业相对涨幅百分点，不能验证经营假设。小样本勿外推。若有反馈，说明哪些经验改变了取舍
或为何不采纳，并引用所用的至少一个 feedback 键。没有时引用列表为空。禁止交易和通知。
只返回 {"reason":"说明优先顺序、未选和反馈依据","picks":[{"subject":"候选键","question":"可证伪问题",
"check":"cash_cover或positive_eps或positive_cash"}],"feedback_ids":["原样复制反馈键"]}。
"""


def candidates(facts, previous, actual, exclude, minimum_beat):
    """Keep the strict lane intact. Other lanes need distinct positive evidence."""
    queues = defaultdict(list)
    cohort = {}
    for code, item in sorted(facts.items()):
        if code in exclude:
            continue
        old, f = previous[code], actual[code]
        if min(f["MGJYXJJE"], f["BASIC_EPS"], f["PARENT_NETPROFIT"]) <= 0:
            continue
        if item["anchor"] not in {"above_range", "continuation"}:
            continue
        beat = item["beat_pct"]
        if beat is not None and beat < minimum_beat:
            continue
        gap = item["post_excess_pp"]
        coverage = f["MGJYXJJE"]/f["BASIC_EPS"]
        if item["reason"] == "eligible":
            kind = "双增长加速"
            strength = min(f["YSTZ"]-old["YSTZ"], f["SJLTZ"]-old["SJLTZ"])
        elif beat is not None and gap <= 0:
            kind, strength = "超公司预告", beat
        elif gap <= 0 and f["YSTZ"] > 0 and old["SJLTZ"] < 0 < f["SJLTZ"]:
            kind, strength = "归母增速转正", f["SJLTZ"]-old["SJLTZ"]
        elif (min(f["YSTZ"], f["SJLTZ"]) > 0 and item["pe"] < item["peer_pe"]
              and _numeric(old.get("BASIC_EPS")) and old["BASIC_EPS"] > 0
              and _numeric(old.get("MGJYXJJE")) and old["MGJYXJJE"] < old["BASIC_EPS"] and coverage >= 1):
            kind, strength = "现金覆盖改善", coverage
        else:
            continue
        cohort[code] = kind
        queues[kind].append((-strength, code))
    batches = zip_longest(*(sorted(queues[k]) for k in sorted(queues)))
    order = [pair[1] for batch in batches for pair in batch if pair is not None]
    return cohort, order[:16]


def price_feedback(start, end, cohort):
    """Require comparable shares, industry and prices at both closes, excluding self."""
    boards = defaultdict(dict)
    for code, a in start.items():
        b = end.get(code)
        if (not b or not a["BOARD_NAME"] or a["BOARD_NAME"] != b["BOARD_NAME"]
                or a["TOTAL_SHARES"] != b["TOTAL_SHARES"]
                or not all(_numeric(v) and v > 0 for v in
                           (a["CLOSE_PRICE"], b["CLOSE_PRICE"], a["TOTAL_SHARES"]))):
            continue
        boards[a["BOARD_NAME"]][code] = 100*(b["CLOSE_PRICE"]/a["CLOSE_PRICE"]-1)
    result = {}
    for code in cohort:
        group = boards[start[code]["BOARD_NAME"]]
        if code not in group:
            result[code] = {"gap": "missing_or_incomparable"}
        elif len(group) < 6:
            result[code] = {"gap": "thin_peers"}
        else:
            peers = [v for k, v in group.items() if k != code]
            result[code] = dict(excess_pp=group[code]-median(peers), peers=len(peers))
    return result


def settle_prices(state, frame):
    origin = frame.origin.isoformat()
    batch = state["cohorts"][origin]
    if (batch["due"] != frame.day.isoformat() or batch["market"] != frame.market_digest
            or "outcomes" in batch or frame.results.keys() != batch["pool"].keys()
            or batch.get("chosen") is None):
        raise ValueError("unmatched or unsettled allocation")
    batch.update(outcomes=frame.results, outcome_digest=frame.end_digest)
    summary = defaultdict(dict)
    for code, kind in batch["pool"].items():
        arm = "selected" if code in batch["chosen"] else "passed" if code in batch["shown"] else "unseen"
        stats = summary[kind].setdefault(arm, dict(positive=0, observed=0, gaps=0))
        row = frame.results[code]
        if "gap" in row:
            stats["gaps"] += 1
        else:
            stats["observed"] += 1
            stats["positive"] += int(row["excess_pp"] > 0)
    if summary:
        state.setdefault("feedback", {})["prices/"+origin] = dict(
            through=batch["due"], groups=dict(summary), selected={k: frame.results[k] for k in batch["chosen"]})


def settle_report(state, topic, report):
    test = topic.get("test")
    if not test or "resolved" in test:
        return
    check = test["check"]
    period = date.fromisoformat(test["period"])
    next_period = (report.period.year-period.year)*12 + report.period.month-period.month == 3
    extra = {}
    if not next_period:
        outcome = "missing_next_period"
    elif "operator" in test:
        from trade_compass_agent.evaluation.discovery_explore import future_result
        value, outcome = future_result(test, report)
        extra.update(value=value, operator=test["operator"], threshold=test["threshold"])
    else:
        hit = {"cash_cover": report.operating_cash_per_share >= report.eps > 0,
               "positive_eps": report.eps > 0, "positive_cash": report.operating_cash_per_share > 0}[check]
        outcome = "met" if hit else "failed"
    key = f"report/{report.subject}/{report.period}"
    test["resolved"] = key
    state.setdefault("feedback", {})[key] = dict(
        kind=test["kind"], check=check, question=test["question"], period=str(report.period),
        outcome=outcome, **extra,
        eps=str(report.eps), operating_cash_per_share=str(report.operating_cash_per_share))


def outcome_frame(origin, now, later, state):
    from trade_compass_agent.evaluation.discovery_pricing import _table
    from trade_compass_agent.evaluation.discovery_schedule import OutcomeFrame

    start, opening = _table(now, "TRADE_DATE")
    end, closing = _table(later, "TRADE_DATE")
    batch = state["cohorts"][str(origin)]
    if (start != origin or end <= start or end.isoformat() != batch["due"]
            or _hash(opening) != batch["market"]):
        raise ValueError("incorrect feedback window")
    return OutcomeFrame(day=end, origin=start, closes={}, market_digest=_hash(opening),
                        end_digest=_hash(closing), results=price_feedback(opening, closing, batch["pool"]))
