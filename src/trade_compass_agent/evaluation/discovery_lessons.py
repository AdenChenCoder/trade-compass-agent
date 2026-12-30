"""Reversible comparisons of public hypotheses. Never train on owner data or later prices."""
from collections import Counter, defaultdict
from datetime import date
from typing import Literal

from pydantic import Field

from trade_compass_agent.evaluation.discovery_valuation import _Data


class Check(_Data):
    finding: Literal["supported", "refuted", "unresolved"]
    reason: str = Field(min_length=1, max_length=500)
    next_method: Literal["earnings", "cycle", "valuation", "sector", "event", "risk"] | None = None
    limitation: str = Field(min_length=1, max_length=500)


class Transfer(_Data):
    mechanism: Literal["cash_conversion", "cycle", "nonrecurring", "expectations", "financing", "event_timing"]
    scope: Literal["issuer", "industry", "cross_industry"]
    test: Literal["cash_flow", "margin", "recurring_profit", "forecast_revision", "balance_sheet", "filing"]
    valid_until: date


def transfer_cases(rows, packet):
    """Contradictory reviews suspend a method, independently of later returns."""
    index = {r["id"]: r for r in rows}
    groups = defaultdict(Counter)
    day = packet["day"]
    for child in rows:
        check = child.get("hypothesis_check") or {}
        parent = index.get((child.get("previous") or {}).get("id"))
        if not parent or not child.get("transfer") or check.get("finding") not in {"refuted", "supported"}:
            continue
        spec = Transfer.model_validate(child["transfer"])
        if (not parent["day"] < child["day"] < day <= spec.valid_until.isoformat()
                or parent["subject"] != child["subject"]
                or (parent.get("condition") or {}).get("next_id") != child["id"]
                or any((r.get("market") or {}).get("conflict") or not any(
                    e.get("quote") and e["status"] == "observed" and e["day"] == r["day"]
                    for e in r["evidence"]) for r in (parent, child))):
            continue
        if spec.scope == "issuer" and packet.get("subject") != child["subject"]:
            continue
        if spec.scope == "industry" and (not parent.get("board") or parent["board"] != child.get("board")
                                          or parent["board"] != packet.get("current_board")):
            continue
        # Accounting ratios are not comparable merely because the model chose a broad scope.
        # Keep only procedural checks across industries, including anonymous market scans.
        if spec.scope == "cross_industry" and spec.test not in {"filing", "forecast_revision"}:
            if (not parent.get("board") or parent["board"] != child.get("board")
                    or parent["board"] != packet.get("current_board")):
                continue
        groups[spec.mechanism, spec.test][check["finding"]] += 1
    return [dict(mechanism=m, test=t, supported=c["supported"], refuted=c["refuted"],
                 state="conflict" if len(c)>1 else "tentative") for (m,t), c in sorted(groups.items())]


def summarize(items, day):
    """Only closed, source-verified links. The price sample has its own observation clock."""
    by_id = {row["id"]: row for row in items}
    counts = defaultdict(Counter)
    for child in items:
        check = child.get("hypothesis_check")
        parent = by_id.get((child.get("previous") or {}).get("id"))
        if (not check or not parent or check["finding"] == "unverified" or child["day"] >= day
                or not parent["day"] < child["day"] or child["subject"] != parent["subject"]
                or (parent.get("condition") or {}).get("next_id") != child["id"]):
            continue
        method = check["original_method"]
        prices = parent.get("outcome") or {}
        group = counts[(method, check["finding"], check["next_method"], prices.get("sessions"))]
        group["observations"] += 1
        if prices.get("state") == "scored" and prices["end"] < day:
            group["matured"] += 1
            group["outperformed"] += int(prices["excess_pp"] > 0)
    return [dict(method=m, finding=f, proposed_probe=p, sessions=n, observations=c["observations"],
                 matured=c["matured"], outperformed=c["outperformed"])
            for (m, f, p, n), c in counts.items()]


