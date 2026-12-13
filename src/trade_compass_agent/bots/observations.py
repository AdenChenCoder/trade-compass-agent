"""Deterministic price monitoring and the shared observation replay."""
from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from itertools import groupby
from pathlib import Path
from zoneinfo import ZoneInfo

from trade_compass_agent.bots.models import PriceAlertApproval, PriceAlertChange, PriceTrigger, ResponsibilitySpec
from trade_compass_agent.bots.store import BotError
from trade_compass_agent.config import load_app_config
from trade_compass_agent.ops.trading_calendar import is_trading_day, next_trading_day
from trade_compass_agent.ops.watch_plans import WatchCondition, evaluate_condition
from trade_compass_agent.portfolio.market_rules import security_quantity_unit
from trade_compass_agent.portfolio.trading_policy import TradeRejected
from trade_compass_agent.runtime.market_stack import MarketStack
from trade_compass_agent.runtime.tools.portfolio import read_verified_minute_bar

SHANGHAI = ZoneInfo("Asia/Shanghai")
OPEN, BREAK, RESUME, CLOSE = time(9, 30), time(11, 30), time(13), time(15)
REPLAY_DAYS = 7
PAGE_SIZE = 50
MISSED_CHECK_DELAY = timedelta(minutes=15)

_ACTIVE = """
FROM bot_price_observers o
JOIN bot_responsibilities r ON r.id=o.responsibility_id
JOIN bots b ON b.id=r.bot_id
WHERE r.state='active' AND b.lifecycle='active' AND b.owner_id=?
AND COALESCE(json_extract(b.spec,'$.autonomy_enabled'),1)=1
AND COALESCE(json_extract(b.spec,'$.capabilities.market_data'),1)=1
"""


def _market_phase(local: datetime) -> str:
    if not is_trading_day(local.date()):
        return "holiday_closed"
    clock = local.time()
    if clock < OPEN:
        return "pre_open"
    if clock > CLOSE:
        return "post_close"
    if BREAK < clock < RESUME:
        return "midday_break"
    return "trading"


def _next_check(local: datetime, phase: str) -> str:
    if phase == "trading":
        candidate = local.replace(second=0, microsecond=0) + timedelta(minutes=1)
        return candidate.astimezone(timezone.utc).isoformat()
    day = local.date() if phase in {"pre_open", "midday_break"} else next_trading_day(local.date())
    clock = RESUME if phase == "midday_break" else OPEN
    return datetime.combine(day, clock, SHANGHAI).astimezone(timezone.utc).isoformat()


def trading_windows(day: date) -> tuple[tuple[datetime, datetime], ...]:
    if not is_trading_day(day):
        return ()
    return tuple((datetime.combine(day, first, SHANGHAI), datetime.combine(day, last, SHANGHAI))
                 for first, last in ((OPEN, BREAK), (RESUME, CLOSE)))


def _missed_interval(start: datetime, end: datetime) -> dict[str, str] | None:
    if end - start <= MISSED_CHECK_DELAY:
        return None
    local = start.astimezone(SHANGHAI)
    phase = _market_phase(local)
    first = start if phase == "trading" else datetime.fromisoformat(_next_check(local, phase))
    if end - first > MISSED_CHECK_DELAY:
        return {"starts_at": first.astimezone(timezone.utc).isoformat(), "ends_at": end.astimezone(timezone.utc).isoformat()}
    return None


def missed_observation_intervals(db, row, at: datetime, *, portfolio_required: bool = False) -> list[dict[str, str]]:
    """Keep only overdue periods when this observation was authorized to run."""
    scheduled = datetime.fromisoformat(row["next_due_at"])
    if at - scheduled <= MISSED_CHECK_DELAY:
        return []
    start, end = scheduled.isoformat(), at.isoformat()
    bot_id = row["bot_id"]
    revisions = db.execute(
        "SELECT created_at,snapshot FROM bot_revisions WHERE bot_id=? AND created_at<=? "
        "AND (created_at>? OR revision=(SELECT revision FROM bot_revisions WHERE bot_id=? AND created_at<=? "
        "ORDER BY created_at DESC,revision DESC LIMIT 1)) ORDER BY created_at,revision",
        (bot_id, end, start, bot_id, start),
    )
    periods = []
    enabled_since = None
    for revision in revisions:
        snap = json.loads(revision["snapshot"])
        spec = snap["spec"]
        capabilities = spec.get("capabilities", {})
        enabled = (snap.get("lifecycle") == "active" and spec.get("autonomy_enabled")
                   and capabilities.get("market_data") and (not portfolio_required or capabilities.get("portfolio_readonly")))
        changed = datetime.fromisoformat(revision["created_at"])
        if enabled and enabled_since is None:
            enabled_since = max(scheduled, changed)
        elif not enabled and enabled_since is not None:
            if interval := _missed_interval(enabled_since, changed):
                periods.append(interval)
            enabled_since = None
    if enabled_since is not None and (interval := _missed_interval(enabled_since, at)):
        periods.append(interval)
    return periods


