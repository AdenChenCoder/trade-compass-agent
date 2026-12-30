"""Research methods and typed evidence checks for adaptive online observations."""
from datetime import date
from statistics import median
from typing import Literal

from pydantic import Field, model_validator

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_online import Review, assessment
from trade_compass_agent.evaluation.discovery_shadow import _numeric
from trade_compass_agent.evaluation.discovery_valuation import _Data

REPORT = "RPT_F10_FINANCE_MAINFINADATA"
FIELDS = {
    "KCFJCXSYJLR": "扣非归母净利润元", "PARENTNETPROFIT": "归母净利润元",
    "NETCASH_OPERATE_PK": "经营现金流净额元", "NETCASH_INVEST_PK": "投资现金流净额元",
    "NETCASH_FINANCE_PK": "筹资现金流净额元", "ZCFZL": "资产负债率%",
    "CHZZTS": "存货周转天数", "YSZKZZTS": "应收账款周转天数",
    "DJD_DEDUCTDPNP_QOQ": "单季扣非归母净利润环比%",
}


def industry(code, market, reports):
    board = market[code]["BOARD_NAME"]
    peers = {k: r for k, r in reports.items() if k != code and board and k in market
             and market[k]["BOARD_NAME"] == board and _numeric(r.get("YSTZ")) and _numeric(r.get("SJLTZ"))}
    if len(peers) < 5:
        return dict(gap="thin_sample", peers=len(peers))
    return dict(peers=len(peers), sample_hash=_hash(peers),
                median_revenue_growth_pct=median(r["YSTZ"] for r in peers.values()),
                median_profit_growth_pct=median(r["SJLTZ"] for r in peers.values()))


def quality(rows, code, day):
    visible, missing = [], []
    last = None
    for row in rows:
        period = date.fromisoformat(row["REPORT_DATE"][:10])
        if row["SECUCODE"] != code or period > day or (last and period >= last):
            raise ValueError("unbound financial indicators")
        last = period
        # No ingestion timestamp in this feed. Require both source dates before the close.
        if not all(row.get(k) and period <= date.fromisoformat(row[k][:10]) < day
                   for k in ("NOTICE_DATE", "UPDATE_DATE")):
            missing.append(str(period))
            continue
        if not any(_numeric(row.get(k)) for k in FIELDS):
            missing.append(str(period))
            continue
        visible.append(row)
    if not visible:
        return dict(gap="no_visible_indicators", missing=missing)
    return dict(rows=visible[:4], fields=FIELDS, missing=missing,
                basis="损益、现金流为年初至今累计。无入库时间，按公告与更新日次日估算可见性。")


class Fact(_Data):
    period: date
    field: str
    value: float = Field(strict=True)


class Decision(Review):
    method: Literal["earnings", "cycle", "valuation", "sector", "event", "risk"]
    signal: Literal["opportunity", "risk", "none"]
    why_now: str = Field(min_length=1, max_length=600)
    quote: str | None = Field(default=None, max_length=300)
    fact: Fact | None = None

    @model_validator(mode="after")
    def coherent(self):
        if (self.attention == "review" and self.signal == "none"
                and not (self.action != "fetch" and (getattr(self, "correction", None) or "").strip())):
            raise ValueError("review requires a signal")
        return self


def identity(receipt):
    """Do not promote the same filing or statement merely because it was downloaded again."""
    result = receipt["result"]
    if receipt["tool"].startswith("pdf/"):
        return result["sha256"]
    if "rows" in result:
        if receipt["tool"] in ("quality_yoy", "income_yoy", "cash_yoy"):
            return _hash([receipt["tool"], result["rows"]])
        return _hash([receipt["tool"], result["rows"][0]])
    return receipt["digest"]


def supports(answer, receipt):
    data = receipt["result"]
    if receipt["tool"].startswith("pdf/"):
        quote = "".join((answer.quote or "").split())
        return len(quote) >= 6 and quote in "".join(data["excerpt"].split())
    if not answer.fact or not data.get("rows"):
        return False
    row = data["rows"][0]
    key = answer.fact.field
    fields = FIELDS if receipt["tool"] == "quality" else (
        "BASIC_EPS", "MGJYXJJE", "TOTAL_OPERATE_INCOME", "PARENT_NETPROFIT", "YSTZ", "SJLTZ")
    if receipt["tool"] in ("quality_yoy", "income_yoy", "cash_yoy"):
        from trade_compass_agent.evaluation.discovery_value import SOURCES
        fields = SOURCES[receipt["tool"]][1]
    return (key in fields and _numeric(row.get(key)) and row[key] == answer.fact.value
            and (row.get("REPORT_DATE") or row["REPORTDATE"])[:10] == str(answer.fact.period))


