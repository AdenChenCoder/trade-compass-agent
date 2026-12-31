"""Daily sector exploration, conditional signals and prospective calibration."""
from datetime import date
from statistics import mean, median
from typing import Literal

from pydantic import Field, field_validator

from trade_compass_agent.evaluation.agent_research import _hash

from trade_compass_agent.evaluation.discovery_valuation import _Data


class HoldingSnapshot(_Data):
    scope: str = Field(min_length=1)
    day: date
    symbols: tuple[str, ...]

    @field_validator("symbols")
    @classmethod
    def canonical(cls, symbols):
        return tuple(sorted(set(symbols)))


class Signal(_Data):
    kind: Literal["breadth", "lag"]
    subject: str = Field(min_length=1)
    threshold: float = Field(gt=0, le=100, strict=True)
    until: date
    question: str = Field(min_length=1, max_length=500)


class Forecast(_Data):
    sessions: int = Field(gt=0, strict=True)
    probability: float = Field(ge=0, le=1, strict=True)


def metrics(rows, held):
    """The caller supplies only same-close observations for one isolated book."""
    boards, quotes = {}, {}
    for code, (board, change) in rows.items():
        if board:
            boards.setdefault(board, {})[code] = change
    for board, members in boards.items():
        if len(members) < 5:
            continue
        for code in held.intersection(members):
            quotes[code] = dict(board=board, lag=median(v for k, v in members.items() if k != code)-members[code])
    return {b: 100*sum(v > 0 for v in m.values())/len(m) for b, m in boards.items() if len(m) >= 5}, quotes


def advance(s, frame, scope):
    positions = frame.positions
    if positions is not None and (not scope or positions.scope != scope or positions.day != frame.day):
        raise ValueError("unauthorized or stale holdings")
    held = set(positions.symbols) if positions else set()
    breadth, holdings = metrics(frame.returns, held)
    book = s.setdefault("frontier", dict(signals=[], forecasts=[]))
    day = str(frame.day)
    book["positions_digest"] = _hash(positions.model_dump(mode="json") if positions else None)
    book.update(day=day, holdings=holdings if positions else None, breadth=breadth, history=[], shortlist=[],
                hits=[], stopped=False)
    for w in book["signals"]:
        if w["kind"] == "lag" and w["state"] == "ready":
            if not positions:
                continue
            if w["subject"] not in held:
                w.update(state="removed", ended=day)
        if w["state"] != "waiting":
            continue
        code = w["subject"]
        value = breadth.get(code)
        if w["kind"] == "lag":
            if positions and code not in held:
                w.update(state="removed", ended=day)
                continue
            value = holdings.get(code, {}).get("lag")
        w["checks"].append(dict(day=day, value=value))
        if day <= w["until"] and value is not None and value >= w["threshold"]:
            w.update(state="ready", ended=day)
        elif day >= w["until"]:
            w.update(state="expired", ended=day)
    for w in book["signals"]:
        if w["state"] == "ready" and (w["kind"] != "lag" or positions):
            book["hits"].append({k: v for k, v in w.items() if k != "checks"} | {"hit": w["checks"][-1]})
    for f in book["forecasts"]:
        if f["state"] != "pending":
            continue
        factors = f["factors"]
        missing = factors.keys() - frame.returns.keys()
        if missing:
            f.update(state="gap", missing=sorted(missing), ended=day)
            continue
        for code in factors:
            factors[code] *= 1 + frame.returns[code][1]/100
        if s["index"] == f["due"]:
            peers = [v for k, v in factors.items() if k != f["subject"]]
            excess = 100*(factors[f["subject"]]-median(peers))
            f.update(state="scored", ended=day, excess_pp=excess)
            if f["probability"] is not None:
                f["brier"] = (f["probability"]-int(excess > 0))**2
    # Preserve the original universe for this day's prospective predictions only.
    if s.get("gap_mode"):
        if not frame.returns and not (s.get("native_research") and frame.unpriced):
            raise ValueError("empty market")
        book["market_breadth"] = mean(int(v > 0) for _, v in frame.returns.values()) if frame.returns else None
    book["groups"] = {}
    for code, (board, _) in frame.returns.items():
        book["groups"].setdefault(board, []).append(code)


def decide(book, answer, options):
    shortlist = answer.shortlist
    if (len(set(shortlist)) != len(shortlist) or not set(shortlist) <= options.keys()
            or (shortlist and (not answer.selection or answer.selection.subject in shortlist))):
        return False
    active = {(x["kind"], x["subject"]) for x in book["signals"] if x["state"] == "waiting"}
    proposals = []
    for signal in answer.signals:
        pool = book["breadth"] if signal.kind == "breadth" else book["holdings"] or {}
        key = signal.kind, signal.subject
        if signal.subject not in pool or key in active or str(signal.until) <= book["day"]:
            return False
        active.add(key)
        proposals.append(dict(signal.model_dump(mode="json"), after=book["day"], state="waiting", checks=[]))
    book["signals"].extend(proposals)
    for w in book["signals"]:
        if w["state"] == "ready" and (w["kind"] != "lag" or book["holdings"] is not None):
            w.update(state="reviewed", review_day=book["day"], decision=answer.reason)
    book.update(hits=[], shortlist=shortlist, stopped=answer.selection is None)
    return True