def _grant(db, responsibility_id, revision):
    return db.execute(
        "SELECT attention_id,granted_at FROM bot_price_alert_grants WHERE responsibility_id=? AND responsibility_revision=?",
        (responsibility_id, revision),
    ).fetchone()


def price_observed_after_approval(evidence, observed_at, granted_at):
    wake_at, quote_at = evidence.get("actual_wake_at"), evidence.get("price_as_of")
    source = evidence.get("source")
    if not (wake_at and observed_at and quote_at and source) or source == "cache":
        return False
    quote_start = datetime.fromisoformat(quote_at)
    if source in {"akshare", "sina", "tencent"}:
        # These one-minute bars are labelled by their end, including bars still forming.
        quote_start -= timedelta(minutes=1)
    earliest = min(datetime.fromisoformat(wake_at), datetime.fromisoformat(observed_at), quote_start)
    return earliest > datetime.fromisoformat(granted_at)


def _observing(bot):
    spec = bot["spec"]
    return bot["lifecycle"] == "active" and spec["autonomy_enabled"] and spec["capabilities"]["market_data"]


def _review(db, row, at):
    start = (at - timedelta(days=REPLAY_DAYS)).isoformat()
    end = at.isoformat()
    valid, hits = db.execute(
        "SELECT COUNT(*),COALESCE(SUM(outcome IN ('would_notify','alert_queued','risk_alert_expired','risk_alert_withdrawn') "
        "OR outcome GLOB 'suspension_alert_*'),0) "
        "FROM bot_event_dispositions WHERE responsibility_id=? AND observed_at BETWEEN ? AND ?",
        (row["id"], start, end),
    ).fetchone()
    eligible = datetime.fromisoformat(row["created_at"]) + timedelta(days=REPLAY_DAYS)
    return {"window_start": start, "window_end": end, "valid_records": valid, "hits": hits}, eligible


def _alertable(service, db, bot, responsibility_id, revision):
    row = service._owned(db, "bot_responsibilities", bot["id"], responsibility_id)
    service._revision(row, revision)
    spec = ResponsibilitySpec.model_validate_json(row["spec"])
    if row["state"] != "active" or not isinstance(spec.trigger, PriceTrigger):
        raise BotError("inactive_price_observation", "只有有效的价格观察可以管理提醒")
    return row, spec


def change_alerts(service, bot_id, responsibility_id, request: PriceAlertChange):
    at = datetime.now(timezone.utc)
    command = {"op": "price_alerts", "bot": bot_id, "responsibility_id": responsibility_id, **request.model_dump(mode="json")}
    with service.connect(write=True) as db:
        bot = service._bot(db, bot_id)
        previous = service._command(db, request.request_id, command)
        if previous is not None:
            return previous
        row, spec = _alertable(service, db, bot, responsibility_id, request.expected_revision)
        grant = _grant(db, responsibility_id, row["revision"])
        if request.action == "revoke":
            if grant is None:
                raise BotError("alerts_not_enabled", "这项观察尚未开启提醒")
            revision = row["revision"] + 1
            db.execute("UPDATE bot_responsibilities SET revision=? WHERE id=?", (revision, responsibility_id))
            service._event(db, bot_id, "price_alert_revoked", request.request_id, {
                "responsibility_id": responsibility_id, "approval_id": grant["attention_id"], "revision": revision,
            }, state="consumed")
            return service._remember(db, request.request_id, command, {"state": "observing", "revision": revision})

        review, eligible = _review(db, row, at)
        if grant is not None or not _observing(bot):
            raise BotError("alerts_unavailable", "请检查主动跟进和行情权限，以及当前提醒状态")
        if at < eligible or not review["valid_records"]:
            raise BotError("observation_review_required", "需要观察满七天，并有可回放的有效行情记录")
        proposal = PriceAlertApproval(
            responsibility_id=responsibility_id, responsibility_revision=row["revision"], bot_revision=bot["revision"],
            condition=spec.trigger, objective=spec.objective, **review,
        )
        title = "确认开启价格提醒"
        attention_id, suppressed, created = service._insert_attention(
            db, bot, work_id=None, run_id=None, kind="responsibility",
            request_id=request.request_id,
            dedupe_key=f"price-alert:{responsibility_id}:{row['revision']}:{bot['revision']}", title=title,
            question="同意后，新的价格命中将在这个对话里提醒。", choices=[],
            payload_dict=proposal.model_dump(mode="json"), symbol=spec.trigger.symbol, responsibility_id=responsibility_id,
            expires_at=(at + timedelta(days=REPLAY_DAYS)).isoformat(),
        )
        if created:
            service._publish(db, bot, f"price-permission:{attention_id}", "assistant", title, attention_id=attention_id)
        result = {"state": "suppressed" if suppressed else "awaiting_approval", "attention_id": attention_id}
        service._remember(db, request.request_id, command, result)
    service.flush_outbox()
    return result


