"""Human-approved publication of time-sensitive holding disclosure results."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from trade_compass_agent.bots.models import AnnouncementAlertApproval, ResponsibilitySpec
from trade_compass_agent.bots.observations import BREAK, CLOSE, REPLAY_DAYS, RESUME, SHANGHAI, _market_phase
from trade_compass_agent.bots.store import BotError, now
from trade_compass_agent.portfolio.trading_policy import portfolio_transaction

EVENT_PREFIX = "bot-announcement:"


def _permitted(bot):
    spec = bot["spec"]
    return bot["lifecycle"] == "active" and spec["autonomy_enabled"] and all(
        spec["capabilities"][cap] for cap in ("portfolio_readonly", "web_research", "pdf_filing_evidence")
    )


def _current(db, responsibility_id, revision):
    return db.execute(
        "SELECT * FROM bot_announcement_alert_grants WHERE responsibility_id=? AND responsibility_revision=? "
        "AND revoked_at IS NULL",
        (responsibility_id, revision),
    ).fetchone()


def rule_status(db, bot, row, at):
    permit = db.execute(
        "SELECT granted_at FROM bot_holding_announcement_permissions WHERE responsibility_id=? AND responsibility_revision=?",
        (row["id"], row["revision"]),
    ).fetchone()
    if not permit:
        return None
    eligible = datetime.fromisoformat(permit["granted_at"]) + timedelta(days=REPLAY_DAYS)
    start = (at - timedelta(days=REPLAY_DAYS)).isoformat()
    reviewed, would_alert = db.execute(
        """
        WITH findings AS (
            SELECT a.id AS review_id, json_extract(a.finding,'$."' || item.event_id || '"') AS finding
            FROM bot_event_dispositions d JOIN bot_announcement_review_grants g ON g.observation_id=d.event_id
            JOIN bot_announcement_review_items item ON item.event_id=g.event_id
            JOIN bot_announcement_reviews a ON a.id=item.review_id
            WHERE d.responsibility_id=? AND d.responsibility_revision=? AND d.observed_at BETWEEN ? AND ?
        )
        SELECT COUNT(DISTINCT CASE WHEN json_extract(finding,'$.status') IN ('routine','material') THEN review_id END),
            COUNT(DISTINCT CASE WHEN json_extract(finding,'$.would_interrupt')=1 THEN review_id END) FROM findings
        """, (row["id"], row["revision"], start, at.isoformat()),
    ).fetchone()
    generation = db.execute(
        "SELECT COUNT(*)+COUNT(revoked_at) FROM bot_announcement_alert_grants WHERE responsibility_id=?", (row["id"],),
    ).fetchone()[0]
    return {
        "revision": row["revision"] + generation, "enabled": _current(db, row["id"], row["revision"]) is not None,
        "eligible_at": eligible.isoformat(), "period_elapsed": at >= eligible,
        "can_request": at >= eligible and reviewed > 0 and _permitted(bot),
        "window_start": start, "window_end": at.isoformat(), "reviewed": reviewed, "would_alert": would_alert,
    }


def _rule(service, db, bot, responsibility_id, at):
    row = service._owned(db, "bot_responsibilities", bot["id"], responsibility_id)
    status = rule_status(db, bot, row, at) if row["state"] == "active" else None
    if status is None:
        raise BotError("announcement_alerts_unavailable", "只有已授权核对正文的持仓观察可以开启提醒")
    condition = ResponsibilitySpec.model_validate_json(row["spec"]).trigger
    condition.review_documents = True
    return row, condition, status


def change(service, bot_id, responsibility_id, request):
    command = {"op": "announcement_alerts", "bot": bot_id, "responsibility_id": responsibility_id, **request.model_dump(mode="json")}
    at = datetime.now(timezone.utc)
    with service.connect(write=True) as db:
        bot = service._bot(db, bot_id)
        if (previous := service._command(db, request.request_id, command)) is not None:
            return previous
        row, condition, status = _rule(service, db, bot, responsibility_id, at)
        service._revision(status, request.expected_revision)
        if request.action == "revoke":
            grant = _current(db, responsibility_id, row["revision"])
            if grant is None:
                raise BotError("alerts_not_enabled", "这项观察尚未开启公告提醒")
            db.execute("UPDATE bot_announcement_alert_grants SET revoked_at=? WHERE approval_id=?", (at.isoformat(), grant["approval_id"]))
            db.execute("UPDATE bot_announcement_alerts SET next_at=NULL WHERE approval_id=? AND state='queued'", (grant["approval_id"],))
            service._event(db, bot_id, "announcement_alert_revoked", request.request_id, {
                "responsibility_id": responsibility_id, "approval_id": grant["approval_id"],
            }, state="consumed")
            result = {"state": "observing", "revision": status["revision"] + 1}
        else:
            if status["enabled"] or not status["can_request"]:
                raise BotError("announcement_replay_required", "需要观察满七天，并在近期回放中至少核对一批公告")
            proposal = AnnouncementAlertApproval(
                responsibility_id=responsibility_id, responsibility_revision=row["revision"], alert_revision=status["revision"],
                bot_revision=bot["revision"], condition=condition,
                **{key: status[key] for key in ("window_start", "window_end", "reviewed", "would_alert")},
            )
            title = "确认开启持仓重大公告提醒"
            attention_id, suppressed, created = service._insert_attention(
                db, bot, work_id=None, run_id=None, kind="responsibility", title=title,
                request_id=request.request_id,
                question="同意后，当日新发现并在同一交易时段核实的持仓股重大公告，会在对话提醒。已开启的通知渠道会收到简讯。",
                dedupe_key=f"announcement-alert:{responsibility_id}:{status['revision']}:{bot['revision']}",
                choices=[], payload_dict=proposal.model_dump(mode="json"), responsibility_id=responsibility_id,
                expires_at=(at + timedelta(days=REPLAY_DAYS)).isoformat(),
            )
            if created:
                service._publish(db, bot, f"announcement-permission:{attention_id}", "assistant", title, attention_id=attention_id)
            result = {"state": "suppressed" if suppressed else "awaiting_approval", "attention_id": attention_id}
        service._remember(db, request.request_id, command, result)
    service.flush_outbox()
    return result


def approve(service, db, bot, attention_id, payload):
    proposal = AnnouncementAlertApproval.model_validate(payload)
    at = datetime.now(timezone.utc)
    row, condition, status = _rule(service, db, bot, proposal.responsibility_id, at)
    service._revision(bot, proposal.bot_revision)
    service._revision(row, proposal.responsibility_revision)
    service._revision(status, proposal.alert_revision)
    if status["enabled"] or not status["can_request"] or condition != proposal.condition:
        raise BotError("announcement_alert_scope_changed", "公告观察或授权已变化，请重新查看回放")
    db.execute("INSERT INTO bot_announcement_alert_grants VALUES(?,?,?,?,NULL)", (
        attention_id, row["id"], row["revision"], at.isoformat(),
    ))
    service._event(db, bot["id"], "announcement_alert_granted", f"grant:{attention_id}", {
        "responsibility_id": row["id"], "approval_id": attention_id,
    }, state="consumed")
    return {"responsibility_id": row["id"], "announcement_alerts": "enabled", "revision": status["revision"] + 1}


def _window(observed, scheduled, published_on, at):
    """An interrupt belongs to one continuous Shanghai trading session."""
    local = observed.astimezone(SHANGHAI)
    if _market_phase(local) != "trading" or published_on != local.date().isoformat() or observed - scheduled > timedelta(minutes=15):
        return None
    end = BREAK if local.time() < RESUME else CLOSE
    cutoff = local.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0).astimezone(timezone.utc)
    return cutoff if observed <= at < cutoff else None


def _suppressed(service, symbol, responsibility_id, event_id):
    return service.decisions.match_suppression(
        attention_kind="announcement_alert", dedupe_key=f"announcement-alert:{event_id}", symbol=symbol,
        responsibility_id=responsibility_id,
    )


def stage(service, db, bot, review_id, results, newly_analyzed, at):
    """Bind a valid finding to the authority that existed before discovery."""
    existing = db.execute("SELECT 1 FROM bot_announcement_alerts WHERE review_id=?", (review_id,)).fetchone()
    for event_id in newly_analyzed:
        result = results[event_id]
        if result["status"] != "material":
            continue
        linked = db.execute(
            """
            SELECT d.event_id AS observation_id,d.observed_at,d.responsibility_id,r.spec,
                json_extract(observation.payload,'$.scheduled_for') AS scheduled_for,
                json_extract(raw.payload,'$.published_on') AS published_on,
                json_extract(raw.payload,'$.symbol') AS symbol, raw.created_at AS first_seen,
                permission.approval_id,permission.granted_at
            FROM bot_announcement_review_grants edge
            JOIN bot_event_dispositions d ON d.event_id=edge.observation_id
            JOIN bot_events observation ON observation.id=edge.observation_id
            JOIN bot_events raw ON raw.id=edge.event_id
            JOIN bot_responsibilities r ON r.id=d.responsibility_id AND r.revision=d.responsibility_revision
            LEFT JOIN bot_announcement_alert_grants permission ON permission.responsibility_id=r.id
                 AND permission.responsibility_revision=r.revision AND permission.revoked_at IS NULL
            WHERE edge.event_id=? AND r.state='active' AND r.bot_id=?
            ORDER BY permission.granted_at, observation.seq
            """, (event_id, bot["id"]),
        ).fetchall()
        result["would_interrupt"] = False
        reason = "outside_window"
        for link in linked:
            observed = datetime.fromisoformat(link["observed_at"])
            cutoff = _window(observed, datetime.fromisoformat(link["scheduled_for"]), link["published_on"], at)
            if cutoff is None:
                continue
            if _suppressed(service, link["symbol"], link["responsibility_id"], event_id):
                reason = "suppressed"
                continue
            result["would_interrupt"] = True
            if not link["approval_id"]:
                reason = "observe_only"
            elif min(link["observed_at"], link["first_seen"]) <= link["granted_at"]:
                reason = "before_grant"
            elif existing:
                reason = "merged"
            elif _permitted(bot):
                db.execute(
                    "INSERT INTO bot_announcement_alerts(review_id,bot_id,event_id,observation_id,approval_id,symbol,created_at,expires_at,state) "
                    "VALUES(?,?,?,?,?,?,?,?,'queued')",
                    (review_id, bot["id"], event_id, link["observation_id"], link["approval_id"], link["symbol"], at.isoformat(), cutoff.isoformat()),
                )
                reason = "queued"
                existing = True
                break
        result["alert_status"] = reason


def _authorized(service, db, row, ledger, at):
    from trade_compass_agent.bots.announcement_observations import _holding_symbols

    if row["expires_at"] <= at:
        return "expired"
    scope = db.execute(
        "SELECT r.id,r.spec FROM bot_announcement_alert_grants a JOIN bot_responsibilities r ON r.id=a.responsibility_id "
        "JOIN bot_holding_announcement_symbols h ON h.responsibility_id=r.id AND h.symbol=? "
        "JOIN bot_event_dispositions d ON d.event_id=? AND h.entered_at<=d.observed_at "
        "WHERE a.approval_id=? AND a.revoked_at IS NULL AND r.state='active' AND r.revision=a.responsibility_revision",
        (row["symbol"], row["observation_id"], row["approval_id"]),
    ).fetchone()
    if not scope or not _permitted(service._bot(db, row["bot_id"])):
        return "revoked"
    if _suppressed(service, row["symbol"], scope["id"], row["event_id"]):
        return "suppressed"
    account = json.loads(scope["spec"])["trigger"].get("account")
    return "valid" if row["symbol"] in _holding_symbols(ledger, account) else "out_of_scope"


def flush(service):
    """Called by the shared publisher under its cross-process lock."""
    ledger = service.data_dir / "paper_trades.jsonl"
    with service.connect() as db:
        pending = db.execute(
            "SELECT a.review_id FROM bot_announcement_alerts a JOIN bots b ON b.id=a.bot_id "
            "WHERE b.owner_id=? AND a.state='queued' AND (a.next_at IS NULL OR a.next_at<=? OR a.expires_at<=?) "
            "ORDER BY a.created_at LIMIT 30", (service.owner_id, now(), now()),
        ).fetchall()
    for item in pending:
        review_id = item["review_id"]
        try:
            with portfolio_transaction(ledger), service.connect(write=True) as db:
                row = db.execute("SELECT * FROM bot_announcement_alerts WHERE review_id=? AND state='queued'", (review_id,)).fetchone()
                if not row:
                    continue
                bot = service._bot(db, row["bot_id"])
                at = now()
                state = _authorized(service, db, row, ledger, at)
                message_id = f"announcement-alert:{review_id}"
                if state != "valid":
                    session = service.sessions.get(bot["main_session_id"])
                    previous = next((message for message in session.messages if message.message_id == message_id), None) if session else None
                    if previous is not None:
                        db.execute("UPDATE bot_announcement_alerts SET state='published',published_at=? WHERE review_id=?",
                                   (previous.timestamp.isoformat(), review_id))
                        service._event(db, bot["id"], "message_published", f"published:{message_id}",
                                       {"message_id": message_id}, state="consumed")
                    else:
                        db.execute("UPDATE bot_announcement_alerts SET state=? WHERE review_id=?", (state, review_id))
                    continue
                packet = json.loads(db.execute("SELECT finding FROM bot_announcement_reviews WHERE id=?", (review_id,)).fetchone()[0])
                title = packet[row["event_id"]]["tag"]
                content = f"{row['symbol']} 有一项已核对的持仓公告。{title}。可在观察回放查看引文和原公告。"
                service._publish(db, bot, message_id, "assistant", content, notify=True,
                                 observation_event_id=row["event_id"], announcement_review_id=review_id)
                outbox = db.execute("SELECT * FROM bot_outbox WHERE id=?", (message_id,)).fetchone()
                payload = json.loads(outbox["payload"])
                service._materialize_publication(outbox, payload, notification_id=EVENT_PREFIX + review_id, bot=bot)
                db.execute("UPDATE bot_outbox SET state='delivered',attempt=attempt+1 WHERE id=?", (message_id,))
                db.execute("UPDATE bot_announcement_alerts SET state='published',published_at=? WHERE review_id=?", (at, review_id))
                service._event(db, bot["id"], "message_published", f"published:{message_id}", {"message_id": message_id}, state="consumed")
            if deadline(service, review_id):
                service._notify_external_im_reminder()
        except (OSError, ValueError, KeyError, TypeError):
            retry = (datetime.now(timezone.utc) + timedelta(seconds=15)).isoformat()
            with service.connect(write=True) as db:
                db.execute("UPDATE bot_announcement_alerts SET next_at=?,attempts=attempts+1 WHERE review_id=? AND state='queued'",
                           (retry, review_id))


def deadline(service, review_id):
    """Recheck the rule before entrusting an external transport with a reminder."""
    ledger = service.data_dir / "paper_trades.jsonl"
    try:
        with portfolio_transaction(ledger), service.connect() as db:
            row = db.execute("SELECT * FROM bot_announcement_alerts WHERE review_id=? AND state='published'", (review_id,)).fetchone()
            if row and _authorized(service, db, row, ledger, now()) == "valid":
                return datetime.fromisoformat(row["expires_at"]).timestamp()
    except (OSError, ValueError, KeyError, TypeError, BotError):
        pass
    return None


def target(service, review_id):
    with service.connect() as db:
        row = db.execute(
            "SELECT a.bot_id,a.event_id FROM bot_announcement_alerts a JOIN bots b ON b.id=a.bot_id "
            "WHERE a.review_id=? AND a.state='published' AND b.owner_id=?",
            (review_id, service.owner_id),
        ).fetchone()
        if row is None:
            raise BotError("not_found", "找不到这条公告提醒", 404)
        return {"bot_id": row["bot_id"], "observation_event_id": row["event_id"]}
