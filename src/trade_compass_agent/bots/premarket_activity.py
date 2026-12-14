"""Read the primary Bot's completed background work for its morning conversation."""
from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from string import punctuation

from trade_compass_agent.bots.models import StudyDocument
from trade_compass_agent.bots.publication import ASSESSMENT
from trade_compass_agent.bots.store import BotError
from trade_compass_agent.data.corporate_calendar import SHANGHAI
from trade_compass_agent.ops.trading_calendar import prev_trading_day
from trade_compass_agent.runtime.bot_report_publication import read_owned_publication

_MARKDOWN_ESCAPES = str.maketrans({char: "\\" + char for char in punctuation})
_PREVIEW_SIZE = 5


def _one_line(text: str) -> str:
    return " ".join(text.split())


def markdown_label(text: str) -> str:
    return _one_line(text).translate(_MARKDOWN_ESCAPES)


def _complete(verification: dict) -> bool:
    return (
        verification.get("schema_version") == 1
        and verification.get("status") == "complete"
        and verification.get("report") == "complete"
        and verification.get("execution") == "completed"
        and verification.get("data") == "available"
        and not verification.get("findings")
    )


def verified_study(service, record):
    content = json.loads(service._read_verified(record))
    verification = content.get("verification", {})
    if content.get("presentation") != "reviewed_report" or not _complete(verification):
        return None
    publication = read_owned_publication(service.data_dir, verification, record["run_id"])
    if (
        publication.get("document_origin") != "structured"
        or not _complete(publication.get("verification", {}))
        or not publication.get("published_document", {}).get("items")
    ):
        return None
    return StudyDocument.model_validate(content["study"])


def study_changes(db, service, record, study):
    previous = db.execute(
        "SELECT a.*,j.status AS run_status FROM bot_artifacts a JOIN job_runs j ON j.id=a.run_id "
        "WHERE a.bot_id=? AND a.work_id=? AND a.revision<? AND a.kind='study' "
        "ORDER BY a.revision DESC LIMIT 1",
        (record["bot_id"], record["work_id"], record["revision"]),
    ).fetchone()
    if previous is None:
        return [], None
    unavailable = ([], "上版成果待核实，两版暂无法比较。")
    if previous["run_status"] != "completed" or previous["evidence_state"] != "validated":
        return unavailable
    try:
        old_study = verified_study(service, previous)
    except (OSError, KeyError, ValueError, AttributeError, TypeError, BotError):
        return unavailable
    if old_study is None:
        return unavailable
    if {_one_line(text) for text in old_study.assumptions} != {_one_line(text) for text in study.assumptions}:
        return [], "两版研究前提不同，判断暂无法直接比较。"

    # A model-generated claim ID or report title can be reused for a different
    # proposition. Match the immutable hypothesis and its scope instead.
    def identity(claim):
        return (
            claim.source_id, claim.quote, _one_line(claim.statement), claim.testability,
            frozenset(_one_line(condition) for condition in claim.conditions),
        )

    old = {identity(claim): claim for claim in old_study.claims}
    old_keys = Counter(identity(claim) for claim in old_study.claims)
    new_keys = Counter(identity(claim) for claim in study.claims)
    changes = []
    for claim in study.claims:
        key = identity(claim)
        if old_keys[key] != 1 or new_keys[key] != 1 or old[key].assessment == claim.assessment:
            continue
        old_version = previous["revision"]
        before = ASSESSMENT[old[key].assessment]
        after = ASSESSMENT[claim.assessment]
        label = markdown_label(claim.statement) if len(_one_line(claim.statement)) <= 120 else "观点判断"
        detail = f"  - {label} · [{before}（第 {old_version} 版）](#bot-artifact-{previous['id']}) → {after}"
        if len(_one_line(claim.reason)) <= 160:
            detail += f" · {markdown_label(claim.reason)}"
        changes.append(detail)
    limitation = None
    if old_keys != new_keys or any(count > 1 for count in new_keys.values()):
        limitation = "部分观点无法在两版间逐一对应。"
    return changes, limitation


