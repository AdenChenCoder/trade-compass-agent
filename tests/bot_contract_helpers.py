"""Explicit model doubles for the versioned report wire protocol."""
import json

from trade_compass_agent.llm.providers import ChatCompletion


def report_facts(payload):
    rows = [dict(zip(payload["fact_columns"], row, strict=True)) for row in payload["facts"]]
    for row in rows:
        if "context" in row:
            row.update(zip(payload["fact_context_columns"], payload["fact_contexts"][row.pop("context")], strict=True))
    for group in payload.get("fact_groups", []):
        context = {key: value for key, value in group.items() if key != "observations"}
        rows.extend({**context, **dict(zip(payload["fact_columns"], row, strict=True))} for row in group["observations"])
    return rows


def coverage_reply(payload, *, missing=(), scope="required_gap"):
    if "extraction_items" in payload:
        return {"rows": [{"id": item["id"], "numbers": []} for item in payload["extraction_items"]]}
    rows = [{"requirement": text, "reason": text, "gap_ids": []} for text in missing]
    if scope == "required_gap":
        rows.extend({"requirement": item["text"], "reason": "本测试任务明确要求该项资料", "gap_ids": [item["id"]]}
                    for item in payload.get("gaps", []))
    return {"missing": rows}


def report_reply(messages, *, metrics=None, gap=None, inference=None, invalid_ref=False):
    """Return only publication replies; normal agent rounds remain test-owned."""
    try:
        payload = json.loads(messages[-1].content)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    if "extraction_items" in payload:
        return ChatCompletion(content=json.dumps(coverage_reply(payload)))
    if "audit_items" in payload:
        return ChatCompletion(content=json.dumps({"reviews": [{"id": item["id"], "claims": []}
            for item in payload["audit_items"]]}))
    if "schema" in payload and "facts" in payload:
        facts = [f for f in report_facts(payload) if metrics is None or f["metric"] in metrics]
        items = [{"id": f"fact-{i}", "type": "fact", "section": "positions", "ref": f["id"]}
                 for i, f in enumerate(facts[:80])]
        if invalid_ref and items:
            items[0]["ref"] = "not-an-owned-fact"
        if gap:
            items.append({"id": "gap", "type": "gap", "section": "gaps", "text": gap})
        if inference and facts:
            items.append({"id": "judgment", "type": "inference", "section": "assessment", "text": inference, "refs": [facts[0]["id"]]})
        return ChatCompletion(content=json.dumps({"schema_version": 1, "items": items}))
    if "inferences" in payload and "report" in payload:
        return ChatCompletion(content=json.dumps(coverage_reply(payload)))
    return None


def publish_facts(draft, evidence, *, invalid_ref=False):
    from trade_compass_agent.llm.providers import ChatMessage
    from trade_compass_agent.runtime.bot_report_publication import publish_report
    return publish_report(task="保留核验后的事实", draft=draft, tool_results=evidence, current_tool_results=[],
        run_scope="isolated-memory-test", call=lambda system, user: report_reply(
            [ChatMessage(role="system", content=system), ChatMessage(role="user", content=user)],
            invalid_ref=invalid_ref).content)