def recall(rows, packet, mode):
    """Rebuild from verified edges on each claim. Never copy free text, prices or holdings."""
    index = {row["id"]: row for row in rows}
    cases = Counter()
    for child in rows:
        check = child.get("hypothesis_check")
        if not check or check["finding"] == "unverified" or child["day"] >= packet["day"]:
            continue
        parent = index.get((child.get("previous") or {}).get("id"))
        if (not parent or parent["subject"] != child["subject"] or parent["day"] >= child["day"]
                or (parent.get("condition") or {}).get("next_id") != child["id"]
                or any((r.get("market") or {}).get("conflict") for r in (parent, child))):
            continue
        def sources(row):
            return tuple(sorted({ref["kind"] for ref in row["evidence"]
                                 if ref["status"] == "observed" and ref.get("quote") and ref["day"] == row["day"]}))
        before, after = sources(parent), sources(child)
        if before and after:
            suggestion = check["next_method"] if mode == "reflect" and check["finding"] != "unresolved" else None
            cases[(child["subject"] == packet["subject"], check["original_method"], before, after,
                   check["finding"], suggestion)] += 1
    if not cases:
        return
    history = []
    for (same, method, before, after, finding, proposed), count in cases.items():
        row = dict(same_subject=same, method=method, initial_sources=list(before),
                   review_sources=list(after), finding=finding, observations=count)
        if mode == "reflect":
            row["suggested_method"] = proposed
        history.append(row)
    packet["method_cases"] = history
    if mode == "reflect":
        packet["compare_methods"] = True


def review_changes(state, packet):
    """Find evidence worth checking, never infer a verdict from a revision."""
    import json

    code = packet["subject"]
    old_day, day = packet["wake"]["after"], packet["day"]
    if old_day >= day:
        return
    views = []
    for when in (old_day, day):
        key = f"{when}/{code}"
        doc = state["docs"].get(key)
        if not doc or (doc["id"], doc["available"], doc["subject"]) != (key, when, code):
            return
        views.append(json.loads(doc["text"]))
    changes = disclosure_changes(code, old_day, day, *views)
    if changes:
        packet["review_changes"] = changes


def disclosure_changes(code, old_day, day, old, new):
    from trade_compass_agent.evaluation.discovery_shadow import _numeric

    known = {a[0] for a in old.get("公告ID标题入库时间节选", [])}
    changes = {}
    articles = [key for key, _, stamp in new.get("公告ID标题入库时间节选", [])
                if key not in known and old_day < stamp[:10] <= day]
    if articles:
        changes["new_article_ids"] = articles
    a, b = old.get("财务"), new.get("财务")
    if all(r and r.get("SECUCODE") == code and r.get("REPORTDATE")
           and all(r.get(k) and r[k][:10] <= when for k in ("NOTICE_DATE", "UPDATE_DATE"))
           and r["REPORTDATE"][:10] < when for r, when in ((a, old_day), (b, day))):
        prior, current = a["REPORTDATE"][:10], b["REPORTDATE"][:10]
        if prior < current:
            changes["different_periods"] = [prior, current]
        elif prior == current and old_day < b["UPDATE_DATE"][:10]:
            fields = [k for k in ("YSTZ", "SJLTZ")
                      if _numeric(a.get(k)) and _numeric(b.get(k)) and a[k] != b[k]]
            if fields:
                changes["same_period_revision"] = dict(period=current, fields=fields)
    return changes


def context(bot, state, packet, mode=None):
    if packet.get("wake") and "online" in packet:
        topic = state["topics"][state["lease"]["key"]]
        from trade_compass_agent.evaluation.discovery_tracking import linked
        if linked(state, topic, packet["wake"]):
            packet["hypothesis_to_check"] = topic["previous"]["expectation"]
            if mode == "transfer":
                packet["extract_transfer"] = True
                review_changes(state, packet)
    study = mode in ("cases", "reflect", "transfer") and "online" in packet and packet.get("subject")
    if not (study or "market" in packet or "summaries" in packet):
        return
    if not any(e.get("result", {}).get("hypothesis_check") for e in state["events"] if e["action"] == "reviewed"):
        return
    from trade_compass_agent.bots.discovery_review import project

    rows = project(bot["id"], bot, state, {}, {})["items"]
    if mode == "transfer":
        current = dict(packet)
        if study:
            import json
            source = state["docs"][f"{packet['day']}/{packet['subject']}"]
            current["current_board"] = json.loads(source["text"])["本日"]["BOARD_NAME"]
        if cases := transfer_cases(rows, current):
            packet["transfer_cases"] = cases
        return
    if study:
        recall(rows, packet, mode)
        return
    if lessons := summarize(rows, packet["day"]):
        packet["research_lessons"] = lessons


