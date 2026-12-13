"""Project the actual study into the shared publication/evidence contract.

No model rewrites or selects these fields. All visible reasoning is reviewed;
original quotes and experiment ownership remain checked by BotService.finish.
"""
from __future__ import annotations

import json
import re
import hashlib

from trade_compass_agent.bots.models import StudyDocument
from trade_compass_agent.bots.store import BotError
from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog, ReportDocument


ASSESSMENT = {"supported": "有支持证据", "contradicted": "存在反证",
              "insufficient": "证据不足", "not_testable": "暂不可验证"}


def completed_extraction(service, claim, study, evidence, task, draft):
    """Recover only an owned, unchanged, source-blind completed extraction.

    Failed/partial audits and their reasoning never authorize completion.
    Original artifacts remain immutable and available to the user.
    """
    from trade_compass_agent.runtime.report_audit import ClaimExtraction
    from trade_compass_agent.runtime.report_progress import fingerprint
    with service.connect() as db:
        records = db.execute("SELECT a.id FROM bot_artifacts a JOIN bot_runs r ON r.run_id=a.run_id "
            "WHERE a.bot_id=? AND a.work_id=? AND r.work_revision=? ORDER BY a.created_at DESC",
            (claim['bot']['id'], claim['work']['id'], claim['work']['revision'])).fetchall()
    for row in records:
        artifact = service.read_artifact(claim['bot']['id'], row['id'])
        verification = artifact['content'].get('verification', {})
        ref = verification.get('artifact_id')
        if not ref:
            continue
        if not re.fullmatch('[0-9a-f]{32}', ref):
            raise BotError('invalid_evidence', '报告原件引用无效')
        raw = (service.data_dir / 'report_artifacts' / (ref + '.json')).read_bytes()
        if hashlib.sha256(raw).hexdigest() != verification.get('artifact_sha256'):
            raise BotError('invalid_evidence', '报告原件已变化，请先检查原始记录')
        saved = json.loads(raw)
        if saved.get('run_id') != artifact['run_id'] or saved.get('run_id') != verification.get('run_id'):
            raise BotError('invalid_evidence', '报告原件不属于该次研究')
        if saved.get('document_origin') != 'structured' or saved.get('factual_audit') is not None or not saved.get('factual_extraction'):
            continue
        if artifact['content'].get('study') != study.model_dump(mode='json'):
            continue
        scope = saved['run_scope']
        document = study_document(study, evidence, scope)
        if saved.get('document') != document.model_dump():
            continue
        extraction = ClaimExtraction.model_validate(saved['factual_extraction'])
        if {r.id for r in extraction.rows} != {item.id for item in document.items} or len(extraction.rows) != len(document.items):
            continue
        state = {'version': 1, 'scope': scope, 'key': fingerprint(task, draft, evidence, document),
                 'calls_used': 1, 'records': {'extraction': extraction.model_dump()}}
        return document, state
    return None


def study_document(study: StudyDocument, evidence, run_scope: str) -> ReportDocument:
    if len({claim.id for claim in study.claims}) != len(study.claims):
        raise BotError("invalid_evidence", "研究观点编号重复，已有原稿已保留")
    catalog = EvidenceCatalog.build(evidence, run_scope=run_scope)
    sources, experiments = {}, {}
    for receipt in catalog.receipts:
        if receipt["tool"] not in {"bot_read_source", "bot_run_experiment"}:
            continue
        data = json.loads(receipt["result"])
        if receipt["tool"] == "bot_read_source":
            sources[data["id"]] = [f.id for f in catalog.facts.values()
                                   if f.pointer == "/content" and f.value == data["content"]]
        if receipt["tool"] == "bot_run_experiment" and data.get("experiment_id"):
            experiments[data["experiment_id"]] = [f.id for f in catalog.facts.values()
                if f.receipt_id == receipt["id"] and f.pointer == "/method"]
    items = []

    def add(text, refs, section="assessment", gap=False):
        # Preserve complete sentences and their order; never truncate a field
        # or cut a number/conditional clause to fit a review row.
        sentences = re.split(r"(?<=[。！？\n])", text)
        chunks, current = [], ""
        for sentence in sentences:
            if len(sentence) > (1000 if gap else 2500):
                raise BotError("review_text_too_long", "研究中有一段内容过长，已有原稿已保留，请将该段拆分后继续")
            if len(current + sentence) > (1000 if gap else 2500):
                chunks.append(current)
                current = ""
            current += sentence
        if current:
            chunks.append(current)
        for chunk in chunks:
            item = {"id": f"study-{len(items)}", "type": "gap" if gap else "inference",
                    "section": section, "text": chunk}
            if not gap:
                item["refs"] = list(dict.fromkeys(refs))
            items.append(item)
        if len(items) > 120:
            raise BotError("review_text_too_long", "研究内容超出本轮核验范围，已有原稿已保留，请按主题拆分后继续")

    all_refs = []
    for claim in study.claims:
        refs = sources.get(claim.source_id, [])
        if not refs:
            raise BotError("invalid_evidence", "研究引用的原始资料不可用")
        for experiment in claim.experiment_ids:
            if not experiments.get(experiment):
                raise BotError("invalid_evidence", "研究引用的验证记录不可用")
            refs = [*refs, *experiments[experiment]]
        if len(set(refs)) > 20:
            raise BotError("review_text_too_long", "单条观点关联的验证过多，请拆分观点后继续")
        all_refs.extend(refs)
        add("待验证的笔记观点：" + claim.statement + "\n结论：" + ASSESSMENT[claim.assessment]
            + "。\n理由：" + claim.reason, refs)
        if claim.conditions:
            add("适用条件与验证定义：\n" + "\n".join(claim.conditions), refs, "constraints")
        if claim.risks:
            add("风险与证据边界：\n" + "\n".join(claim.risks), refs, "risk_actions")
    refs = list(dict.fromkeys(all_refs))[:20]
    add("研究主题：" + study.title, refs, "overview")
    if study.assumptions:
        add("研究假设：\n" + "\n".join(study.assumptions), refs, "constraints")
    for limitation in study.limitations:
        add(limitation, refs, "gaps", gap=True)
    return ReportDocument.model_validate({"schema_version": 1, "items": items})