def approve_alerts(service, db, bot, attention_id, payload):
    proposal = PriceAlertApproval.model_validate(payload)
    row, spec = _alertable(service, db, bot, proposal.responsibility_id, proposal.responsibility_revision)
    service._revision(bot, proposal.bot_revision)
    at = datetime.now(timezone.utc)
    review, eligible = _review(db, row, at)
    if not _observing(bot) or spec.trigger != proposal.condition or spec.objective != proposal.objective:
        raise BotError("alerts_scope_changed", "观察条件或权限已有变化，请重新查看回放")
    if at < eligible or not review["valid_records"]:
        raise BotError("observation_review_required", "请查看近期的有效观察后再开启提醒")
    revision = row["revision"] + 1
    db.execute("UPDATE bot_responsibilities SET revision=? WHERE id=?", (revision, row["id"]))
    db.execute("INSERT INTO bot_price_alert_grants VALUES(?,?,?,?)", (row["id"], revision, attention_id, at.isoformat()))
    service._event(db, bot["id"], "price_alert_granted", f"grant:{attention_id}", {
        "responsibility_id": row["id"], "approval_id": attention_id, "revision": revision,
    }, state="consumed")
    return {"responsibility_id": row["id"], "price_alerts": "enabled", "revision": revision}


def maintain_price_observers(service, *, config=None) -> None:
    at = datetime.now(timezone.utc)
    stamp = at.astimezone(timezone.utc).isoformat()
    with service.connect() as db:
        rows = db.execute(
            "SELECT o.*,r.bot_id,r.spec,r.revision,b.revision AS bot_revision " + _ACTIVE
            + "AND o.next_due_at<=? ORDER BY o.next_due_at,o.responsibility_id LIMIT 10",
            (service.owner_id, stamp),
        ).fetchall()
    if not rows:
        return

    local = at.astimezone(SHANGHAI)
    phase = _market_phase(local)
    next_due = _next_check(local, phase)
    bars, checked_at, gaps = {}, {}, {}
    stack = None
    if phase == "trading":
        try:
            cfg = config or load_app_config()
            if Path(cfg.data_dir).resolve() != service.data_dir.resolve():
                cfg = replace(cfg, data_dir=service.data_dir, memory_dir=service.memory_dir)
            stack = MarketStack.from_config(cfg)
        except Exception:
            # Provider details can include account identifiers or credentials.
            pass

    for row in rows:
        spec = ResponsibilitySpec.model_validate_json(row["spec"])
        rule = spec.trigger
        symbol = rule.symbol
        if phase == "trading" and symbol not in bars and symbol not in gaps:
            try:
                bars[symbol] = read_verified_minute_bar(
                    stack, symbol, market_now=lambda: datetime.now(SHANGHAI).replace(tzinfo=None),
                ) if stack else None
                if bars[symbol] is not None:
                    checked_at[symbol] = datetime.now(timezone.utc).isoformat()
            except TradeRejected as error:
                gaps[symbol] = error.payload["code"]
            except Exception:
                gaps[symbol] = "quote_unavailable"
        bar = bars.get(symbol)
        evidence = {
            "mode": "observe", "objective": spec.objective, "condition": rule.model_dump(mode="json"),
            "market_phase": phase, "scheduled_for": row["next_due_at"], "actual_wake_at": stamp,
        }
        match = None
        if phase != "trading":
            state = f"closed:{phase}"
            outcome = "market_closed"
            # Preserve the daily reason a rule was idle, even across consecutive holidays.
            evidence["market_date"] = local.date().isoformat()
            state += f":{evidence['market_date']}"
        elif bar is None:
            evidence["reason"] = gaps.get(symbol, "quote_unavailable")
            state = f"gap:{evidence['reason']}"
            outcome = "observation_gap"
        else:
            result = evaluate_condition(WatchCondition(rule.comparison, rule.threshold), [bar])
            match = int(result.matched)
            state = "matched" if match else "not_matched"
            outcome = "would_notify" if match and row["last_match"] != 1 else "still_matched" if match else "not_matched"
            quoted_at = bar.timestamp if bar.timestamp.tzinfo else bar.timestamp.replace(tzinfo=SHANGHAI)
            evidence.update(price=result.actual, price_as_of=quoted_at.isoformat(), source=bar.source, adjusted=bool(bar.adjusted))

        with service.connect(write=True) as db:
            current = db.execute(
                "SELECT 1 " + _ACTIVE + "AND r.id=? AND o.next_due_at=? AND r.revision=? AND b.revision=?",
                (service.owner_id, row["responsibility_id"], row["next_due_at"], row["revision"], row["bot_revision"]),
            ).fetchone()
            if current is None:
                continue
            intervals = missed_observation_intervals(db, row, at)
            if intervals:
                _record(service, db, row, "observation_gap", {**evidence,
                        "reason": "missed_check", "gap_intervals": intervals,
                        "price": None, "price_as_of": None, "source": None})
            if state != row["last_state"] or intervals:
                _record(service, db, row, outcome, evidence, observed_at=checked_at.get(symbol))
            db.execute(
                "UPDATE bot_price_observers SET next_due_at=?,last_match=COALESCE(?,last_match),last_state=? WHERE responsibility_id=?",
                (next_due, match, state, row["responsibility_id"]),
            )