def _render_close_review(db, service, row, title, content):
    from trade_compass_agent.bots import close_review

    verification = json.loads(row["close_verification"] or "{}")
    if not isinstance(content, str) or not content.strip() or not _complete(verification):
        return [f"- {title} · 成果待核实"], False
    result = [f"- {title} · 核验完成"]
    if row["close_state"] != "changed":
        return result, True

    judgment = json.loads(row["close_judgment"])
    version = row["close_version"]
    assessment = judgment["assessment"]
    report = read_owned_publication(service.data_dir, verification, row["result_run"])
    if (
        not _complete(report["verification"])
        or report.get("close_text") != content
        or report.get("close_judgment") != judgment
        or report.get("close_assessment_confirmation") != assessment
        or version != row["revision"]
        or assessment not in close_review.LABEL
        or assessment == "insufficient"
    ):
        return [f"- {markdown_label(row['work_title'])} · 成果待核实"], False

    try:
        previous = close_review._prior(db, service, row)
        if (
            previous and previous["bot_id"] == row["bot_id"] and previous["version"] == version - 1
            and previous["evidence_state"] == "validated" and _complete(json.loads(previous["verification"]))
        ):
            before = json.loads(previous["judgment"])["assessment"]
            if before in close_review.LABEL and before not in ("insufficient", assessment):
                change = close_review.judgment_change(previous, before, assessment, version)
                return [*result, f"  - {change}"], True
    except (OSError, KeyError, ValueError, AttributeError, TypeError, BotError):
        pass
    return [*result, "  - 上版收盘依据待核实，两版暂无法比较。"], True


def _render_work(db, service, row):
    title = markdown_label(row["title"] or row["work_title"])
    if row["id"]:
        title = f"[{title}](#bot-artifact-{row['id']})"
    if row["run_status"] != "completed":
        state = "部分待核实" if row["run_status"] == "degraded" else "本轮核验未完成"
        return [f"- {title} · {state}"], False

    try:
        if row["artifact_id"]:
            if not row["id"] or row["evidence_state"] != "validated":
                return [f"- {title} · 成果待核实"], False
            if row["kind"] == "study":
                study = verified_study(service, row)
                if study is None:
                    return [f"- {title} · 成果待核实"], False
                counts = Counter(claim.assessment for claim in study.claims)
                result = "、".join(f"{counts[key]} 项{label}" for key, label in ASSESSMENT.items() if counts[key])
                changes, limitation = study_changes(db, service, row, study)
                if limitation:
                    changes.append(f"  - {limitation}")
                return [f"- {title} · 第 {row['revision']} 版 · {result}", *changes], True
            content = json.loads(service._read_verified(row))
            if row["kind"] == "close_review":
                return _render_close_review(db, service, row, title, content)
            if row["kind"] != "workflow_report" or not isinstance(content, str) or not content.strip():
                return [f"- {title} · 成果待核实"], False
            if _complete(json.loads(row["workflow_verification"] or "{}")):
                return [f"- {title} · 核验完成"], True
        elif row["batch_id"]:
            verification = json.loads(row["checkpoint"]).get("verification", {})
            if _complete(verification):
                publication = read_owned_publication(service.data_dir, verification, row["result_run"])
                if _complete(publication.get("verification", {})) and publication.get("published_document"):
                    return [f"- {title} · 订阅资料核验完成"], True
        elif row["verification_status"] == "complete":
            # Plain reports from older work persist terminal review status on
            # their own completion event. There is no versioned study to compare.
            return [f"- {title} · 核验完成"], True
    except (OSError, KeyError, ValueError, AttributeError, TypeError, BotError):
        return [f"- {markdown_label(row['work_title'])} · 成果暂时无法读取"], False
    return [f"- {title} · 成果待核实"], False


