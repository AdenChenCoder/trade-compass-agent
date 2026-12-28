"""Opt-in expectation research. Never infer market consensus from realized growth."""
from collections import defaultdict
from statistics import median
from typing import Literal

from pydantic import Field

from trade_compass_agent.evaluation.discovery_marginal import feedback
from trade_compass_agent.evaluation.discovery_shadow import _numeric
from trade_compass_agent.evaluation.discovery_valuation import _Data


class Thesis(_Data):
    verdict: Literal["underpriced", "priced", "uncertain", "risk"]
    implied: str = Field(min_length=1, max_length=500)
    variant: str = Field(min_length=1, max_length=500)
    catalyst: str = Field(min_length=1, max_length=500)
    invalidate: str = Field(min_length=1, max_length=500)


def contrast(members):
    """Joint observations, unlike differences of unrelated marginal medians."""
    changes = {k: (1+r[0]/100)*(1+r[1]/100)-1 for k, r in members.items()
               if _numeric(r[0]) and _numeric(r[1])}
    if not changes:
        return [0, 0, 0]
    center = median(changes.values())
    paired = {k: r for k, r in members.items() if k in changes and all(_numeric(x) for x in r[4:6])}
    return [len(paired), sum(min(r[4:6]) > 0 and changes[k] < center for k, r in paired.items()),
            sum(max(r[4:6]) < 0 and changes[k] > center for k, r in paired.items())]


def revisions(rows):
    history = defaultdict(lambda: defaultdict(set))
    for org, day, report, eps in rows:
        history[org][day].add((report, eps))
    pairs = []
    for org, days in sorted(history.items()):
        if len(days) < 2:
            continue
        recent, prior = sorted(days, reverse=True)[:2]
        if any(len({eps for _, eps in days[d]}) != 1 for d in (prior, recent)):
            continue
        old, new = max(days[prior]), max(days[recent])
        pairs.append([org, prior, *old, recent, *new])
    return dict(pairs=pairs, median_delta_eps=median(p[6]-p[3] for p in pairs) if pairs else None)


def assess(answer, result, receipts):
    cited = {r["tool"] for k, r in receipts.items() if k in answer.evidence and r["status"] == "observed"
             and not (r["tool"] == "analyst_eps" and r.get("result", {}).get("next_year_gap"))}
    independent = sorted(cited.intersection({"valuation", "analyst_eps"}))
    result["anchors"] = independent
    if answer.signal == "opportunity" and result["attention"] == "review":
        if answer.expectation.verdict != "underpriced" or not independent:
            result.update(attention="silent", basis="unconfirmed_pricing_gap")


def calibration(book):
    cohorts = defaultdict(list)
    for f in book["forecasts"]:
        if "verdict" in f:
            cohorts[(f["regime"], f["verdict"], f["qualified"])].append(f)
    return [{"regime": r, "verdict": v, "qualified": q, "outcomes": feedback({"forecasts": rows})}
            for (r, v, q), rows in sorted(cohorts.items())]


SEARCH = """
探索价格可能低估的可持续变化，也检验已定价和价值陷阱。gap_research.pairs 按行业给出
[营收与利润同比均可用家数,两者正且两日复合涨幅低于行业中位家数,两者负且涨幅高于中位家数]。
仅供寻找分歧，非公告后的价格反应或排序。自主决定方向和停止。历史反馈按市场环境、当时判断、
是否通过机会复核门槛分组，小样本不外推。只按截面内可核对资料研究，禁用事后知识。
"""
STUDY = """
终局必须另加顶层 expectation 对象，fetch 不填。格式为
{"verdict":"underpriced或priced或uncertain或risk","implied":"现价要求和期限","variant":"证据与市场假设的差异",
"catalyst":"何事何时可能纠偏","invalidate":"什么证据能推翻"}。不足处明确写未知。
优先找能区分经营改善和估值扩张的证据。analyst_eps.revisions.pairs 为同机构最近两个有预测日期的
[机构,旧日期,旧报告,旧EPS,新日期,新报告,新EPS]，无配对不等于未修正。检验样本偏差及倍数收缩情景。
机会 review 需 underpriced，除新增经营或公告正文依据外还需在 evidence 引用当日 observed 的
valuation 或 analyst_eps，解释其能否支持分歧。缺失不可当作市场未预期。风险仍独立判断。
如有把握可预测20交易日相对同行表现，其他期限独立评估。无法量化则 abstain。
"""