def _record(service, db, row, outcome, evidence, *, observed_at: str | None = None) -> None:
    from trade_compass_agent.bots.price_analysis import enqueue

    crossed = outcome == "would_notify"
    grant = _grant(db, row["responsibility_id"], row["revision"]) if crossed else None
    if grant and not price_observed_after_approval(evidence, observed_at, grant["granted_at"]):
        grant = None
    if grant:
        outcome = "alert_queued"
        evidence = {**evidence, "mode": "alert", "approval_id": grant["attention_id"]}
    key = f"price-observer:{row['responsibility_id']}:{row['next_due_at']}:{evidence.get('reason', outcome)}"
    event_id = record_observation(service, db, row, "price_observation", key, outcome, evidence, observed_at=observed_at)
    if crossed:
        enqueue(service, db, row, event_id, evidence, observed_at)
    if grant:
        rule = evidence["condition"]
        operator = "≥" if rule["comparison"] == "price_above" else "≤"
        quoted_at = datetime.fromisoformat(evidence["price_as_of"]).astimezone(SHANGHAI).strftime("%m-%d %H:%M")
        content = (
            f"{rule['symbol']} 的分钟行情为 ¥{evidence['price']}，满足 {operator} ¥{rule['threshold']} 的观察条件。"
            f"行情时间为 {quoted_at}（上海）。"
        )
        service._publish(db, service._bot(db, row["bot_id"]), f"price-alert:{event_id}", "assistant", content,
                         observation_event_id=event_id, approval_id=grant["attention_id"])


def settle_unauthorized_price_alert(service, row, payload):
    """Keep a legacy queued quote in replay when approval did not cover it."""
    event_id = payload.get("observation_event_id")
    if not event_id or row["id"] != f"price-alert:{event_id}":
        return False
    with service.connect(write=True) as db:
        source = db.execute(
            "SELECT e.payload,d.observed_at,g.granted_at FROM bot_events e "
            "JOIN bot_event_dispositions d ON d.event_id=e.id "
            "JOIN bot_price_alert_grants g ON g.responsibility_id=d.responsibility_id "
            "AND g.responsibility_revision=d.responsibility_revision AND g.attention_id=? "
            "WHERE e.id=? AND e.bot_id=? AND e.kind='price_observation'",
            (payload.get("approval_id"), event_id, row["bot_id"]),
        ).fetchone()
        if source:
            evidence = json.loads(source["payload"])
            if (evidence.get("approval_id") == payload["approval_id"]
                    and price_observed_after_approval(evidence, source["observed_at"], source["granted_at"])):
                return False
        session = service.sessions.get(row["session_id"])
        if session and any(message.message_id == row["id"] for message in session.messages):
            return False
        db.execute("UPDATE bot_event_dispositions SET outcome='would_notify' WHERE event_id=? AND outcome='alert_queued' "
                   "AND notified_at IS NULL AND EXISTS(SELECT 1 FROM bot_events WHERE id=? AND bot_id=? AND kind='price_observation')",
                   (event_id, event_id, row["bot_id"]))
        db.execute("UPDATE bot_outbox SET state='delivered',attempt=attempt+1,next_retry_at=NULL WHERE id=?", (row["id"],))
    return True