def register(s, topic, answer):
    if not answer.forecast and not s.get("marginal"):
        return
    book = s["frontier"]
    code = topic["subject"]
    members = book["groups"].get(topic["direction"]["board"], [])
    f = answer.forecast
    values = f.model_dump() if f else dict(sessions=s["marginal"], probability=None, abstain=answer.abstain)
    row = dict(values, subject=code, method=answer.method, after=book["day"],
               due=s["index"]+values["sessions"], state="pending", factors=dict.fromkeys(members, 1.0),
               question=answer.question, source=s["receipts"][-1])
    if code not in members or len(members) < 5:
        row.update(state="gap", ended=book["day"])
    if s.get("gap_mode"):
        assessment = topic["previous"]["assessment"]
        breadth = book["market_breadth"]
        row.update(verdict=answer.expectation.verdict, qualified=assessment["attention"] == "review"
                   and assessment["signal"] == "opportunity",
                   regime="up" if breadth >= .65 else "down" if breadth <= .35 else
                   "mixed" if .4 <= breadth <= .6 else "other")
        if len(members) < 6:
            row.update(state="gap", ended=book["day"])
    if "survey" in book:
        screen = topic["previous"].get("screen", {})
        board = topic["direction"]["board"]
        move = screen.get("movement")
        row["entry"] = dict(
            bulletin=code in book["bulletins"].get(board, {}),
            matched=bool(screen.get("matched")),
            pricing="unknown" if not move else "up_discount" if move["implied"] > 0 and move["multiple"] < 0
            else "down_expansion" if move["implied"] < 0 and move["multiple"] > 0 else "other")
        if book.get("sector_checks") and topic["direction"].get("as_of") == book["day"]:
            from trade_compass_agent.evaluation.discovery_sectors import exposure
            if outcome := exposure(book, board, code):
                row["entry"]["sector_check"] = outcome
        if book.get("outlook", {}).get("status") == "observed":
            row["entry"]["pending_guidance"] = bool(screen.get("outlook"))
            if book["outlook"].get("split_quarters"):
                outlook = screen.get("outlook") or {}
                quarter = outlook.get("quarter")
                if quarter and not screen.get("conflicts"):
                    row["entry"]["implied_quarter"] = (
                        "positive" if quarter["low_yuan"] > 0 else
                        "negative" if quarter["high_yuan"] < 0 else "includes_zero")
                elif "sector_checks" in book and not screen.get("conflicts"):
                    from trade_compass_agent.evaluation.discovery_quarter import first_quarter
                    if first_quarter(outlook):
                        row["entry"]["first_quarter"] = (
                            "positive" if outlook["low"] > 0 else "negative" if outlook["high"] < 0 else "includes_zero")
            if book["outlook"].get("scan_recurring") and not screen.get("conflicts"):
                from trade_compass_agent.evaluation.discovery_recurring import direction
                pair = direction(screen.get("outlook") or {})
                if pair:
                    row["entry"]["recurring_change"] = pair
    book["forecasts"].append(row)


def context(book, packet):
    stats = {}
    for f in book["forecasts"]:
        if f.get("probability") is None:
            continue
        key = f"{f['method']}/{f['sessions']}"
        group = stats.setdefault(key, dict(scores=[], gaps=0, pending=0))
        if f["state"] == "scored":
            group["scores"].append(f["brier"])
        elif f["state"] == "gap":
            group["gaps"] += 1
        elif f["state"] == "pending":
            group["pending"] += 1
    for group in stats.values():
        scores = group.pop("scores")
        group.update(n=len(scores), brier=mean(scores) if scores else None)
    packet["calibration"] = stats
    if "market" in packet:
        packet["frontier"] = {k: book[k] for k in ("history", "shortlist", "hits", "holdings", "breadth")}
        packet["frontier"]["waiting"] = [[w["kind"], w["subject"]] for w in book["signals"]
                                         if w["state"] == "waiting"]


MARKET = """
你负责整日多方向研究。每次只启动一个方向。可在顶层另加 shortlist 数组，按价值列出其余独立候选行业原键，
不含本次选择。每个方向结束后会重新看到剩余市场，可增删或重排候选。没有方向数目标。
frontier.history 是今日已查方向。结合刚得到的反证，比较下一个独立问题的新增价值与停止的理由。
可选择完全不同的机制。若只会重复检验、或没有值得继续的问题，selection 为 null 且 shortlist 为空，说明停止依据。
优先解释 hits 对判断的影响。可选顶层 signals 数组，元素为
{"kind":"breadth或lag","subject":"原键","threshold":正数,"until":"未来YYYY-MM-DD","question":"触发时要检验的问题"}。
breadth 是行业有效行情上涨家数占比%，lag 是当前授权持仓落后同业其他成员日涨跌中位数的百分点。
仅可用 frontier.breadth 或 holdings 对应键，达到或超过阈值时触发。holdings 为 null 表示不可用。
waiting 中的条件不要重复提交。不因短期涨跌直接建议换股。
"""
COMPANY = """
个股结束或登记等待不妨碍其他方向。仅在有依据时可在最终判断顶层提交
"forecast":{"sessions":正整数,"probability":0到1之间数字}，代表从本次收盘起经指定观察日后，
该股复合涨幅严格超过当日固定同行复合涨幅中位数的概率。不得在 fetch 时提交。没有依据就省略。
"""
CALIBRATION = """
calibration 按研究方法/观察期汇总到期样本数 n、平均 Brier 分数（越小越好）、缺失和未到期数。
勿把小样本、缺失或模型自身判断当成胜率。当前方向完成后由市场阶段独立决定下一步，禁止 redirect。
"""


def stop(book, state):
    for item in book["signals"] + book["forecasts"] + book.get("comparisons", []):
        if item["state"] in {"ready", "waiting", "pending"}:
            item.update(state=state, ended=book["day"])
    book.update(stopped=True, hits=[])
