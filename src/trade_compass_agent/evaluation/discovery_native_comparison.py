"""Optional public pair notes. No portfolio or private inputs in the workspace."""
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from trade_compass_agent.evaluation import discovery_citations as filings
from trade_compass_agent.evaluation.agent_research import _hash


class Comparison(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True, str_min_length=1)
    benchmark: str
    candidate: str
    mechanism: str
    judgment: str
    downside: str | None = None
    relative_case: Literal["candidate", "benchmark", "sensitive", "different", "uncertain"] | None = None
    invalidate: str
    benchmark_key: str
    candidate_key: str
    citations: list[filings.Citation] = Field(default_factory=list)
    benchmark_eps_pct: float | None = Field(default=None, gt=-100, le=1000)
    candidate_eps_pct: float | None = Field(default=None, gt=-100, le=1000)


HELP = ("保存可复查的公开比较。note 为 JSON 字符串，必填 benchmark、candidate 完整代码，"
        "mechanism 盈利传导、judgment 相对判断及局限、invalidate 推翻条件、benchmark_key 与 candidate_key "
        "分别为两端本期成功的 research_data 原请求键（财务、质量、业绩预告、机构预测或公告正文）。"
        "historical、同版复读、目录和行情不能作为两端本期经营依据。"
        "涉及经营公告的事实请逐项附 citations 数组，每项含 claim（这一原件能支持的事实）、"
        "key（本轮已读的公告正文完整请求键，含段号，可用 historical）、quote（逐字连续原文，含指标及数字）。"
        "可引用多份原件区别历史基线与新增变化。无原件保留缺口，不编造引文。"
        "若拟主动提醒，downside 写明候选相对基准多承担的风险，judgment 说明同一时点、期限下的优势与不确定性。"
        "可选填 relative_case 表达公开研究判断。共同驱动同方向且候选更有相对空间填 candidate，"
        "原基准更有利填 benchmark，取决于情景填 sensitive，驱动或方向不同填 different，不明填 uncertain。"
        "仅指公开假设，不能据此认定更适合账户。"
        "有依据才可选填 benchmark_eps_pct 和 candidate_eps_pct，均为未来12个月相对滚动EPS增长假设百分数，说明依据。")


def _business_index(code, key, day, actions):
    from trade_compass_agent.evaluation.discovery_followup import decision_receipt

    source = decision_receipt(dict(subject=code, source=key), day, actions)
    if not source or source["tool"].split("/")[0] not in ("financials", "quality", "profit_guidance", "analyst_eps", "pdf"):
        return None
    return next(i for i, a in enumerate(actions) if a.get("receipt") is source)


def _bound(note, report):
    refs = note.get("evidence")
    if (not isinstance(refs, list) or len(refs) != 2 or any(type(i) is not int for i in refs)
            or note["benchmark"] == note["candidate"]):
        return False
    return all(_business_index(note[side], note.get(side + "_key"), report["day"], report.get("actions", [])) == i
               for side, i in zip(("benchmark", "candidate"), refs, strict=True))


def supports_alert(note, pair):
    """A subsequent comparison revision needs a new judgment before it can be published."""
    return bool(pair and note.get("comparison_id") and pair["identity"] == note["comparison_id"]
                and pair["benchmark"] == note["benchmark"] and pair["candidate"] == note["subject"]
                and pair["evidence_status"] == "observed" and not pair["unavailable"] and pair["downside"])


_RELATIVE_LABEL = {
    "candidate": "研究认为双方受益方向一致，现有依据更支持候选。",
    "benchmark": "现有依据更支持原基准。",
    "sensitive": "相对优势取决于情景。",
    "different": "双方经营驱动或受益方向不同。",
    "uncertain": "相对优势尚不明确。",
}


def review_pairs(report):
    """Project only traceable excerpts. An excerpt match does not certify the claim."""
    pairs = []
    for note in report.get("comparisons", []):
        pair = {k: note[k] for k in ("benchmark", "candidate", "mechanism", "judgment", "invalidate")}
        pair.update(downside=note.get("downside"), identity=_hash(note),
                    evidence_status="observed" if _bound(note, report) else "unavailable")
        sources = filings.verified(note, report, (note["benchmark"], note["candidate"]))
        missing = len(note.get("citations", [])) - len(sources)
        case = note.get("relative_case")
        if case in _RELATIVE_LABEL and pair["evidence_status"] == "observed" and not missing:
            pair.update(relative_case=case, relative_label=_RELATIVE_LABEL[case])
        pairs.append(dict(pair, citations=sources, unavailable=missing))
    return pairs


def stage(raw, benchmarks, data, day, actions):
    try:
        note = Comparison.model_validate(json.loads(raw))
    except (ValidationError, ValueError):
        return dict(status="invalid_note", hint=HELP)
    if note.benchmark not in benchmarks or note.candidate not in data or note.candidate == note.benchmark:
        return dict(status="invalid_pair")
    refs = []
    for code, key in ((note.benchmark, note.benchmark_key), (note.candidate, note.candidate_key)):
        index = _business_index(code, key, day, actions)
        if index is None:
            # The issuer and original version of a continuation live in an earlier read.
            # Suggest only keys which the same full-history validation would accept on retry.
            eligible = {c: sorted({a["key"] for a in actions if a.get("tool") == "research_data"
                                   and (a.get("receipt") or {}).get("subject") == c
                                   and _business_index(c, a.get("key"), day, actions) is not None})
                        for c in (note.benchmark, note.candidate)}
            return dict(status="missing_evidence", subject=code, eligible_keys=eligible,
                        hint="eligible_keys 为本轮可核查的双边原请求键，须自行判断能否支持结论。"
                             "没有适用的本期经营资料时保留缺口，历史原文可作背景。")
        refs.append(index)
    sources = []
    for citation in note.citations:
        source = filings.bind(citation, day, actions, (note.benchmark, note.candidate))
        if not source:
            return dict(status="invalid_citation", key=citation.key,
                        hint="请核对本轮已读的两端公告键和逐字引文。无法核实的内容保留为缺口。")
        sources.append(source)
    fields = note.model_dump(exclude={"citations"})
    if note.relative_case is None:
        del fields["relative_case"]  # Old notes and their linked decisions keep the original identity.
    return dict(status="staged", comparison=dict(fields, citations=sources,
                                                 evidence=refs, verification="not_reviewed"))


def comparisons(actions):
    pairs = {}
    for action in actions:
        if action["tool"] == "record_comparison" and action["status"] == "staged":
            note = action["comparison"]
            pairs[note["benchmark"], note["candidate"]] = note
    return list(pairs.values())
