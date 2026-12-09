"""Publish the existing scheduled premarket report to the authorized primary Bot."""

from __future__ import annotations

import json
from datetime import date, datetime, time, timezone

from trade_compass_agent.bots.premarket_activity import markdown_label, render as render_background_activity
from trade_compass_agent.bots.store import ACKNOWLEDGEMENT_KINDS, BotError, record_event
from trade_compass_agent.data.corporate_calendar import (
    SHANGHAI,
    calendar_coverage_gaps,
    calendar_gap_text,
    render_corporate_calendar,
)
from trade_compass_agent.data.issuer_calendar import document_link, valid_confirmation
from trade_compass_agent.ops.run_content import extract_analysis_from_step_data

def market_now() -> datetime:
    return datetime.now(SHANGHAI)


def _report_link(run_id: str) -> str:
    return f"[查看本次盘前任务](/jobs/premarket/workspace?run={run_id}&step=agent_briefing)"


def read_report(service, bot_id, run_id):
    """Read a terminal run only through the briefing delivered to this seat."""
    missing = BotError("premarket_report_not_found", "找不到这次已发布的盘前任务", 404)
    with service.connect() as db:
        bot = service._bot(db, bot_id)
        run = db.execute(
            "SELECT o.id AS message_id, j.status, j.started_at, j.finished_at "
            "FROM bot_outbox o JOIN job_runs j ON j.id=json_extract(o.payload,'$.premarket_run_id') "
            "WHERE o.bot_id=? AND o.session_id=? AND o.state='delivered' AND j.id=? "
            "AND j.job_id='premarket' AND j.trigger='scheduler' AND j.status IN ('completed','degraded')",
            (bot_id, bot["main_session_id"], run_id),
        ).fetchone()
    if run is None:
        raise missing

    session = service.sessions.load(bot["main_session_id"])
    message = next((row for row in session.messages if row.message_id == run["message_id"]), None) if session else None
    metadata = (message.metadata or {}) if message else {}
    if (not message or message.role != "assistant"
            or metadata.get("bot_id") != bot_id or metadata.get("premarket_run_id") != run_id):
        raise missing
    return {
        "status": run["status"], "started_at": run["started_at"], "finished_at": run["finished_at"],
        "report": message.content.removesuffix("\n\n" + _report_link(run_id)),
        "issuer_links": metadata.get("premarket_issuer_links", []),
    }


def scheduled_primary(db, owner, *, capabilities=()):
    row = db.execute(
        "SELECT b.id,b.main_session_id,b.spec FROM bot_owner_settings p "
        "JOIN bots b ON b.id=p.primary_bot_id AND b.owner_id=p.owner_id "
        "WHERE p.owner_id=? AND b.lifecycle='active'", (owner,),
    ).fetchone()
    if row is None:
        return None
    spec = json.loads(row["spec"])
    if spec.get("autonomy_enabled") and all(spec.get("capabilities", {}).get(key) for key in capabilities):
        return row
    return None


def workbench_delivery_enabled(db, job_id) -> bool:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='builtin_job_delivery'").fetchone():
        return True
    row = db.execute("SELECT delivery_json FROM builtin_job_delivery WHERE job_id=?", (job_id,)).fetchone()
    return row is None or "web_log" in json.loads(row[0]).get("channels", [])


def record_missed_slot(db, run_id: str, reason: str, planned: datetime, woke: datetime, phase: str) -> None:
    """Expose the scheduler's gap in replay without publishing a briefing."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bot_owner_settings'").fetchone():
        return
    bot = scheduled_primary(db, "local", capabilities=("portfolio_readonly", "watchlists_and_catalysts"))
    if bot is None or not workbench_delivery_enabled(db, "premarket"):
        return
    record_event(db, bot["id"], "observation_gap", f"premarket-missed:{planned.date().isoformat()}", {
        "job_run_id": run_id, "reason": "premarket_window_missed", "content": reason,
        "scheduled_for": planned.isoformat(), "actual_wake_at": woke.isoformat(), "market_phase": phase,
    }, state="consumed", created_at=woke.astimezone(timezone.utc).isoformat())


def enqueue(db, run_id: str, calendar: dict, *, complete: bool) -> None:
    """Share the job's terminal transaction. First-time provisioning stays with the portal."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bot_owner_settings'").fetchone():
        return
    bot = scheduled_primary(db, "local", capabilities=("portfolio_readonly", "watchlists_and_catalysts"))
    if bot is None or not workbench_delivery_enabled(db, "premarket"):
        return
    day = calendar["day"]
    at = market_now()
    if day != at.date().isoformat():
        return
    if gaps := calendar_coverage_gaps(calendar):
        record_event(db, bot["id"], "observation_gap", f"premarket-calendar-coverage:{run_id}", {
            "reason": "premarket_calendar_coverage", "job_run_id": run_id, "day": day,
            "content": "盘前日历资料缺口 · " + " ".join(calendar_gap_text(gap) for gap in gaps),
            "calendar_gaps": gaps,
        }, state="consumed", created_at=at.astimezone(timezone.utc).isoformat())
    if calendar["state"] == "sample":
        return
    message_id = f"premarket-briefing:local:{day}"
    # The queue holds the calendar only. Full analysis is read from the exact
    # terminal run at delivery, within the remaining pre-open window.
    content = render_corporate_calendar(calendar)
    if not complete:
        content += "\n\n盘前分析部分完成。"
    content += "\n\n" + _report_link(run_id)
    payload = {"role": "assistant", "content": content, "message_id": message_id, "bot_id": bot["id"],
               "premarket_run_id": run_id, "premarket_day": day, "premarket_late": calendar["late"]}
    issuer_links = sorted({document_link(confirmation) for event in calendar["events"]
                           if (confirmation := valid_confirmation(event)) is not None})
    if issuer_links:
        payload["premarket_issuer_links"] = issuer_links
    db.execute(
        "INSERT OR IGNORE INTO bot_outbox(id,bot_id,session_id,payload,created_at) VALUES(?,?,?,?,?)",
        (message_id, bot["id"], bot["main_session_id"], json.dumps(payload, ensure_ascii=False),
         at.astimezone(timezone.utc).isoformat()),
    )