def record_observation(service, db, row, kind, key, outcome, evidence, *, observed_at):
    event_id = service._event(db, row["bot_id"], "observation_gap" if outcome == "observation_gap" else kind,
                             key, evidence, state="consumed", created_at=evidence["actual_wake_at"])
    db.execute(
        "INSERT OR IGNORE INTO bot_event_dispositions(event_id,responsibility_id,responsibility_revision,outcome,observed_at) VALUES(?,?,?,?,?)",
        (event_id, row["responsibility_id"], row["revision"], outcome, observed_at),
    )
    return event_id


def _rules(db, bot, at):
    from trade_compass_agent.bots.price_analysis import rule_status

    rows = db.execute(
        "SELECT r.* FROM bot_responsibilities r JOIN bot_price_observers o ON o.responsibility_id=r.id "
        "WHERE r.bot_id=? AND r.state='active' ORDER BY r.created_at DESC,r.id",
        (bot["id"],),
    ).fetchall()
    rules = []
    for row in rows:
        spec = ResponsibilitySpec.model_validate_json(row["spec"])
        stats, eligible = _review(db, row, at)
        grant = _grant(db, row["id"], row["revision"])
        rules.append({
            "id": row["id"], "revision": row["revision"], "objective": spec.objective,
            "condition": spec.trigger.model_dump(mode="json"), "alerts_enabled": grant is not None,
            "monitoring": _observing(bot), "eligible_at": eligible.isoformat(), "period_elapsed": at >= eligible,
            "valid_records": stats["valid_records"], "hits": stats["hits"],
            "analysis": rule_status(db, row, bot, stats, at >= eligible),
        })
    return rules


def _holding_announcement_rules(db, bot, at, monitoring):
    from trade_compass_agent.bots.announcement_alerts import rule_status
    from trade_compass_agent.data.announcements import SOURCE

    # Read scope and source results together, starting from current memberships.
    # Rest days and missed wakes leave the last source result intact.
    rows = db.execute("""
        WITH members AS (
            SELECT r.id,r.bot_id,r.revision,r.spec,r.created_at,s.state,o.symbol,o.cursor,o.entered_at,
                   p.responsibility_id IS NOT NULL AS review_documents
            FROM bot_holding_announcement_scopes s
            JOIN bot_responsibilities r ON r.id=s.responsibility_id
            LEFT JOIN bot_holding_announcement_symbols o ON o.responsibility_id=r.id
            LEFT JOIN bot_holding_announcement_permissions p ON p.responsibility_id=r.id AND p.responsibility_revision=r.revision
            WHERE r.bot_id=? AND r.state='active'
        ), source_results AS (
            SELECT m.id,m.symbol,d.outcome,json_extract(e.payload,'$.reason') AS reason,
                   ROW_NUMBER() OVER (PARTITION BY m.id,m.symbol ORDER BY e.seq DESC) AS rank
            FROM members m
            CROSS JOIN bot_event_dispositions d ON d.responsibility_id=m.id
            CROSS JOIN bot_events e ON e.id=d.event_id AND e.bot_id=m.bot_id AND e.created_at>=m.entered_at
                AND json_extract(e.payload,'$.symbol')=m.symbol
            WHERE m.state='holding'
                AND (d.outcome IN ('announcement_baseline','announcement_unchanged','announcement_added','announcement_routine_only')
                    OR (d.outcome='observation_gap' AND json_extract(e.payload,'$.reason')<>'missed_announcement_check'))
        )
        SELECT m.*,s.outcome,s.reason FROM members m
        LEFT JOIN source_results s ON s.id=m.id AND s.symbol=m.symbol AND s.rank=1
        ORDER BY m.created_at DESC,m.id,m.symbol
        """, (bot["id"],))
    rules = []
    for _, group in groupby(rows, key=lambda row: row["id"]):
        scope = list(group)
        row = scope[0]
        spec = ResponsibilitySpec.model_validate_json(row["spec"])
        spec.trigger.review_documents = bool(row["review_documents"])
        state = row["state"] or "pending"
        memberships = [member for member in scope if member["symbol"] is not None]
        covered = sum(member["cursor"] is not None for member in memberships)
        rule = {
            "id": row["id"], "revision": row["revision"], "objective": spec.objective,
            "condition": spec.trigger.model_dump(mode="json"),
            "monitoring": monitoring and bot["spec"]["capabilities"]["portfolio_readonly"],
            "baseline_established": 0 < len(memberships) == covered,
            "holding_scope": {"state": state, "symbols": len(memberships), "covered": covered},
            "review_enabled": spec.trigger.review_documents and monitoring and all(
                bot["spec"]["capabilities"][key] for key in ("portfolio_readonly", "pdf_filing_evidence")
            ),
            "alerts": rule_status(db, bot, row, at) if spec.trigger.review_documents else None,
        }
        if state == "holding":
            stocks = []
            for member in memberships:
                stock = {"symbol": member["symbol"]}
                if member["outcome"] == "observation_gap":
                    stock.update(state="unconfirmed", reason=member["reason"])
                elif member["outcome"]:
                    stock["state"] = "checked"
                else:
                    stock["state"] = "unknown" if member["cursor"] is not None else "pending"
                stocks.append(stock)
            rule["source_coverage"] = {"source": SOURCE, "stocks": stocks}
        rules.append(rule)
    return rules


