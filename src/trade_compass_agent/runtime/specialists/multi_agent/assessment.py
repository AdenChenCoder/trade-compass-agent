"""Analyst judgments with explicit gaps and run-local source references.

Matching a source quote establishes provenance, not the truth or sufficiency of
the interpretation. Semantic and numerical review remain separate gates.
"""
from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from trade_compass_agent.data.metadata import EvidenceStatus, evidence_status

from .decision import _unique_keys


DIMENSIONS = {
    "technical_analyst": ("趋势", "关键价位", "动量信号", "技术评分"),
    "fundamental_analyst": ("估值", "事件", "机构共识", "基本面评分"),
    "sentiment_analyst": ("情绪", "舆论热度", "板块位置", "KOL观点", "情绪评分"),
    "supply_chain_analyst": ("产业链位置", "全球竞争", "卡脖子属性", "KOL信号", "供应链评分"),
}
LABELS = dict(zip(DIMENSIONS, ("技术面", "基本面", "情绪面", "供应链")))
CHOICES = {"趋势": {"上升", "下降", "震荡"}, "舆论热度": {"高", "中", "低"},
           "卡脖子属性": {"是", "否"}, "供应链评分": {"卡脖子", "受益者", "无关"},
           **{key: {"偏多", "中性", "偏空"} for key in ("技术评分", "基本面评分", "情绪", "情绪评分")}}
GAPS = {"not_collected": "尚未取得本轮资料", "unavailable": "本轮来源不可用",
        "insufficient": "现有资料不足以判断", "conflicting": "来源存在待核实的分歧",
        "invalid": "未取得可核对的完整判断"}


