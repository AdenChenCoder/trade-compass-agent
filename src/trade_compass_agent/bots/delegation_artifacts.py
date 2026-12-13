"""Bind an explicitly delegated report to its original publication and bytes."""

from __future__ import annotations

import json
from hashlib import sha256

from trade_compass_agent.bots.store import BotError
from trade_compass_agent.runtime.bot_report_publication import read_owned_publication


def verified(service, db, bot_id, artifact_id):
    """Return only the approved report body, without its source files or drafts."""
    row = service._owned(db, "bot_artifacts", bot_id, artifact_id)
    try:
        if row["evidence_state"] != "validated":
            raise ValueError("unfinished report")
        if row["kind"] == "delegation_report":
            from trade_compass_agent.bots.delegation import read_report

            text = read_report(service, db, bot_id, artifact_id)["content"]
            result = db.execute("SELECT verification FROM bot_workflow_reports WHERE artifact_id=? AND run_id=?",
                                (artifact_id, row["run_id"])).fetchone()
            verification = json.loads(result["verification"])
        else:
            saved = json.loads(service._read_verified(row))
            args = artifact_id, row["run_id"], row["work_id"]
            if row["kind"] == "study":
                text, verification = saved["report"], saved["verification"]
            elif row["kind"] in {"workflow_report", "close_review"}:
                query = (
                    "SELECT verification FROM bot_workflow_reports WHERE artifact_id=? AND run_id=? AND work_id=?"
                    if row["kind"] == "workflow_report" else
                    "SELECT verification FROM bot_close_checks WHERE artifact_id=? AND result_run_id=? AND work_id=? "
                    "AND state IN ('baseline','changed','unchanged')"
                )
                result = db.execute(query, args).fetchone()
                text, verification = saved, json.loads(result["verification"]) if result else {}
            else:
                raise ValueError("unsupported report")
            run = db.execute(
                "SELECT r.execution_session_id FROM bot_runs r JOIN job_runs j ON j.id=r.run_id "
                "WHERE r.run_id=? AND r.work_id=? AND r.bot_id=? AND j.status='completed'",
                (row["run_id"], row["work_id"], bot_id),
            ).fetchone()
            if not run or verification.get("status") != "complete" or not isinstance(text, str) or not text.strip():
                raise ValueError("unfinished report")
            publication = read_owned_publication(service.data_dir, verification, row["run_id"])
            if publication["verification"]["status"] != "complete" or not publication["published_document"]:
                raise ValueError("unfinished publication")
            if row["kind"] == "close_review" and publication.get("close_text") != text:
                raise ValueError("different report")
            text_digest = publication.get("bot_report_text_sha256")
            if text_digest is not None and text_digest != sha256(text.encode()).hexdigest():
                raise ValueError("different report text")
            if row["kind"] != "close_review" and text_digest is None:
                # Older directly verified reports may have the exact result in
                # the owning execution session rather than in the publication.
                session = service.sessions.get(run["execution_session_id"])
                if not session or not any(message.role == "assistant" and message.content == text
                                          and message.verification == verification for message in session.messages):
                    raise ValueError("unbound report text")
    except (BotError, OSError, ValueError, TypeError, KeyError) as exc:
        raise BotError("delegation_artifact_unavailable", "这份成果尚未完成核验或原件无法读取，暂不能委派。") from exc
    return {
        "id": artifact_id, "name": row["title"], "kind": row["kind"], "sha256": row["sha256"],
        "run_id": row["run_id"], "revision": row["revision"], "publication_id": verification["artifact_id"],
        "publication_sha256": verification["artifact_sha256"], "content": text,
    }


def read_bound(service, db, bot_id, binding):
    try:
        record = verified(service, db, bot_id, binding["id"])
    except BotError as exc:
        if exc.code != "not_found":
            raise
        raise BotError("delegation_artifact_unavailable", "委派成果暂时无法读取。") from exc
    if any(record.get(key) != value for key, value in binding.items()):
        raise BotError("delegation_artifact_changed", "委派成果的版本已改变，请重新确认。")
    return record