def _announcement_rules(db, bot, at):
    rows = db.execute(
        "SELECT r.*,o.cursor FROM bot_responsibilities r JOIN bot_announcement_observers o ON o.responsibility_id=r.id "
        "WHERE r.bot_id=? AND r.state='active' ORDER BY r.created_at DESC,r.id", (bot["id"],),
    ).fetchall()
    monitoring = (bot["lifecycle"] == "active" and bot["spec"]["autonomy_enabled"]
                  and bot["spec"]["capabilities"]["web_research"])
    rules = []
    for row in rows:
        spec = ResponsibilitySpec.model_validate_json(row["spec"])
        rules.append({
            "id": row["id"], "revision": row["revision"], "objective": spec.objective,
            "condition": spec.trigger.model_dump(mode="json"),
            "monitoring": monitoring, "baseline_established": row["cursor"] is not None,
        })
    rules.extend(_holding_announcement_rules(db, bot, at, monitoring))
    return rules


def _announcement_titles(db, bot_id, records):
    items = [item for record in records for item in record["evidence"].get("announcements", [])]
    if not items:
        return
    names = dict(db.execute(
        "SELECT id,name FROM bot_sources WHERE bot_id=? AND id IN (SELECT value FROM json_each(?))",
        (bot_id, json.dumps([item["source_id"] for item in items])),
    ).fetchall())
    for item in items:
        item["title"] = names.get(item["source_id"])


def _signal_rules(db, bot):
    spec = bot["spec"]
    monitoring = _observing(bot) and spec["capabilities"]["signal_evaluations"]
    records = db.execute(
        "SELECT r.* FROM bot_signal_observers o JOIN bot_responsibilities r ON r.id=o.responsibility_id "
        "WHERE r.bot_id=? AND r.state='active' ORDER BY r.created_at DESC,r.id", (bot["id"],),
    )
    rules = []
    for row in records:
        rule = json.loads(row["spec"])
        rules.append({"id": row["id"], "revision": row["revision"], "monitoring": monitoring,
                      "objective": rule["objective"], "condition": rule["trigger"]})
    return rules