class EvidenceRef(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    receipt_id: str = Field(min_length=1, max_length=200)
    quote: str | None = Field(default=None, min_length=8, max_length=1000)
    pointer: str | None = Field(default=None, min_length=2, max_length=300)

    @model_validator(mode="after")
    def one_reference(self):
        if (self.quote is None) == (self.pointer is None):
            raise ValueError("Provide exactly one quote or JSON pointer")
        return self


class Dimension(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    status: Literal["supported", "insufficient"]
    value: str | None = Field(default=None, max_length=1000)
    reasoning: str = Field(default="", max_length=1000)
    evidence: list[EvidenceRef] = Field(default_factory=list, max_length=6)
    missing_reason: Literal["not_collected", "unavailable", "insufficient", "conflicting"] | None = None


def _compact(text):
    return re.sub(r"\s+", "", text)


def _source_texts(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _source_texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _source_texts(item)


def _observations(value):
    if isinstance(value, dict):
        return {key: _observations(item) for key, item in value.items()
                if key not in {"query", "arguments", "params", "hint", "warnings", "trace_events"}}
    if isinstance(value, list):
        return [_observations(item) for item in value]
    return value


def _source_reference(ref, receipt, allowed_tools):
    if not receipt or receipt.get("tool") not in allowed_tools:
        return None
    raw = receipt.get("result", "")
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if (not isinstance(data, dict) or evidence_status(data) is not EvidenceStatus.AVAILABLE
            or data.get("incomplete_reason")):
        return None
    if data.get("symbol") and str(data["symbol"]) != receipt.get("symbol"):
        return None
    meta = data.get("_meta") or {}
    if not isinstance(meta, dict) or data.get("data_status") in {"empty", "unavailable"}:
        return None
    if receipt.get("tool", "").startswith(("search_", "web_search")) and data.get("count") == 0:
        return None
    pdf = data.get("pdf_evidence")
    if isinstance(pdf, dict) and evidence_status(pdf) is not EvidenceStatus.AVAILABLE:
        return None
    # Query wording and diagnostics are not observations, even if a search also
    # returned some unrelated hits.
    content = _observations(data)
    if ref.pointer is not None:
        try:
            if not ref.pointer.startswith("/") or re.search(r"~(?![01])", ref.pointer):
                return None
            pointer = ref.pointer
            # Frozen input is displayed as a receipt with a payload member;
            # its stored result is the payload itself. Resolve that explicit
            # wrapper only for caller-supplied frozen receipts, never by guessing.
            if receipt.get("origin") == "caller_supplied_frozen" and pointer.startswith("/payload/"):
                pointer = pointer[len("/payload"):]
            value = content
            for token in pointer[1:].split("/"):
                token = token.replace("~1", "/").replace("~0", "~")
                if isinstance(value, list):
                    if not re.fullmatch(r"0|[1-9]\d*", token):
                        return None
                    value = value[int(token)]
                else:
                    value = value[token]
            if value is None or value == "" or value == [] or value == {}:
                return None
            if isinstance(value, dict) and isinstance(value.get("excerpt"), str):
                quote = value["excerpt"]
            else:
                quote = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            if len(quote) > 2000:
                return None  # Refer to a concrete field/row, not the whole document.
        except (KeyError, IndexError, TypeError):
            return None
    else:
        quote = ref.quote
        forms = (json.dumps(content, ensure_ascii=False), json.dumps(content, ensure_ascii=False, sort_keys=True), *_source_texts(content))
        if not any(_compact(quote) in _compact(text) for text in forms):
            return None
    return {"receipt_id": ref.receipt_id, "quote": quote, "pointer": ref.pointer}


def assess(role, output, receipts, allowed_tools):
    """Normalize each dimension independently; rejected values never enter synthesis."""
    fields = DIMENSIONS[role]
    reason = ""
    try:
        text = output.strip()
        fence = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, re.S | re.I)
        data = json.loads(fence[1] if fence else text, object_pairs_hook=_unique_keys)
        reason = str(data.get("incomplete_reason") or data.get("error") or "")
        rows = data.get("dimensions", {}) if not reason else {}
        if set(data) != {"dimensions"} or not isinstance(rows, dict) or set(rows) - set(fields):
            rows = {}
    except (ValueError, TypeError, AttributeError):
        rows = {}
    by_id = {r["id"]: r for r in receipts}
    tools = set(allowed_tools)
    if role == "technical_analyst":
        tools.update(("frozen_public_daily_bars", "offline_decimal_calculation"))
    normalized = {}
    for label in fields:
        gap = "invalid"
        try:
            item = Dimension.model_validate(rows.get(label))
            if item.status == "insufficient":
                gap = item.missing_reason or "insufficient"
            elif (item.value and not item.missing_reason
                  and (label not in CHOICES or item.value in CHOICES[label])
                  and item.evidence):
                references = [_source_reference(ref, by_id.get(ref.receipt_id), tools) for ref in item.evidence]
                if not all(references):
                    raise ValueError("unmatched source reference")
                normalized[label] = item.model_dump(mode="json")
                normalized[label]["evidence"] = references
                continue
        except (ValidationError, ValueError):
            pass
        normalized[label] = {"status": "insufficient", "value": None, "reasoning": "", "evidence": [], "missing_reason": gap}
    missing = [label for label, item in normalized.items() if item["status"] == "insufficient"]
    return {"role": role, "status": "needs_review" if missing else "completed", "dimensions": normalized,
            "incomplete_reason": reason or (f"{LABELS[role]}的{'、'.join(missing)}证据不足，暂不能形成完整判断。" if missing else "")}


def render(assessment):
    lines = []
    for label, item in assessment["dimensions"].items():
        if item["status"] == "insufficient":
            lines.append(f"**{label}**：暂不能判断（{GAPS[item['missing_reason']]}）。")
        else:
            lines.append(f"**{label}**：{item['value']}")
            if item.get("reasoning"):
                lines.append(item["reasoning"])
            lines.extend(f"> 依据：{ref['quote']}" for ref in item["evidence"])
    return "\n\n".join(lines)


def output_contract(role):
    """Appended only for plans opting into this versioned analyst contract."""
    return ("\n\n输出单个 JSON 对象，只允许 dimensions 字段，不另写报告或总评。"
            f"dimensions 必须逐项包含：{'、'.join(DIMENSIONS[role])}。"
            "每项字段：status 为 supported 或 insufficient；value 为判断字符串或 null；"
            "reasoning 为解释及限制的字符串；枚举维度的 value 只能是单个选项，解释放在 reasoning。"
            "evidence 为来源引用列表，优先用 {receipt_id:本轮回执ID,pointer:JSON字段路径}。"
            "例如回执实际含 bars 数组时，/bars/0 引用第一条；PDF表格行可引用"
            "/pdf_evidence/pages/0/tables/0/rows/1。路径必须真实存在，数组索引从0开始；"
            "程序会读取原值，不要手工重排表格、拼接非连续引文或补写数字。"
            "也可用 {receipt_id:本轮回执ID,quote:8至1000字的连续原文}，quote和pointer二选一；"
            "missing_reason 为 not_collected/unavailable/insufficient/conflicting 或 null。"
            "有来源且足以判断才 supported，必须有非空 value、evidence，missing_reason 为 null。"
            "未采集、检索失败、来源不足或冲突时 insufficient，value 必须 null、evidence 必须 []、reasoning 为空。"
            "不能用未取得资料推导中性、热度低、否、无关或无KOL观点。零条搜索结果仅表示本次未找到。"
            "财报不能替代舆情样本；只有实际取得的本角色工具回执或封存回执可以引用，禁止编造ID或引文。"
            "有依据的中性判断仍可 supported；评分的引用必须足以支持该评分，不能只引用不相关事实。"
            "枚举维度只能使用指定选项："
            + json.dumps({key: sorted(CHOICES[key]) for key in DIMENSIONS[role] if key in CHOICES}, ensure_ascii=False)
            + "。其他维度用简洁文字，期间、单位与限制必须保留。")
