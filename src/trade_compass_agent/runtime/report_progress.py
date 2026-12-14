"""Durable read-only steps around the single authoritative report publisher.

Only validated final JSON is checkpointed. Replaying it invokes the same source,
quantity, semantic and coverage gates; it never replays a business operation.
"""
from __future__ import annotations

import hashlib
import json

from trade_compass_agent.llm.providers import llm_review_generation, llm_review_finalization
from trade_compass_agent.runtime.exceptions import LLMIncompleteResponseError, LLMOutputLimitError
from trade_compass_agent.runtime.report_audit import ClaimExtraction, FactAudit, audit_findings, item_coverage_schema
from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog, validate_document


class PublicationCheckpoint(BaseException):
    def __init__(self, state):
        self.state = json.loads(json.dumps(state, ensure_ascii=False))


def fingerprint(task, draft, tool_results, document):
    catalog = EvidenceCatalog.build(tool_results, run_scope='publication-fingerprint')
    # The projector is part of the reviewed evidence. A package upgrade adding
    # a typed field must not replay a review made against a different catalog.
    raw = json.dumps([task, draft, tool_results, document.model_dump(), catalog.model_table()], ensure_ascii=False,
                     sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def split_items(items, extraction):
    """Two ordered partitions by declared output work, without dropping a row."""
    counts = {row.id: len(row.numbers) for row in extraction.rows}
    weights = [len(item.get("text", "")) + counts.get(item["id"], 0) * 256 + 128 for item in items]
    if len(items) < 2:
        return [items]
    total = sum(weights)
    cut = min(range(1, len(items)), key=lambda index: abs(sum(weights[:index]) - total / 2))
    return [items[:cut], items[cut:]]


def publish_in_steps(*, task, draft, tool_results, run_scope, call, run_id, current_tool_results,
                     check_active, research_decision, publication_destination, prepared_document,
                     progress, on_checkpoint, publisher):
    from trade_compass_agent.runtime.bot_report_publication import _json_value
    if prepared_document is None or research_decision is not None:
        raise ValueError("checkpointed publication requires a structured study")
    key = fingerprint(task, draft, tool_results, prepared_document)
    state = json.loads(json.dumps(progress)) if progress is not None else {
        "version": 1, "scope": run_scope, "key": key, "calls_used": 0, "records": {}}
    if state.get("version") != 1 or state.get("key") != key or state.get("scope") != run_scope:
        raise ValueError("publication inputs changed since checkpoint")
    if type(state.get("calls_used")) is not int or not 0 <= state["calls_used"] <= 6:
        raise ValueError("invalid publication call budget")
    catalog = EvidenceCatalog.build(tool_results, run_scope=run_scope)
    validate_document(prepared_document, catalog)
    newly_extracted = False

    def request(system, payload):
        check_active()
        if state["calls_used"] >= 6:
            raise ValueError("publication call budget exhausted")
        state["calls_used"] += 1
        return call(system, json.dumps(payload, ensure_ascii=False))

    def checkpoint():
        check_active()
        if on_checkpoint is not None:
            on_checkpoint(state)

    def replay(system, user):
        nonlocal newly_extracted
        payload = json.loads(user)
        if "extraction_items" in payload:
            record = state["records"].get("extraction")
            if record is None:
                raw = request(system, payload)
                value = ClaimExtraction.model_validate(_json_value(raw))
                if {row.id for row in value.rows} != {row["id"] for row in payload["extraction_items"]} or len(value.rows) != len(payload["extraction_items"]):
                    raise ValueError("extraction must cover every study field")
                state["records"]["extraction"] = value.model_dump()
                newly_extracted = True
            return json.dumps(state["records"]["extraction"], ensure_ascii=False)
        if "audit_items" in payload:
            extraction = ClaimExtraction.model_validate(state["records"]["extraction"])
            if newly_extracted:
                checkpoint()
            reviews = []
            batches = split_items(payload["audit_items"], extraction)
            for index, items in enumerate(batches):
                ids = {item["id"] for item in items}
                subset = ClaimExtraction(rows=[row for row in extraction.rows if row.id in ids])
                record_key = f"audit-{index}"
                record = state["records"].get(record_key)
                if record is None:
                    part = {**payload, "audit_items": items, "extracted_numbers": subset.for_audit(),
                            "audit_schema": item_coverage_schema(FactAudit, "reviews", items, extracted=subset)}
                    # Disjoint partitions each have one bounded finalization,
                    # sharing their own 8192 tokens, never another audit attempt.
                    future_calls = len(batches) - index - 1 + 1  # coverage
                    allow = state["calls_used"] + 2 + future_calls <= 6
                    with llm_review_generation(max_tokens=8192, allow_finalization=allow,
                                               final_output_reserve=6144) as generation:
                        try:
                            raw = request(system, part)
                        except (LLMIncompleteResponseError, LLMOutputLimitError):
                            if not generation.can_finalize:
                                raise
                            check_active()
                            with llm_review_finalization(generation) as prefix:
                                raw = prefix + request(system, part)
                    audit = FactAudit.model_validate(_json_value(raw))
                    # The same authoritative gate checks every partition; the
                    # combined replay is checked again by the publisher.
                    audit_findings(audit, items, catalog, subset)
                    state["records"][record_key] = audit.model_dump()
                    checkpoint()
                else:
                    audit = FactAudit.model_validate(record)
                    audit_findings(audit, items, catalog, subset)
                reviews.extend(audit.reviews)
            return FactAudit(reviews=reviews).model_dump_json()
        if "coverage_schema" in payload:
            return request(system, payload)
        raise ValueError("structured publication cannot request composition")

    publication = publisher(task=task, draft=draft, tool_results=tool_results,
        run_scope=run_scope, call=replay, run_id=run_id, current_tool_results=current_tool_results,
        check_active=check_active, publication_destination=publication_destination,
        prepared_document=prepared_document)
    publication.artifact["publication_progress"] = state
    return publication
