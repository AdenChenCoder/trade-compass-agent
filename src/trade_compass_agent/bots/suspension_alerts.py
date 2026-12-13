"""Version-bound approval and delivery for verified holding suspension alerts."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

from trade_compass_agent.bots.models import ResponsibilitySpec, SuspensionAlertApproval
from trade_compass_agent.bots.observations import BREAK, CLOSE, REPLAY_DAYS, RESUME, SHANGHAI, _market_phase, _review
from trade_compass_agent.bots.store import BotError, digest, now
from trade_compass_agent.bots.suspension_observations import _held
from trade_compass_agent.domain import Notification
from trade_compass_agent.ops.notifications import JsonNotificationStore
from trade_compass_agent.portfolio.trading_policy import portfolio_transaction

EVENT_PREFIX = "bot-suspension:"


def _permitted(bot):
    spec = bot["spec"]
    return bot["lifecycle"] == "active" and spec["autonomy_enabled"] and all(
        spec["capabilities"][cap] for cap in ("portfolio_readonly", "market_data")
    )


def grant(db, responsibility_id, revision):
    return db.execute("SELECT * FROM bot_suspension_alert_grants WHERE responsibility_id=? AND responsibility_revision=?",
                      (responsibility_id, revision)).fetchone()


def _rule(service, db, bot, responsibility_id, revision):
    row = service._owned(db, "bot_responsibilities", bot["id"], responsibility_id)
    service._revision(row, revision)
    scope = db.execute("SELECT scope FROM bot_suspension_observers WHERE responsibility_id=?", (responsibility_id,)).fetchone()
    if not scope or row["state"] != "active":
        raise BotError("inactive_suspension_observation", "只有有效的持仓停牌观察可以管理提醒")
    return row, ResponsibilitySpec.model_validate_json(row["spec"]), json.loads(scope["scope"])


def _review_for_approval(service, db, bot, row, spec, scope, at):
    review, eligible = _review(db, row, at)
    if not _permitted(bot) or grant(db, row["id"], row["revision"]) or at < eligible or not review["valid_records"]:
        raise BotError("suspension_replay_required", "需要观察满七天，并在最近七天至少有一条已核实的停牌时段记录")
    if spec.trigger.account is not None:
        from trade_compass_agent.bots.risk_observations import bind_account

        actual = bind_account(service, spec.trigger)
        if (actual["account_id"], actual["account_opened_at"]) != (scope["account_id"], scope["account_opened_at"]):
            raise BotError("risk_account_changed", "模拟账户已变化，请重新交办观察", 409)
    return review


def change(service, bot_id, responsibility_id, request):
    command = {"op": "suspension_alerts", "bot": bot_id, "responsibility_id": responsibility_id, **request.model_dump(mode="json")}
    at = datetime.fromisoformat(now())
    with service.connect(write=True) as db:
        bot = service._bot(db, bot_id)
        if (previous := service._command(db, request.request_id, command)) is not None:
            return previous
        row, spec, scope = _rule(service, db, bot, responsibility_id, request.expected_revision)
        if request.action == "revoke":
            current = grant(db, responsibility_id, row["revision"])
            if not current:
                raise BotError("alerts_not_enabled", "这项观察尚未开启停牌提醒")
            revision = row["revision"] + 1
            db.execute("UPDATE bot_responsibilities SET revision=? WHERE id=?", (revision, responsibility_id))
            db.execute("UPDATE bot_suspension_alerts SET next_at=NULL WHERE approval_id=? AND notifications_done=0",
                       (current["attention_id"],))
            service._event(db, bot_id, "suspension_alert_revoked", request.request_id,
                           {"responsibility_id": responsibility_id, "attention_id": current["attention_id"], "revision": revision}, state="consumed")
            result = {"state": "observing", "revision": revision}
        else:
            review = _review_for_approval(service, db, bot, row, spec, scope, at)
            proposal = SuspensionAlertApproval(responsibility_id=responsibility_id, responsibility_revision=row["revision"],
                                               bot_revision=bot["revision"], condition=spec.trigger, objective=spec.objective, **review)
            title = "确认开启持仓停牌提醒"
            attention_id, suppressed, created = service._insert_attention(
                db, bot, work_id=None, run_id=None, kind="responsibility", title=title,
                request_id=request.request_id,
                question="同意后，新生效且在同一交易时段核实的持仓停牌会在对话提醒。已开启的通知渠道会收到简讯。",
                dedupe_key=f"suspension-permission:{responsibility_id}:{row['revision']}:{bot['revision']}", choices=[],
                payload_dict=proposal.model_dump(mode="json"), responsibility_id=responsibility_id,
                expires_at=(at + timedelta(days=REPLAY_DAYS)).isoformat(),
            )
            if created:
                service._publish(db, bot, f"suspension-permission:{attention_id}", "assistant", title, attention_id=attention_id)
            result = {"state": "suppressed" if suppressed else "awaiting_approval", "attention_id": attention_id}
        service._remember(db, request.request_id, command, result)
    service.flush_outbox()
    return result


def approve(service, db, bot, attention_id, payload):
    proposal = SuspensionAlertApproval.model_validate(payload)
    row, spec, scope = _rule(service, db, bot, proposal.responsibility_id, proposal.responsibility_revision)
    service._revision(bot, proposal.bot_revision)
    if spec.trigger != proposal.condition:
        raise BotError("suspension_alert_scope_changed", "停牌观察范围已变化，请重新查看回放")
    at = datetime.fromisoformat(now())
    _review_for_approval(service, db, bot, row, spec, scope, at)
    revision = row["revision"] + 1
    db.execute("UPDATE bot_responsibilities SET revision=? WHERE id=?", (revision, row["id"]))
    db.execute("INSERT INTO bot_suspension_alert_grants VALUES(?,?,?,?)", (row["id"], revision, attention_id, at.isoformat()))
    service._event(db, bot["id"], "suspension_alert_granted", f"grant:{attention_id}",
                   {"responsibility_id": row["id"], "attention_id": attention_id, "revision": revision}, state="consumed")
    return {"responsibility_id": row["id"], "suspension_alerts": "enabled", "revision": revision}


def _session_end(at):
    local = at.astimezone(SHANGHAI)
    if _market_phase(local) != "trading":
        return None
    end = BREAK if local.time() < RESUME else CLOSE
    return datetime.combine(local.date(), end, SHANGHAI)


def _suppressed(service, responsibility_id, symbol, message_id):
    return service.decisions.match_suppression(attention_kind="suspension_alert", dedupe_key=message_id,
                                               symbol=symbol, responsibility_id=responsibility_id) is not None


def plan(service, db, row, symbol, notice, at):
    """Decide whether a newly observed episode can enter the publication queue."""
    current = grant(db, row["responsibility_id"], row["revision"])
    if current is None:
        return "would_notify", {}, None
    authority = {"approval_id": current["attention_id"]}
    start = datetime.fromisoformat(notice["starts_at"])
    if start <= datetime.fromisoformat(current["granted_at"]):
        return "suspension_alert_before_grant", authority, None
    end = _session_end(at)
    if end is None or _session_end(start) != end or at - datetime.fromisoformat(row["next_due_at"]) > timedelta(minutes=15):
        return "suspension_alert_outside_session", authority, None
    expires = min(end, at + timedelta(minutes=2), datetime.fromisoformat(notice["ends_at"]) if notice["ends_at"] else end)
    if expires <= at:
        return "suspension_alert_expired", authority, None
    message_id = "suspension-alert:" + digest([row["bot_id"], symbol, start.astimezone(timezone.utc).isoformat()])
    if _suppressed(service, row["responsibility_id"], symbol, message_id):
        return "suspension_alert_suppressed", authority, None
    details = {**authority, "alert_expires_at": expires.astimezone(timezone.utc).isoformat()}
    return "suspension_alert_queued", details, message_id


def enqueue(db, event_id, bot_id, details, message_id):
    db.execute("INSERT OR IGNORE INTO bot_suspension_alerts(event_id,bot_id,approval_id,message_id,expires_at) VALUES(?,?,?,?,?)",
               (event_id, bot_id, details["approval_id"], message_id, details["alert_expires_at"]))


def _load(db, event_id):
    return db.execute(
        "SELECT a.*,d.responsibility_id,d.responsibility_revision,e.payload,r.spec,r.state AS duty_state,r.revision,"
        "o.scope,o.checkpoint FROM bot_suspension_alerts a JOIN bot_event_dispositions d ON d.event_id=a.event_id "
        "JOIN bot_events e ON e.id=a.event_id JOIN bot_responsibilities r ON r.id=d.responsibility_id "
        "JOIN bot_suspension_observers o ON o.responsibility_id=r.id WHERE a.event_id=?", (event_id,),
    ).fetchone()


def _delivery_authorization(service, row, bot, ledger, at) -> tuple[str, datetime | None]:
    expires = datetime.fromisoformat(row["expires_at"])
    if at >= expires or _session_end(at) is None:
        return "expired", None
    if not _permitted(bot) or row["duty_state"] != "active" or row["revision"] != row["responsibility_revision"]:
        return "revoked", None
    evidence = json.loads(row["payload"])
    symbol = evidence["symbol"]
    if _suppressed(service, row["responsibility_id"], symbol, row["message_id"]):
        return "suppressed", None
    spec = ResponsibilitySpec.model_validate_json(row["spec"])
    holdings, reason = _held(service, ledger, spec.trigger, json.loads(row["scope"]))
    if reason or symbol not in holdings:
        return "out_of_scope", None
    checkpoint = json.loads(row["checkpoint"])
    snapshot = checkpoint.get("symbols", {}).get(symbol, {})
    if (checkpoint.get("scope") != "holding" or not snapshot or snapshot["signature"][0] != "in_effect"
            or snapshot["signature"][2] != evidence["suspension"]["starts_at"]):
        return "unconfirmed", None
    current_end = snapshot["signature"][3]
    if current_end:
        expires = min(expires, datetime.fromisoformat(current_end))
    if at >= expires:
        return "expired", None
    return "valid", expires


def _close(db, row, state, published_at=None):
    db.execute("UPDATE bot_suspension_alerts SET state=?,published_at=?,next_at=NULL WHERE event_id=?",
               (state, published_at, row["event_id"]))
    db.execute("UPDATE bot_event_dispositions SET outcome=?,notified_at=? WHERE event_id=?",
               (f"suspension_alert_{state}", published_at, row["event_id"]))


def _publish(service, db, row, bot, ledger, at):
    session = service.sessions.get(bot["main_session_id"])
    previous = next((msg for msg in session.messages if msg.message_id == row["message_id"]), None) if session else None
    if previous is not None:
        own = (previous.metadata or {}).get("suspension_alert_event") == row["event_id"]
        if own:
            service._publish(db, bot, row["message_id"], "assistant", previous.content,
                             observation_event_id=row["event_id"], suspension_alert_event=row["event_id"])
            db.execute("UPDATE bot_outbox SET state='delivered',created_at=? WHERE id=?", (previous.timestamp.isoformat(), row["message_id"]))
            service._event(db, bot["id"], "message_published", f"published:{row['message_id']}",
                           {"message_id": row["message_id"]}, state="consumed", created_at=previous.timestamp.isoformat())
        _close(db, row, "published" if own else "merged", previous.timestamp.isoformat() if own else None)
        return
    state, _ = _delivery_authorization(service, row, bot, ledger, at)
    if state != "valid":
        _close(db, row, state)
        return
    evidence = json.loads(row["payload"])
    source = evidence["source"]
    since = datetime.fromisoformat(evidence["suspension"]["starts_at"]).astimezone(SHANGHAI).strftime("%m-%d %H:%M")
    text = f"{evidence['symbol']} 持仓股停牌。{source}记录自 {since}（上海）生效。可在观察回放查看依据。"
    service._publish(db, bot, row["message_id"], "assistant", text,
                     observation_event_id=row["event_id"], suspension_alert_event=row["event_id"])
    outbox = db.execute("SELECT * FROM bot_outbox WHERE id=?", (row["message_id"],)).fetchone()
    service._materialize_publication(outbox, json.loads(outbox["payload"]))
    db.execute("UPDATE bot_outbox SET state='delivered',attempt=attempt+1 WHERE id=?", (row["message_id"],))
    service._event(db, bot["id"], "message_published", f"published:{row['message_id']}",
                   {"message_id": row["message_id"]}, state="consumed")
    _close(db, row, "published", outbox["created_at"])


def _stage_channels(service, event_id, ledger):
    """Stage the private notification after the conversation receipt commits."""
    with portfolio_transaction(ledger), service.connect(write=True) as db:
        row = _load(db, event_id)
        if not row or row["state"] != "published" or row["notifications_done"]:
            return
        bot = service._bot(db, row["bot_id"])
        at = datetime.fromisoformat(now())
        _, cutoff = _delivery_authorization(service, row, bot, ledger, at)
        if cutoff is None:
            db.execute("UPDATE bot_suspension_alerts SET notifications_done=1 WHERE event_id=?", (event_id,))
            return
        session = service.sessions.get(bot["main_session_id"])
        message = next((msg for msg in session.messages if msg.message_id == row["message_id"]), None) if session else None
        if message is None:
            raise OSError("suspension alert conversation receipt temporarily unavailable")
        JsonNotificationStore(service.data_dir / "notifications.jsonl").append(
            Notification(channel=f"bot:{bot['id']}", title=bot["spec"]["name"], message=message.content, severity="info"),
            event_id=EVENT_PREFIX + event_id, once=True, created_at=datetime.fromisoformat(row["published_at"]),
        )
        db.execute("UPDATE bot_suspension_alerts SET notifications_done=1 WHERE event_id=?", (event_id,))
    if deadline(service, event_id) is not None:
        service._notify_external_im_reminder()


def flush(service):
    ledger = service.data_dir / "paper_trades.jsonl"
    stamp = now()
    with service.connect() as db:
        pending = db.execute("SELECT a.event_id FROM bot_suspension_alerts a JOIN bots b ON b.id=a.bot_id "
                             "WHERE b.owner_id=? AND (a.state='queued' OR (a.state='published' AND a.notifications_done=0)) "
                             "AND (a.next_at IS NULL OR a.next_at<=? OR a.expires_at<=?) ORDER BY a.rowid LIMIT 30",
                             (service.owner_id, stamp, stamp)).fetchall()
    for item in pending:
        event_id = item["event_id"]
        try:
            with portfolio_transaction(ledger), service.connect(write=True) as db:
                row = _load(db, event_id)
                if row and row["state"] == "queued":
                    _publish(service, db, row, service._bot(db, row["bot_id"]), ledger, datetime.fromisoformat(now()))
            _stage_channels(service, event_id, ledger)
        except (OSError, ValueError, KeyError, TypeError):
            retry = datetime.fromisoformat(now()) + timedelta(seconds=15)
            with service.connect(write=True) as db:
                db.execute("UPDATE bot_suspension_alerts SET next_at=? WHERE event_id=?", (retry.isoformat(), event_id))


def deadline(service, event_id):
    ledger = service.data_dir / "paper_trades.jsonl"
    try:
        with portfolio_transaction(ledger), service.connect() as db:
            row = _load(db, event_id)
            if row and row["state"] == "published":
                at = datetime.fromisoformat(now())
                _, cutoff = _delivery_authorization(service, row, service._bot(db, row["bot_id"]), ledger, at)
                return cutoff.timestamp() if cutoff is not None else None
    except (OSError, ValueError, KeyError, TypeError, BotError):
        pass
    return None


def target(service, event_id):
    with service.connect() as db:
        row = db.execute("SELECT a.bot_id FROM bot_suspension_alerts a JOIN bots b ON b.id=a.bot_id "
                         "WHERE a.event_id=? AND a.state='published' AND b.owner_id=?", (event_id, service.owner_id)).fetchone()
        if row is None:
            raise BotError("not_found", "找不到这条停牌提醒", 404)
        return {"bot_id": row["bot_id"], "observation_event_id": event_id}