CHECK_PROMPT = """
hypothesis_to_check 是上轮原假设。若有新依据，可在最终研究中给出 hypothesis_check：
{"finding":"supported、refuted或unresolved之一","reason":"新事实如何检验原假设",
"next_method":"下次值得优先验证的方法或null","limitation":"局限和不适用条件"}。
方法仅限已有 method 枚举。以 quote 或 fact 引用新资料。价格表现、触发条件或材料不足不能证明机制成立或失败。
"""
LESSON_PROMPT = """
research_lessons 仅为此前公开研究的复核统计。finding 是模型复核意见，matured 是独立到期价格样本数，
outperformed 是其中跑赢同行数。不得把收益当成假设成立，或把 proposed_probe 当成规则。
选择研究方向时考虑历史反例和替代检查，结合当前证据判断是否适用，说明保留或改变研究路径的理由。
"""

CASE_PROMPT = """
method_cases 是此前经核对的公开研究经历。initial_sources 和 review_sources 是实际引用的资料类别，
finding 只是当时的模型判断。不同假设可使用相同资料，次数不代表独立样本或方法胜率。
历史经历不是本次证据，不能据此认定当前公司有同样事实。
"""
REFLECT_PROMPT = """
自主反思本次研究路径。在 reason 中说明过去方法的适用边界、反例或相互矛盾之处，
比较沿用当前路径和替代检验能否区分本次竞争解释。suggested_method 是当时提出、未经验证的方法，
可以拒绝；说明本轮选择的证据会如何改变判断。只用本轮允许的工具，避免重复已取得的证据，
若缺乏有价值的区分性证据可等待或停止。不要为体现经验而改变决定。
"""

EXTRACT = """
最终复核时若能抽象出可检验机制，在 hypothesis_check 之外给出 transfer，否则省略。
{"mechanism":"cash_conversion|cycle|nonrecurring|expectations|financing|event_timing",
"scope":"issuer|industry|cross_industry","test":"cash_flow|margin|recurring_profit|forecast_revision|balance_sheet|filing",
"valid_until":"YYYY-MM-DD"}。每字段仅选一值。在复核 limitation 解释适用边界和失效依据，
仅可迁移核验方法，不外推公司事实。没有适用期限依据时省略。fetch 时不得填写。
"""
APPLY = """
transfer_cases 是过往假设的复核计数，不是方法胜率。只迁移检验思路，不能据此判断当前事实。
conflict 表示同一机制和检验下出现相反结论，暂停采纳建议，独立核查本次证据。
tentative 也需核实适用条件。对照当前主营业务、利润形成机制、期间、会计口径和证据可得性，
在 reason 说明哪一项可比，哪一项不可比。行业相同也不代表可比。缺少依据时拒绝迁移，
不要强求改选或补查。跨行业仅可参考核查流程，不移植指标阈值。证据不足可停止。
"""


def revisit(root, state, packet):
    """Surface new issuer disclosures without reactivating closed or owner-controlled tasks."""
    from trade_compass_agent.evaluation.discovery_market import frozen_closes
    from trade_compass_agent.evaluation.discovery_shadow import _visible

    day = packet["day"]
    before, current = frozen_closes(root, packet["market"], day, state)
    _, titles = _visible(current)
    candidates = []
    for topic in state["topics"].values():
        last = topic.get("previous") or {}
        if (topic["status"] != "closed" or topic.get("watch") or topic.get("taken_over")
                or not last.get("expectation") or last.get("proposal")):
            continue
        code = topic["subject"]
        if code not in current["market"]:
            continue
        articles = [a for a in titles.get(code[:6], []) if a[0] not in before["notices"]
                    and current["notices"][a[0]]["notice_date"][:10] == day]
        if articles:
            candidates.append(dict(subject=code, board=current["market"][code]["BOARD_NAME"],
                                   thesis=last["expectation"], method=last.get("method"), articles=articles))
    if candidates:
        packet["revisit"] = candidates