def _work_routes(db, bot_id, records):
    event_ids = {
        record["event_id"]: {record["event_id"], *(item["event_id"] for item in record["evidence"].get("announcements", []))}
        for record in records
    }
    if not event_ids:
        return
    routes = db.execute(
        "SELECT l.event_id,x.id AS batch_id,x.state AS batch_state,x.ready_at,x.analyzed_at,x.result_run_id,"
        "w.id AS work_id,w.title AS work_title,w.state AS work_state,r.id AS subscription_id "
        "FROM bot_work_event_links l JOIN bot_work_event_batches x ON x.id=l.batch_id "
        "JOIN bot_work_items w ON w.id=x.work_id JOIN bot_responsibilities r ON r.id=x.responsibility_id "
        "WHERE w.bot_id=? AND l.event_id IN (SELECT value FROM json_each(?)) ORDER BY x.ready_at,x.id,l.event_id",
        (bot_id, json.dumps(sorted(set().union(*event_ids.values())))),
    ).fetchall()
    for record in records:
        resolved = {}
        for route in routes:
            if route["event_id"] not in event_ids[record["event_id"]]:
                continue
            key = route["batch_id"]
            if key not in resolved:
                resolved[key] = {**dict(route), "event_ids": []}
                resolved[key].pop("event_id")
            resolved[key]["event_ids"].append(route["event_id"])
        if resolved:
            record["work_routes"] = list(resolved.values())


def format_records(db, bot_id, rows):
    from trade_compass_agent.bots.announcement_review import attach_replay
    from trade_compass_agent.bots.price_analysis import attach_replay as attach_price_analysis

    records = []
    for row in rows:
        record = dict(row)
        record["evidence"] = json.loads(record.pop("payload"))
        marks = record["evidence"].get("marks")
        if isinstance(marks, list):
            for mark in marks:
                if isinstance(mark, dict) and isinstance(mark.get("symbol"), str):
                    mark["quantity_unit"] = security_quantity_unit(mark["symbol"])
        if record["outcome"] == "alert_queued" and record["notified_at"]:
            record["outcome"] = "alert_delivered"
        records.append(record)
    _announcement_titles(db, bot_id, records)
    _work_routes(db, bot_id, records)
    attach_replay(db, bot_id, records)
    if records:
        attach_price_analysis(db, bot_id, records)
    return records


RECORDS_SQL = (
    "SELECT e.id AS event_id,e.seq,e.kind,e.payload,d.responsibility_id,d.responsibility_revision,"
    "d.outcome,d.observed_at,d.analyzed_at,COALESCE(d.notified_at,published.created_at) AS notified_at "
    "FROM bot_event_dispositions d JOIN bot_events e ON e.id=d.event_id "
    "LEFT JOIN bot_events published ON d.outcome='alert_queued' AND published.bot_id=e.bot_id "
    "AND published.dedupe_key='published:price-alert:' || e.id WHERE "
)


def replay(service, bot_id: str, *, event_id: str | None = None, responsibility_id: str | None = None,
           before: int | None = None, db=None) -> dict:
    from trade_compass_agent.bots.risk_observations import rules as risk_rules
    from trade_compass_agent.bots.suspension_observations import rules as suspension_rules
    at = datetime.now(timezone.utc)
    since = (at - timedelta(days=REPLAY_DAYS)).isoformat()
    with (service.connect() if db is None else nullcontext(db)) as db:
        bot = service._bot(db, bot_id)
        rules = [*_rules(db, bot, at), *_announcement_rules(db, bot, at), *_signal_rules(db, bot), *risk_rules(db, bot, at),
                 *suspension_rules(db, bot, at)]
        filters, params = ["e.bot_id=?"], [bot_id]
        if responsibility_id is not None:
            service._owned(db, "bot_responsibilities", bot_id, responsibility_id)
            rules = [rule for rule in rules if rule["id"] == responsibility_id]
            filters.append("d.responsibility_id=?")
            params.append(responsibility_id)
        if event_id is not None:
            filters.append(
                "(e.id=? OR (e.kind='announcement_observation' AND EXISTS ("
                "SELECT 1 FROM json_each(e.payload,'$.announcements') a WHERE json_extract(a.value,'$.event_id')=?)))"
            )
            params.extend((event_id, event_id))
        else:
            filters.append("e.created_at>=?")
            params.append(since)
        if before is not None:
            filters.append("e.seq<?")
            params.append(before)
        rows = db.execute(
            RECORDS_SQL + " AND ".join(filters) + " ORDER BY e.seq DESC LIMIT ?",
            (*params, PAGE_SIZE + 1),
        ).fetchall()
        if event_id is not None and not rows:
            raise BotError("not_found", "找不到这条观察记录", 404)
        records = format_records(db, bot_id, rows[:PAGE_SIZE])
    return {"records": records, "window_days": REPLAY_DAYS, "rules": rules,
            "next_before": records[-1]["seq"] if len(rows) > PAGE_SIZE else None}
