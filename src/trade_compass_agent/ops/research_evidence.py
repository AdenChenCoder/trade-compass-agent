"""Research conclusions cite dated fields in this execution's actual tool receipts."""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from trade_compass_agent.data.providers import ProviderError, split_symbol
from trade_compass_agent.runtime.session import SessionStore


READ_TOOLS = {"load_skill", "search_memory", "get_bars", "get_fundamentals",
              "sina_realtime_quote", "search_announcements", "search_stock_news"}


class Citation(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    requirement: int = Field(ge=0)
    tool: str
    pointer: str
    value: str | float | int | bool
    observed_on: date


class Assessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str
    hypothesis_id: str
    status: Literal["supports", "weakens", "contradicts", "unresolved"]
    explanation: str = Field(min_length=1, max_length=3000)
    material_change: bool = False
    citations: list[Citation] = Field(default_factory=list, max_length=100)
    gaps: list[str] = Field(default_factory=list, max_length=50)


class ResearchReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    assessments: list[Assessment] = Field(max_length=400)


def read_receipts(config, session_id):
    session = SessionStore(config.data_dir / "agent_sessions").load(session_id)
    if session is None:
        return []
    arguments, receipts = {}, []
    for message in session.messages:
        for call in message.tool_calls:
            function = call.get("function", call)
            args = function.get("arguments", {})
            try:
                arguments[call.get("id")] = json.loads(args) if isinstance(args, str) else args
            except ValueError:
                arguments[call.get("id")] = {}
        if message.role != "tool":
            continue
        try:
            payload = json.loads(message.content)
        except ValueError:
            payload = {"unparsed": message.content}
        receipts.append({"tool": message.name, "tool_call_id": message.tool_call_id,
                         "arguments": arguments.get(message.tool_call_id, {}), "payload": payload,
                         "recorded_at": message.timestamp.isoformat() if message.timestamp else None})
    return receipts


def _day(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _sample(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"is_sample", "synthetic", "is_synthetic"} and child is True:
                return True
            if key in {"provider", "source", "data_status"} and any(
                word in str(child).lower() for word in ("sample", "synthetic", "mock", "demo")
            ):
                return True
            if isinstance(child, (dict, list)) and _sample(child):
                return True
    if isinstance(value, list):
        return any(_sample(child) for child in value)
    return False


def scoped_research_symbol(raw, symbols):
    """Resolve bare codes exactly as the provider does before checking the scope."""
    if not isinstance(raw, str):
        return None
    text = raw.strip().upper()
    try:
        market, code = split_symbol(text)
    except ProviderError:
        return None
    canonical = market.upper() + code
    if canonical in symbols and text in {canonical, code, code + "." + market.upper()}:
        return canonical
    return None


def observations(receipts, symbols, today):
    """Only structured source observation dates count; fetch/log timestamps never do."""
    found, identities = [], {}
    lists = {"sina_realtime_quote": "quotes", "search_announcements": "announcements",
             "search_stock_news": "news", "get_bars": "bars"}
    for receipt in receipts:
        payload, tool = receipt["payload"], receipt["tool"]
        if tool not in lists and tool != "get_fundamentals":
            continue
        if not isinstance(payload, dict) or payload.get("error") or _sample(payload):
            continue
        if tool == "get_fundamentals" and payload.get("has_real_fundamentals") is not True:
            continue
        collection = lists.get(tool)
        rows = payload.get(collection, []) if collection else [payload]
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            symbol = scoped_research_symbol(row.get("symbol", payload.get("symbol")), symbols)
            if tool == "get_bars" and symbol:
                if symbol != scoped_research_symbol(payload.get("symbol"), symbols):
                    continue
                instrument = payload.get("instrument")
                if instrument is not None and (not isinstance(instrument, dict)
                        or instrument.get("instrument_id") != f"{symbol[:2]}:{symbol[2:]}"):
                    continue
            observed = _day(row.get("date") or row.get("timestamp") or row.get("time") or row.get("as_of"))
            if not symbol or not observed or observed > today:
                continue
            if tool == "sina_realtime_quote":
                if not row.get("name") or type(row.get("price")) not in (int, float) or not math.isfinite(row["price"]) or row["price"] <= 0:
                    continue
                identities[symbol] = {"name": row["name"], "observed_on": observed.isoformat()}
            provider = str(payload.get("provider") or row.get("source") or
                           ("sina" if tool == "sina_realtime_quote" else "eastmoney" if tool.startswith("search_") else ""))
            if not provider or provider in {"unknown", "disabled"}:
                continue
            prefix = f"/{collection}/{index}" if collection else ""
            found.append({"symbol": symbol, "tool": tool, "observed_on": observed.isoformat(),
                          "provider": provider, "prefix": prefix, "raw": row,
                          "tool_call_id": receipt.get("tool_call_id"),
                          "scope": {key: payload.get(key) for key in ("timeframe", "adjusted", "unit", "classification")},
                          "coverage": {key: payload.get(key) for key in ("count", "returned_count", "bars_truncated")}})
    return found, identities


def _resolve(observation, pointer):
    prefix = observation["prefix"]
    if not pointer.startswith(prefix + "/"):
        raise ValueError("not an observation field")
    value = observation["raw"]
    for part in pointer[len(prefix) + 1:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        value = value[int(part)] if isinstance(value, list) else value[part]
    return value


def validate_report(text, receipts, spec, today, *, baseline=None, degraded=False):
    content = text.strip()
    fenced = re.fullmatch(r"```(?:json)?[ \t]*\n(.*?)\n```", content, re.S | re.I)
    if fenced:
        content = fenced[1]
    raw, end = json.JSONDecoder().raw_decode(content)
    # Some providers repeat the closing brace after an otherwise complete
    # object. This consumes no field or assertion; prose and another document
    # remain errors. Do not attempt general repairs of malformed report data.
    if not isinstance(raw, dict) or content[end:].strip() not in {"", "}"}:
        raise ValueError("Expected one research report JSON object")
    report = ResearchReport.model_validate(raw)
    available, identities = observations(receipts, spec["symbols"], today)
    expected = {(symbol, h["id"]): h for symbol in spec["symbols"] for h in spec["hypotheses"]}
    submitted = {}
    for assessment in report.assessments:
        key = (assessment.symbol, assessment.hypothesis_id)
        if key in submitted and submitted[key] != assessment:
            raise ValueError("Conflicting assessments for the same symbol and hypothesis")
        submitted[key] = assessment
    if set(submitted) != set(expected):
        raise ValueError("Report must cover exactly the task's symbols and hypotheses")
    old = {(a["symbol"], a["hypothesis_id"]): a for a in (baseline or {}).get("assessments", [])}
    assessments, changes, all_gaps = [], [], []
    for key, hypothesis in expected.items():
        assessment = submitted[key]
        evidence, coverage, gaps = [], set(), list(assessment.gaps)
        for citation in assessment.citations:
            matched = None
            for item in available:
                if (item["symbol"], item["tool"], item["observed_on"]) != (assessment.symbol, citation.tool, citation.observed_on.isoformat()):
                    continue
                try:
                    if _resolve(item, citation.pointer) == citation.value:
                        matched = item
                        break
                except (ValueError, KeyError, IndexError, TypeError):
                    pass
            if matched is None or citation.requirement >= len(hypothesis["evidence_requirements"]):
                gaps.append("引用未匹配本轮有日期的来源回执。")
                continue
            content = {k: matched[k] for k in ("symbol", "tool", "observed_on", "provider", "scope", "raw")}
            identity = hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            evidence.append({"id": identity, **citation.model_dump(mode="json"),
                             "provider": matched["provider"], "scope": matched["scope"], "coverage": matched["coverage"], "tool_call_id": matched["tool_call_id"]})
            coverage.add(citation.requirement)
        for index, requirement in enumerate(hypothesis["evidence_requirements"]):
            if index not in coverage:
                gaps.append(f"未核实：{requirement}")
        if assessment.symbol not in identities:
            gaps.append("本轮未取得有效的标的名称与代码核对回执。")
        if assessment.status == "unresolved":
            gaps.append("投资假设尚无法判断。")
        if degraded:
            gaps.append("本轮分析未完整完成。")
        gaps = sorted(set(gaps))
        item = {"symbol": assessment.symbol, "hypothesis_id": assessment.hypothesis_id,
                "status": assessment.status if not gaps else "unresolved",
                "explanation": assessment.explanation, "evidence": evidence, "gaps": gaps}
        previous = old.get(key)
        if previous and not gaps and (previous["status"] != item["status"] or assessment.material_change):
            new_ids = {e["id"] for e in evidence} - {e["id"] for e in previous["evidence"]}
            # A repeated observation alone cannot establish a new change.
            old_scopes = {(e["tool"], e["provider"], json.dumps(e["scope"], sort_keys=True)) for e in previous["evidence"]}
            new_comparable = any(e["id"] in new_ids and
                (e["tool"], e["provider"], json.dumps(e["scope"], sort_keys=True)) in old_scopes for e in evidence)
            if not new_comparable:
                item["status"] = "unresolved"
                gaps.append("判断发生变化，但尚无新增且口径可比的证据。")
            else:
                changes.append({"symbol": key[0], "hypothesis_id": key[1], "before": previous["status"], "after": item["status"]})
        assessments.append(item)
        all_gaps.extend(f"{key[0]}/{key[1]}：{gap}" for gap in gaps)
    outcome = "inconclusive" if all_gaps else "baseline" if not baseline else "material_change" if changes else "no_material_change"
    summary = {"inconclusive": "本次检查存在资料缺口，尚不能确认研究假设是否发生变化。",
               "baseline": "已保存首次研究判断与依据。", "material_change": "新的证据使部分研究假设的判断发生变化。",
               "no_material_change": "本次已核实的证据未改变研究假设的判断。"}[outcome]
    return {"outcome": outcome, "summary": summary, "identity_verified": len(identities) == len(spec["symbols"]),
            "identities": identities, "assessments": assessments, "changes": changes, "gaps": all_gaps}