def evaluate(answer, pricing, receipts, seen):
    """Only the current, cited, observed and previously unseen evidence can qualify."""
    result = assessment(answer, pricing, False)
    eligible = [k for k, r in receipts.items() if k in answer.evidence and r["status"] == "observed"
                and identity(r) not in seen and supports(answer, r)]
    result.update(signal=answer.signal, supporting_ids=eligible)
    tools = {r["tool"] for k, r in receipts.items() if k in answer.evidence and r["status"] == "observed"}
    checks = {"earnings": bool(tools & {"quality", "quality_yoy", "income_yoy"}),
              "cycle": bool(tools & {"quality", "financials", "quality_yoy", "income_yoy"}),
              "valuation": "valuation" in tools, "sector": "peers" in pricing.get("industry", {})
              and not pricing["industry"].get("gap"), "event": any(k.startswith("pdf/") for k in tools),
              "risk": bool(eligible)}
    if answer.signal == "none" and answer.attention == "review":
        # Only FollowUp can request a correction. Delivery separately verifies
        # the original publication, active session and fresh supporting evidence.
        result.update(attention="silent", basis="correction_only" if eligible else "no_new_verified_reference")
    elif answer.attention == "silent":
        result["basis"] = "model_silent"
    elif not eligible:
        result["basis"] = "no_new_verified_reference"
    elif not checks[answer.method]:
        result["basis"] = "method_evidence_gap"
    elif answer.signal == "risk":
        result.pop("gap", None)
        result.update(attention="review", basis="risk_evidence")
    elif result.get("conditional_return_pct", {}).get("unchanged", 0) > 0:
        result.update(attention="review", basis="conditional_opportunity")
    else:
        result["basis"] = "insufficient_return_evidence"
    return result


_METHODS = """
每轮在原 JSON 加 method、signal、why_now 三项。method 选择研究方法，可随证据改变：
earnings 区分扣非与一次性损益，cycle 检验盈利高点能否延续，valuation 比较历史估值和盈利门槛，
sector 核查行业与个股变化能否分离，event 核对事件时点、审批与执行，risk 检查债务、现金流和风险敞口。
申请 review 时按最终方法引用已取得证据：earnings 需 quality，cycle 需 quality 或 financials，
valuation 需 valuation，sector 需有可用 industry 同期同行比较，event 需公告，risk 需核实风险依据。
<allowance>按信息价值决定是否追加，说明哪种结果会改变判断。
信息重复、无法区分解释、或已足够时主动停止，不要为用完额度取数。注意新下载不代表新披露。
signal 必须为 opportunity、risk 或 none。why_now 说明信息增量、时效和用户为何值得关注或保持安静。
风险和机会分别评估。风险不要求增长预测，区分拟议上限和实际发生额。机会须说明增长假设依据。
只在本题有值得及时复核的增量证据时选 review，且必须引用对应回执完整ID，并在 JSON 加以下一种依据：
quote 逐字摘录公告原文6至300字，或 fact={"period":"YYYY-MM-DD","field":"字段键","value":数值}
精确引用 quality 或 financials 最新一行指标，不能填推算值或舍入值。其余字段可省略。仅供内部复核。
"""


PROMPT = _METHODS.replace("<allowance>", "online.remaining 是扣除其他课题和解读额度后还可请求的次数。")


class AdditionalCheck(_Data):
    tool: str = Field(min_length=1)
    question: str = Field(min_length=1, max_length=500)


class BatchDecision(Decision):
    additional: list[AdditionalCheck] = Field(default_factory=list)

    @model_validator(mode="after")
    def independent(self):
        if self.additional and self.action != "fetch":
            raise ValueError("only a fetch can request additional evidence")
        keys = [self.tool, *(item.tool for item in self.additional)]
        if len(set(keys)) != len(keys):
            raise ValueError("repeated tool in batch")
        return self


_BATCH = """
一次 fetch 可一起申请多份互不依赖的资料。tool 和 question 填最重要的一项。
若其他证据无论首项结果如何都值得查，加 additional=[{"tool":"另一个键","question":"它能分辨什么"}]。
否则省略 additional。不能重复。依赖前一项结果的查询留到下一轮，避免只为用完额度而取数。
<available>
同批按顺序取数，共用一次解读，逐份检查状态。不可用、未启动、失败均不构成反证。
必须引用 latest，另引实际支撑判断的回执。若本批最后一项有缺口，不要遗漏已取得的其他证据。
"""

BATCH_PROMPT = _BATCH.replace("<available>", "online.remaining 是最多还可以补查的工具数，包含首项；online.review_turns 是还可负担的解读轮数。")
PROGRESS_PROMPT = _METHODS.replace("<allowance>", "") + _BATCH.replace(
    "<available>", "online.remaining 为当日该对象尚未查过的可用工具数量，按需选择。")