def deliver(service, row, payload) -> None:
    """Fence the destination and delivery window at the transcript write."""
    run_id, day = payload["premarket_run_id"], date.fromisoformat(payload["premarket_day"])
    with service.connect(write=True) as db:
        # A previous attempt may have appended the transcript before SQLite was
        # available to record publication. Never rewrite that visible message.
        session = service.sessions.load(row["session_id"])
        prior = next((item for item in session.messages if item.message_id == row["id"]), None) if session else None
        at = market_now()
        if prior is not None:
            if (prior.metadata or {}).get("premarket_run_id") != run_id:
                raise ValueError("Premarket publication has a different origin")
            payload["content"] = prior.content
        else:
            bot = scheduled_primary(db, service.owner_id, capabilities=("portfolio_readonly", "watchlists_and_catalysts"))
            reason = None
            if at.date() != day:
                reason = "past_trading_day"
            elif not bot or (bot["id"], bot["main_session_id"]) != (row["bot_id"], row["session_id"]):
                reason = "recipient_changed"
            elif not workbench_delivery_enabled(db, "premarket"):
                reason = "local_delivery_disabled"
            if reason:
                db.execute("DELETE FROM bot_outbox WHERE id=?", (row["id"],))
                service._event(db, row["bot_id"], "premarket_delivery", f"premarket:{run_id}",
                               {"run_id": run_id, "day": str(day), "outcome": reason}, state="consumed")
                return
            late = at.time() >= time(9, 30) or payload["premarket_late"]
            report = None if late else _early_report(db, run_id)
            body = payload["content"] if report is None else report + "\n\n" + _report_link(run_id)
            if not late:
                activity = render_background_activity(service, db, bot["id"], day)
                approvals = _pending_approvals(db, bot["id"], at)
                body = "\n\n".join(section for section in (approvals, activity, body) if section)
            payload["content"] = f"## {day} {'盘前简报补验' if late else '盘前简报'}\n\n{body}"
            service._materialize_publication(row, payload)
        db.execute("UPDATE bot_outbox SET state='delivered',attempt=attempt+1,payload=? WHERE id=?",
                   (json.dumps(payload, ensure_ascii=False), row["id"]))
        service._event(db, row["bot_id"], "message_published", f"published:{row['id']}",
                       {"message_id": row["id"], "run_id": run_id}, state="consumed")


def _pending_approvals(db, bot_id: str, at: datetime) -> str:
    stamp = at.astimezone(timezone.utc).isoformat()
    rows = db.execute(
        "SELECT id,kind,title,expires_at FROM bot_attentions WHERE bot_id=? AND state IN ('open','skill_review','delegation_review') "
        "AND (expires_at IS NULL OR expires_at>?) "
        "ORDER BY expires_at IS NULL,expires_at,created_at DESC,id",
        (bot_id, stamp),
    )
    items = []
    for row in rows:
        if row["kind"] in ACKNOWLEDGEMENT_KINDS:
            continue
        title = markdown_label(row["title"])
        item = f"- [{title}](#bot-attention-{row['id']})"
        if row["expires_at"]:
            expires = datetime.fromisoformat(row["expires_at"]).astimezone(SHANGHAI)
            item += f" · {expires:%m-%d %H:%M} 截止（北京时间）"
        items.append(item)
    return "\n".join([f"### 发布时待确认（{len(items)} 项）", "", *items]) if items else ""


def _early_report(db, run_id):
    row = db.execute(
        "SELECT r.status,j.data_json FROM job_runs r JOIN step_runs j ON j.run_id=r.id "
        "WHERE r.id=? AND r.job_id='premarket' AND r.trigger='scheduler' AND r.status IN ('completed','degraded') "
        "AND j.step_id='workflow' AND j.status='completed'", (run_id,),
    ).fetchone()
    if row is None or not row["data_json"]:
        return None
    verification = json.loads(row["data_json"]).get("verification", {})
    if verification.get("schema_version") != 1 or verification.get("status") not in {"complete", "incomplete"}:
        return None
    report = extract_analysis_from_step_data(row["data_json"])
    if not report:
        return None
    return "盘前分析部分完成。\n\n" + report if row["status"] == "degraded" or verification["status"] == "incomplete" else report
