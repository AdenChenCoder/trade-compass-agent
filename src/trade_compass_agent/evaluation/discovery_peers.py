"""Same-industry follow-through and prospective, fully observed cohort comparisons."""
from collections import Counter, defaultdict
from statistics import mean, median


def revisit(state, topic, result):
    """Return the original screen only after the selected issuer has a final decision."""
    parent = state["topics"].get(topic.get("peer_parent"))
    screen = parent if parent is not None else topic
    book = state["frontier"]
    board = screen["direction"]["board"]
    completed = screen.setdefault("peer_reviews", [])
    if parent is not None:
        code = topic["subject"]
        del screen["summaries"][code]
        del screen["details"][code]
        screen.pop("reopened", None)
        completed.append(dict(subject=code, question=result.question, decision=result.action,
                              expectation=result.expectation.model_dump(), attention=topic["previous"]["assessment"]["attention"]))
        if screen["summaries"]:
            screen.update(status="open", reserve=1, question="还有值得独立核验的同行吗？")
            return screen
    members = book["groups"].get(board, [])
    order = [item["subject"] for item in completed]
    row = dict(board=board, after=book["day"], due=state["index"]+state["marginal"],
               sessions=state["marginal"], order=order, skipped=sorted(screen["summaries"]),
               factors=dict.fromkeys(members, 1.), state="pending", reason=result.reason)
    if len(members) < 6 or not set(order + row["skipped"]) <= set(members):
        row.update(state="gap", ended=book["day"])
    book["comparisons"].append(row)
    return None


def advance(book, returns, index, day):
    for row in book.setdefault("comparisons", []):
        if row["state"] != "pending":
            continue
        factors = row["factors"]
        missing = factors.keys() - returns.keys()
        if missing:
            row.update(state="gap", ended=day, missing=sorted(missing))
            continue
        for code in factors:
            factors[code] *= 1 + returns[code][1]/100
        if row["due"] == index:
            order = row["order"]
            cohorts = dict(first=order[:1], additional=order[1:], skipped=row["skipped"])
            excess = {k: 100*(v-median(x for c, x in factors.items() if c != k)) for k, v in factors.items()}
            row.update(state="scored", ended=day,
                       outcomes={role: {k: excess[k] for k in codes} for role, codes in cohorts.items()})


def feedback(book):
    groups = defaultdict(list)
    for row in book["comparisons"]:
        groups[row["sessions"]].append(row)
    report = []
    for sessions, rows in groups.items():
        settled = [r["outcomes"] for r in rows if r["state"] == "scored"]
        paired = [median(r["additional"].values())-next(iter(r["first"].values()))
                  for r in settled if r["additional"]]
        stats = {}
        for role in ("first", "additional", "skipped"):
            values = [v for r in settled for v in r[role].values()]
            if values:
                stats[role] = dict(n=len(values), median_pp=median(values), positive_share=mean(v > 0 for v in values))
        report.append(dict(sessions=sessions, states=dict(Counter(r["state"] for r in rows)), cohorts=stats,
                           paired_boards=len(paired), median_additional_minus_first_pp=median(paired) if paired else None))
    return report


PROMPT = """
同一行业可连续研究不同公司。区分最能反证行业假设的样本与上行分歧最有依据的样本。
peer_feedback 为同账本不同观察期的同行超额，first 首选、additional 追加、skipped 当时未选。
paired_boards 仅含有追加且完整到期的行业观察，比较追加中位超额与首选。小样本、缺口均不能推断胜率。
"""
MEMBERS = """
peer_reviews 为本行业本日已查结论。summaries 只含仍可选的公司，历史 calculations 保留当次样本，
新 probe 只计算剩余样本。每次可选一名，研究结束会回到本行业，无需预设名额。比较剩余候选，
在 reason 中说明取舍，若追加需指出前一家公司无法回答的新问题、可能改变行动的证据及放弃其他候选的理由。
不要换家公司重复同一检查。没有独立价值就 selection 为 null 且省略 probe，交回市场阶段。
"""


def alternatives(book, overview, board):
    visited = {entry["board"] for entry in book["history"]} | {board}
    return {k: v for k, v in overview.items() if k not in visited}


COMPARE = """
本轮决定把下一次研究机会用在本行业、交还全市场复核还是结束本行业。outside 为未查行业概览，按行业统计口径。
除原字段外，必须另填顶层 "outside_board"（从 outside 严格复制最有竞争力的备选行业键，比较不表示推荐），
以及 "decision_test"（什么具体新证据能改变当前行动）。reason 比较它与剩余同行中最值得调查的具体对象及停止。
同一个解释换一家公司、再看一次利润质量或低估值本身都不够。未出现能改变行动的独立分歧，或其他方向更值得看，
请用 selection 为 null 且不提交 probe，将备选交给独立复核。不要返回 redirect。
"""
