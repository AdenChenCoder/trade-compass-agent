"""Single-thesis review policy for frozen disclosure replay."""

from datetime import datetime
from typing import Literal

from pydantic import Field

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_valuation import _Data


class Assessment(_Data):
    finding: Literal["supported", "unresolved", "refuted"]
    attention: Literal["silent", "review"]
    follow_up: Literal["next_period", "new_filing", "close"]
    reason: str = Field(min_length=1)
    counterevidence: str = Field(min_length=1)
    next_check: str = Field(min_length=1)
    evidence: list[str] = Field(min_length=1)


ASSESS = """根据已打开原文独立检查修订及反证。分开判断原假设、当下是否值得打扰和未来是否再查。
返回 {"finding":"supported或unresolved或refuted","attention":"silent或review",
"follow_up":"next_period或new_filing或close","reason":"具体依据和提醒时效","counterevidence":"反证与压力风险",
"next_check":"可证伪的下一步或结案理由","evidence":["本次触发公告已打开的页ID"]}。
至少引用一个 trigger 中的新公告已打开页，可另引仍有效的已读页、原 quote_id、filing_id 或 mark_id。
证据支持才用 supported。仍待验证用 unresolved。明确推翻用 refuted，必须静默结案。
仅支持原假设、有新增可行动价值且市盈率不变时条件价格回报为正才可 review，表示建议人工复核。
其他情况 silent。避免重复提醒，说明相对前次判断的实质变化。情景回报不含分红费用，不保证实现。
next_period 等更新报告期，new_filing 等新材料，两者均响应更正。无继续价值用 close。不得交易或实际发送。"""


def filings(case, subject):
    return [r for r in case.snapshot()
            if r.kind == "document" and r.tool == "fulltext" and r.subject == subject]


def fingerprint(doc):
    return _hash("".join("".join(doc.payload["pages"]).split()))


def triggers(case, subject, previous):
    """The source owns period identity and revision links. Reposts do not count."""
    active = filings(case, subject)
    if not previous:
        return [doc.id for doc in active]
    cutoff = datetime.fromisoformat(previous["as_of"])
    old = filings(case.model_copy(update={"as_of": cutoff}), subject)
    seen = {fingerprint(r) for r in old}
    latest = max((r.observed_at for r in old), default=None)
    any_filing = previous["lifecycle"]["follow_up"] == "new_filing"
    return [doc.id for doc in active if doc.available_at > cutoff and fingerprint(doc) not in seen
            and (any_filing or doc.supersedes or latest is None or doc.observed_at > latest)]


def outcome(result, remaining):
    if result["status"] == "evidence_gap":
        state = dict(finding="unresolved", attention="silent", follow_up="new_filing")
    elif result["status"] == "assessed":
        state = {k: result["decision"][k] for k in ("finding", "attention", "follow_up")}
    else:
        return
    if state["follow_up"] == "close":
        state["state"] = "closed"
    else:
        state["state"] = "waiting" if remaining else "budget_exhausted"
    result["lifecycle"] = state