def render(service, db, bot_id: str, day: date) -> str:
    start_day = prev_trading_day(day)
    since, until = (
        datetime.combine(value, time.min, SHANGHAI).astimezone(timezone.utc).isoformat()
        for value in (start_day, day)
    )
    rows = db.execute(
        """SELECT a.*, w.id AS owned_work, w.title AS work_title, j.status AS run_status,
                  j.artifact AS artifact_id, j.id AS result_run, r.checkpoint, b.id AS batch_id,
                  f.verification AS workflow_verification,c.verification AS close_verification,
                  c.state AS close_state,c.judgment AS close_judgment,c.version AS close_version,
                  c.responsibility_id,c.responsibility_revision,c.day,
                  json_extract(e.payload, '$.verification_status') AS verification_status
           FROM bot_runs r JOIN job_runs j ON j.id=r.run_id
           JOIN bot_work_items w ON w.id=r.work_id AND w.bot_id=r.bot_id
           LEFT JOIN bot_artifacts a ON a.id=j.artifact AND a.run_id=r.run_id
                     AND a.bot_id=r.bot_id AND a.work_id=r.work_id
           LEFT JOIN bot_workflow_reports f ON f.run_id=r.run_id AND f.work_id=r.work_id AND f.artifact_id=a.id
           LEFT JOIN bot_close_checks c ON c.result_run_id=r.run_id AND c.work_id=r.work_id AND c.artifact_id=a.id
           LEFT JOIN bot_work_event_batches b ON b.result_run_id=r.run_id AND b.work_id=r.work_id AND b.state='analyzed'
           LEFT JOIN bot_events e ON e.bot_id=r.bot_id AND e.kind='work_updated' AND e.dedupe_key='result:' || r.run_id
           WHERE r.bot_id=? AND r.purpose='work' AND j.finished_at>=? AND j.finished_at<?
             AND (j.status IN ('failed','timed_out','degraded') OR
                  (j.status='completed' AND (j.artifact IS NOT NULL OR b.id IS NOT NULL OR
                   (json_extract(e.payload, '$.verification_status') IS NOT NULL
                    AND json_extract(r.checkpoint, '$.kind') IN ('finish_work','publish_finding')))))
           ORDER BY j.finished_at DESC,r.rowid DESC""",
        (bot_id, since, until),
    )
    work = {}
    for row in rows:
        if row["owned_work"] not in work:
            work[row["owned_work"]] = _render_work(db, service, row)
    observations = _observations(db, bot_id, since, until)
    if not work and not observations:
        return ""

    completed = sum(verified for _, verified in work.values())
    yesterday = day - timedelta(days=1)
    period = str(start_day) if start_day == yesterday else f"{start_day} 至 {yesterday}"
    lines = [f"### 后台核验（{period}）", ""]
    if observations:
        lines.extend(f"- {summary}" for summary in observations)
    if work:
        counts = f"核验完成 {completed} 项"
        if len(work) > completed:
            counts += f"，另有 {len(work) - completed} 项待核实"
        lines.extend([f"- {counts}", ""])
        ranked = sorted(work.values(), key=lambda item: (len(item[0]) > 1, not item[1]), reverse=True)
        for entries, _ in ranked[:_PREVIEW_SIZE]:
            lines.extend(entries[:4])
            if len(entries) > 4:
                lines.append("  - 其余观点见原成果。")
        if len(work) > _PREVIEW_SIZE:
            lines.extend(["", f"其余 {len(work) - _PREVIEW_SIZE} 项可在「工作与设置」中查看。"])
    return "\n".join(lines)


def _observations(db, bot_id, since, until):
    signal_count = db.execute(
        """SELECT COUNT(*) FROM (
               SELECT DISTINCT json_extract(e.payload, '$.audit_id'), json_extract(e.payload, '$.horizon')
               FROM bot_event_dispositions d JOIN bot_events e ON e.id=d.event_id
               WHERE e.bot_id=? AND e.kind='signal_observation' AND d.outcome='signal_reviewed'
                 AND d.observed_at>=? AND d.observed_at<?
           )""",
        (bot_id, since, until),
    ).fetchone()[0]
    announcement_count = db.execute(
        """SELECT COUNT(*) FROM bot_announcement_reviews a, json_each(a.finding) AS item
           WHERE a.bot_id=? AND json_extract(item.value, '$.status') IN ('material','routine')
             AND json_extract(item.value, '$.analyzed_at')>=? AND json_extract(item.value, '$.analyzed_at')<?""",
        (bot_id, since, until),
    ).fetchone()[0]
    result = []
    if announcement_count:
        result.append(f"公告正文核对 {announcement_count} 份")
    if signal_count:
        result.append(f"到期信号价格复盘 {signal_count} 项")
    return result
