"""Read-only causal queries over the Bot's recorded relationships."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import json

from trade_compass_agent.bots import cascades, observations
from trade_compass_agent.bots.market_assessment import KIND as MARKET_ASSESSMENT
from trade_compass_agent.bots.job_run_events import KIND as JOB_RUN_RECORDED
from trade_compass_agent.bots.orders import display_order_title
from trade_compass_agent.bots.paper_trade_events import KIND as PAPER_TRADE_RECORDED
from trade_compass_agent.bots.store import BotError, encode
from trade_compass_agent.bots.watch_plan_events import KIND as WATCH_PLAN_TRIGGERED
from trade_compass_agent.portfolio.market_rules import security_quantity_unit

_IN = "(SELECT value FROM json_each(?))"
# The day boundary is at a whole second. Remove fractions before SQLite's date
# conversion so a last microsecond before midnight cannot round into tomorrow.
_CREATED_SECOND = "julianday(substr(created_at,1,19) || CASE WHEN substr(created_at,-6,1) IN ('+','-') THEN substr(created_at,-6) ELSE '' END)"
_UNZONED_DATE = ("COALESCE(json_extract(payload,'$.watch_plan.local_date'),json_extract(payload,'$.paper_trade.local_date'),"
                 "json_extract(payload,'$.job_run.local_date'))")
_EVENT_FACTS = (
    "symbol", "responsibility_id", "responsibility_revision", "work_id", "work_revision", "source_id",
    "parent_event_id", "root_event_id", "hop_count", "taint", "due_at", "scheduled_for", "actual_wake_at", "market_phase",
    "reason", "published_on", "article_id", "url", "artifact_id", "attention_id", "message_id", "decision_id", "decision_kind", "user_quote",
    "assessment_id", "gap_intervals", "decision_revision", "origin_attention_id", "job_run_id", "calendar_gaps",
)


def _ids(values):
    return encode(sorted({value for value in values if isinstance(value, str) and value}))


def _payload(row):
    return json.loads(row["payload"])


def _event_summary(row, *, detailed=False):
    payload = _payload(row)
    text = payload.get("content") or payload.get("objective") or payload.get("title")
    proposal = {}
    if row["kind"] == "attention_suppressed" and payload.get("proposal_question"):
        text = payload["proposal_question"]
        proposal["proposal_title"] = payload["title"]
        if detailed:
            proposal["proposal_question"] = text
    watch = payload.get("watch_plan") if row["kind"] == WATCH_PLAN_TRIGGERED else None
    trade = payload.get("paper_trade") if row["kind"] == PAPER_TRADE_RECORDED else None
    if isinstance(trade, dict) and isinstance(trade.get("symbol"), str):
        trade = {**trade, "quantity_unit": security_quantity_unit(trade["symbol"])}
    job = payload.get("job_run") if row["kind"] == JOB_RUN_RECORDED else None
    return {
        **{key: row[key] for key in ("id", "seq", "kind", "state", "created_at")},
        **{key: payload[key] for key in _EVENT_FACTS if payload.get(key) is not None},
        **({"summary": text[:240], "summary_truncated": len(text) > 240} if isinstance(text, str) else {}),
        **proposal,
        **({"watch_plan": watch if detailed else {k: v for k, v in watch.items() if k != "checks"}} if watch else {}),
        **({"paper_trade": trade} if trade else {}),
        **({"job_run": job} if job else {}),
    }


def _trading_gaps(event, windows):
    intervals = [(datetime.fromisoformat(item["starts_at"]), datetime.fromisoformat(item["ends_at"]))
                 for item in event.get("gap_intervals", ())]
    return [{"starts_at": max(opens, first).astimezone(observations.SHANGHAI).isoformat(),
             "ends_at": min(closes, last).astimezone(observations.SHANGHAI).isoformat()}
            for opens, closes in windows for first, last in intervals if first <= closes and last > opens]


def date_index(service, bot_id, day, before):
    try:
        selected = date.fromisoformat(day)
        end = selected + timedelta(days=1)
        if selected.isoformat() != day:
            raise ValueError(day)
        start, stop = (datetime.combine(value, time(), observations.SHANGHAI).astimezone(timezone.utc).isoformat() for value in (selected, end))
    except (ValueError, OverflowError) as exc:
        raise BotError("invalid_replay_date", "请使用 YYYY-MM-DD 格式的上海日期", 422) from exc
    windows = observations.trading_windows(selected)
    session_times = encode([(opens.isoformat(), closes.isoformat()) for opens, closes in windows])
    with service.connect() as db:
        service._bot(db, bot_id)
        rows = db.execute(
            "SELECT * FROM bot_events WHERE bot_id=? AND kind<>'message_published' "
            "AND (kind<>'weekly_publication' OR NOT EXISTS (SELECT 1 FROM bot_events archived WHERE "
            "archived.bot_id=bot_events.bot_id AND archived.dedupe_key='job-run:' || json_extract(bot_events.payload,'$.run_id') "
            "AND COALESCE(json_extract(archived.payload,'$.job_run.local_date'),date(substr(archived.created_at,1,19),'+8 hours'))=?)) "
            f"AND CASE WHEN kind IN (?,?,?) AND {_UNZONED_DATE} IS NOT NULL THEN {_UNZONED_DATE}=? ELSE ("
            f"({_CREATED_SECOND}>=julianday(?) AND {_CREATED_SECOND}<julianday(?)) OR "
            "(kind='observation_gap' AND json_extract(payload,'$.reason')='missed_check' AND EXISTS ("
            "SELECT 1 FROM json_each(bot_events.payload,'$.gap_intervals') g JOIN json_each(?) s "
            "ON julianday(json_extract(g.value,'$.starts_at'))<=julianday(json_extract(s.value,'$[1]')) "
            "AND julianday(json_extract(g.value,'$.ends_at'))>julianday(json_extract(s.value,'$[0]'))))) "
            "END AND (? IS NULL OR seq<?) ORDER BY seq DESC LIMIT ?",
            (bot_id, day, WATCH_PLAN_TRIGGERED, PAPER_TRADE_RECORDED, JOB_RUN_RECORDED, day, start, stop, session_times,
             before, before, observations.PAGE_SIZE + 1),
        ).fetchall()
    events = [_event_summary(row) for row in rows[:observations.PAGE_SIZE]]
    for event in events:
        if event["kind"] == "observation_gap" and event.get("gap_intervals") and (gaps := _trading_gaps(event, windows)):
            event["trading_gaps"] = gaps
    return {"date": day, "timezone": "Asia/Shanghai", "events": events,
            "next_before": events[-1]["seq"] if len(rows) > observations.PAGE_SIZE else None}


def suppressed_index(service, bot_id, before):
    at = datetime.now(timezone.utc)
    window = (at - timedelta(days=observations.REPLAY_DAYS), at)
    params = (bot_id, *(point.isoformat() for point in window))
    filters = "FROM bot_events WHERE bot_id=? AND kind='attention_suppressed' AND created_at BETWEEN ? AND ? "
    with service.connect() as db:
        db.execute("BEGIN")
        service._bot(db, bot_id)
        count = db.execute("SELECT COUNT(*) " + filters, params).fetchone()[0]
        rows = db.execute("SELECT * " + filters + "AND (? IS NULL OR seq<?) ORDER BY seq DESC LIMIT ?",
                          (*params, before, before, observations.PAGE_SIZE + 1)).fetchall()
    events = [_event_summary(row) for row in rows[:observations.PAGE_SIZE]]
    return {"window_days": observations.REPLAY_DAYS, "suppressed_count": count, "events": events,
            "next_before": events[-1]["seq"] if len(rows) > observations.PAGE_SIZE else None}


def _events(db, bot_id, ids):
    return db.execute(f"SELECT * FROM bot_events WHERE bot_id=? AND id IN {_IN} ORDER BY seq", (bot_id, _ids(ids))).fetchall()


def _parents(db, bot_id, selected):
    events, frontier = {row["id"]: row for row in selected}, selected
    while frontier:
        ids = set()
        for row in frontier:
            payload = _payload(row)
            ids.update((payload.get("parent_event_id"), payload.get("root_event_id")))
            if row["kind"] in {"trigger", MARKET_ASSESSMENT}:
                ids.update(payload.get("event_ids", []))
        frontier = _events(db, bot_id, ids - events.keys())
        events.update((row["id"], row) for row in frontier)
    return events


def _observation_context(db, bot_id, seeds, cases):
    raw_ids = {row["id"] for row in seeds if row["kind"] == "announcement"}
    review_ids = {row["id"] for row in seeds if row["kind"] == "announcement_review"}
    price_analysis_ids = {row["id"] for row in seeds if row["kind"] == "price_analysis"}
    if price_analysis_ids:
        cases = cases | {row[0] for row in db.execute(
            f"SELECT event_id FROM bot_price_analysis_items WHERE analysis_id IN {_IN}", (_ids(price_analysis_ids),),
        )}
    if cases:
        price_analysis_ids.update(row[0] for row in db.execute(
            f"SELECT analysis_id FROM bot_price_analysis_items WHERE event_id IN {_IN}", (_ids(cases),),
        ))
    for row in seeds:
        if row["kind"] == "announcement_observation":
            raw_ids.update(item["event_id"] for item in _payload(row).get("announcements", []))
    if review_ids:
        raw_ids.update(row[0] for row in db.execute(f"SELECT event_id FROM bot_announcement_review_items WHERE review_id IN {_IN}", (_ids(review_ids),)))
    if raw_ids:
        review_ids.update(row[0] for row in db.execute(f"SELECT review_id FROM bot_announcement_review_items WHERE event_id IN {_IN}", (_ids(raw_ids),)))
    grouped = db.execute(
        "SELECT id,payload FROM bot_events WHERE bot_id=? AND kind=? "
        f"AND (id IN {_IN} OR EXISTS(SELECT 1 FROM json_each(payload,'$.event_ids') c WHERE c.value IN {_IN}))",
        (bot_id, MARKET_ASSESSMENT, _ids(cases), _ids(review_ids | price_analysis_ids)),
    ).fetchall()
    grouped_ids = {row["id"] for row in grouped}
    if grouped:
        parts = _events(db, bot_id, {part for row in grouped for part in _payload(row)["event_ids"]})
        grouped_reviews = {part["id"] for part in parts if part["kind"] == "announcement_review"}
        grouped_prices = {part["id"] for part in parts if part["kind"] == "price_analysis"}
        review_ids.update(grouped_reviews)
        price_analysis_ids.update(grouped_prices)
        raw_ids.update(row[0] for row in db.execute(f"SELECT event_id FROM bot_announcement_review_items WHERE review_id IN {_IN}", (_ids(grouped_reviews),)))
        cases = cases | {row[0] for row in db.execute(f"SELECT event_id FROM bot_price_analysis_items WHERE analysis_id IN {_IN}", (_ids(grouped_prices),))}
    rows = db.execute(
        observations.RECORDS_SQL + f"e.bot_id=? AND (e.id IN {_IN} OR (e.kind='announcement_observation' AND EXISTS "
        f"(SELECT 1 FROM json_each(e.payload,'$.announcements') a WHERE json_extract(a.value,'$.event_id') IN {_IN}))) ORDER BY e.seq",
        (bot_id, _ids(cases), _ids(raw_ids)),
    ).fetchall()
    scoped = []
    for row in rows:
        record = dict(row)
        if row["event_id"] not in cases:
            evidence = _payload(row)
            evidence["announcements"] = [item for item in evidence["announcements"] if item["event_id"] in raw_ids]
            record["payload"] = encode(evidence)
        scoped.append(record)
    return raw_ids, review_ids | price_analysis_ids | grouped_ids, observations.format_records(db, bot_id, scoped)


def _batches(db, bot_id, *, work_id=None, event_ids=()):
    return [dict(row) for row in db.execute(
        "SELECT x.*,w.title AS work_title,w.state AS work_state FROM bot_work_event_batches x "
        "JOIN bot_work_items w ON w.id=x.work_id WHERE w.bot_id=? AND "
        f"(x.work_id=? OR EXISTS (SELECT 1 FROM bot_work_event_links l WHERE l.batch_id=x.id AND l.event_id IN {_IN})) "
        "ORDER BY x.ready_at,x.id", (bot_id, work_id, _ids(event_ids)),
    )]


def _runs(db, service, bot_id, *, work_id, direct_events, explicit_runs, revisions, batches):
    rows = db.execute(
        "SELECT r.run_id,r.bot_revision,r.work_revision,r.purpose,r.work_id,r.event_id,r.execution_session_id,r.retry_after,"
        "j.status,j.started_at,j.finished_at,o.state AS chat_state,w.verification,v.snapshot AS bot_snapshot,"
        "json_extract(result.payload,'$.verification_status') AS result_verification,"
        "json_extract(r.checkpoint,'$.verification.status') AS checkpoint_verification "
        "FROM bot_runs r JOIN job_runs j ON j.id=r.run_id LEFT JOIN bot_workflow_reports w ON w.run_id=r.run_id "
        "LEFT JOIN bot_outbox o ON o.bot_id=r.bot_id AND o.id='result:' || r.run_id "
        "LEFT JOIN bot_revisions v ON v.bot_id=r.bot_id AND v.revision=r.bot_revision "
        "LEFT JOIN bot_events result ON result.bot_id=r.bot_id AND result.dedupe_key='result:' || r.run_id "
        f"WHERE r.bot_id=? AND (r.work_id=? OR r.event_id IN {_IN} OR r.run_id IN {_IN} OR EXISTS "
        f"(SELECT 1 FROM bot_work_event_runs x WHERE x.run_id=r.run_id AND x.batch_id IN {_IN}) OR "
        "(EXISTS (SELECT 1 FROM json_each(?) v WHERE json_extract(v.value,'$[0]')=r.work_id AND json_extract(v.value,'$[1]')=r.work_revision) "
        "AND NOT EXISTS(SELECT 1 FROM bot_work_event_runs x WHERE x.run_id=r.run_id))) "
        "ORDER BY j.created_at,r.run_id",
        (bot_id, work_id, _ids(direct_events), _ids(explicit_runs), _ids(row["id"] for row in batches), encode(sorted(revisions))),
    ).fetchall()
    runs = []
    for row in rows:
        run = dict(row)
        session_id = run.pop("execution_session_id")
        run["capabilities"] = json.loads(run.pop("bot_snapshot") or "{}").get("spec", {}).get("capabilities")
        result_verification = run.pop("result_verification")
        checkpoint_verification = run.pop("checkpoint_verification")
        workflow_verification = json.loads(run.pop("verification") or "null")
        verification = workflow_verification
        try:
            session = service.sessions.get(session_id)
        except (ValueError, OSError, TypeError):
            session = None
        tools = []
        for message in session.messages if session else ():
            if message.role == "tool" and message.name:
                tools.append({"name": message.name, "at": message.timestamp.isoformat() if message.timestamp else None})
            if workflow_verification is None and message.verification:
                verification = message.verification
        run.update(tools=tools, verification=result_verification or checkpoint_verification or (verification or {}).get("status"))
        runs.append(run)
    return runs


def _authorities(db, bot_id, events, records, batches):
    versions = {}
    for record in records:
        versions[(record["responsibility_id"], record["responsibility_revision"])] = record["evidence"]["condition"]
    for row in events:
        payload = _payload(row)
        if payload.get("responsibility_id") and row["kind"] == "trigger":
            versions.setdefault((payload["responsibility_id"], payload.get("responsibility_revision")), payload.get("condition"))
    for batch in batches:
        versions.setdefault((batch["responsibility_id"], None), None)
    result = []
    for (rid, revision), condition in versions.items():
        rule = db.execute("SELECT revision,state,spec FROM bot_responsibilities WHERE bot_id=? AND id=?", (bot_id, rid)).fetchone()
        if not rule:
            continue
        spec = json.loads(rule["spec"])
        trigger_kind = (condition or {}).get("kind")
        grant = None
        if trigger_kind == "price_condition":
            grant = db.execute("SELECT attention_id FROM bot_price_alert_grants WHERE responsibility_id=? AND responsibility_revision=?", (rid, revision)).fetchone()
        elif trigger_kind in {"account_drawdown", "holding_stop"}:
            grant = db.execute("SELECT attention_id FROM bot_risk_alert_grants WHERE responsibility_id=? AND responsibility_revision=?", (rid, revision)).fetchone()
        elif trigger_kind == "holding_suspension":
            grant = db.execute("SELECT attention_id FROM bot_suspension_alert_grants WHERE responsibility_id=? AND responsibility_revision=?", (rid, revision)).fetchone()
        result.append({"responsibility_id": rid, "revision": revision, "condition": condition, "grant_id": grant[0] if grant else None,
                       "objective": spec["objective"], "current_revision": rule["revision"], "current_state": rule["state"]})
    return result


def _attentions(db, bot_id, *, work_id, explicit_ids, run_ids, mandates, direct_grants):
    rows = db.execute(
        "SELECT id,kind,title,state,revision,created_at,updated_at,expires_at,payload,payload_sha256,resolution,run_id "
        f"FROM bot_attentions WHERE bot_id=? AND (work_id=? OR run_id IN {_IN} OR id IN {_IN} OR "
        f"(kind='responsibility' AND json_type(payload,'$.trigger')='object' AND json_extract(resolution,'$.applied.responsibility_id') IN {_IN})) "
        "ORDER BY created_at,id",
        (bot_id, work_id, _ids(run_ids), _ids((*explicit_ids, *direct_grants)), _ids(item["responsibility_id"] for item in mandates)),
    )
    result = []
    for row in rows:
        card = dict(row)
        proposal = json.loads(card.pop("payload") or "{}")
        resolution = json.loads(card.pop("resolution") or "{}")
        allowed = ("actor", "decision", "resolved_at", "decision_record_id", "trade_id", "executed_price", "withdrawn_at", "superseded_by")
        card["resolution"] = {key: resolution[key] for key in allowed if resolution.get(key) is not None}
        if isinstance(resolution.get("applied"), dict):
            allowed = ("responsibility_id", "revision", "rules_version", "price_alerts", "price_analysis", "risk_alerts", "announcement_alerts", "suspension_alerts")
            card["resolution"]["applied"] = {key: resolution["applied"][key] for key in allowed if key in resolution["applied"]}
        if card["kind"] == "order_card":
            if resolution.get("code") == "security_suspended" and resolution.get("suspension"):
                card["resolution"]["suspension"] = resolution["suspension"]
            allowed = ("account_name", "symbol", "side", "quantity", "price_min", "price_max")
            card["order"] = {key: proposal[key] for key in allowed if key in proposal}
            if isinstance(proposal.get("symbol"), str):
                card["order"]["quantity_unit"] = security_quantity_unit(proposal["symbol"])
                card["title"] = display_order_title(card["title"], proposal)
            execution = db.execute("SELECT state,trade_id,last_checked_at,error FROM bot_conditional_orders WHERE attention_id=? AND bot_id=?",
                                   (card["id"], bot_id)).fetchone()
            if execution:
                card["execution"] = dict(execution)
        result.append(card)
    return result


def _related(db, bot_id, runs, events):
    ids = _ids(run["run_id"] for run in runs)
    artifacts = [dict(row) for row in db.execute(
        f"SELECT id,run_id,title,created_at,kind,revision,evidence_state,source_refs FROM bot_artifacts WHERE bot_id=? AND run_id IN {_IN} ORDER BY created_at,id",
        (bot_id, ids),
    )]
    operations = [dict(row) for row in db.execute(
        f"SELECT id,run_id,tool,state,created_at FROM bot_operations WHERE run_id IN {_IN} ORDER BY created_at,id", (ids,),
    )]
    source_ids = set()
    for row in events:
        payload = _payload(row)
        source_ids.update([payload.get("source_id"), *payload.get("source_ids", [])])
    for artifact in artifacts:
        artifact["source_refs"] = json.loads(artifact["source_refs"])
        source_ids.update(artifact["source_refs"])
    reads = [dict(row) for row in db.execute(f"SELECT run_id,source_id,read_at FROM bot_evidence_reads WHERE run_id IN {_IN} ORDER BY read_at,source_id", (ids,))]
    source_ids.update(row["source_id"] for row in reads)
    sources = [dict(row) for row in db.execute(f"SELECT id,name,media_type,created_at,collection FROM bot_sources WHERE bot_id=? AND id IN {_IN} ORDER BY created_at,id",
                                             (bot_id, _ids(source_ids)))]
    return {"artifacts": artifacts, "operations": operations, "sources": sources, "evidence_reads": reads}


def _event_scope(db, bot_id, selected):
    seeds, direct = [selected], {selected["id"]}
    payload = _payload(selected)
    run_id = None
    if selected["kind"] == JOB_RUN_RECORDED:
        job = payload["job_run"]
        if job["job_id"] in {"premarket", "weekly"}:
            run_id = job["id"]
    elif selected["kind"] == "observation_gap" and payload.get("reason") == "premarket_calendar_coverage":
        run_id = payload.get("job_run_id")
    if run_id:
        seeds.extend(db.execute(
            "SELECT * FROM bot_events WHERE bot_id=? AND id<>? AND ((kind IN ('weekly_publication','premarket_delivery','message_published') "
            "AND json_extract(payload,'$.run_id')=?) OR (kind='observation_gap' AND json_extract(payload,'$.job_run_id')=?) "
            "OR (kind=? AND dedupe_key=?)) ORDER BY seq",
            (bot_id, selected["id"], run_id, run_id, JOB_RUN_RECORDED, f"job-run:{run_id}"),
        ).fetchall())
    if selected["kind"] == "source_changed":
        triggered = db.execute("SELECT e.* FROM bot_events e WHERE e.bot_id=? AND e.kind='trigger' "
                               "AND EXISTS (SELECT 1 FROM json_each(e.payload,'$.event_ids') p WHERE p.value=?)", (bot_id, selected["id"])).fetchall()
        seeds.extend(triggered)
        direct.update(row["id"] for row in triggered)
    if selected["kind"] in {"user_message", "workflow_assignment", "source_changed", "trigger", "work_wakeup"}:
        seeds.extend(db.execute(
            "SELECT * FROM bot_events WHERE bot_id=? AND kind IN "
            "('work_plan','work_wakeup','work_wakeup_released','cascade_stopped') AND "
            f"(json_extract(payload,'$.root_event_id') IN {_IN} OR json_extract(payload,'$.parent_event_id')=?) ORDER BY seq",
            (bot_id, _ids(direct), selected["id"]),
        ).fetchall())
    return seeds, direct


def _trace(service, db, bot_id, target, *, selected=None, work=None):
    work_id = work["id"] if work else None
    if work:
        seeds = db.execute("SELECT * FROM bot_events WHERE bot_id=? AND (id=? OR json_extract(payload,'$.work_id')=?) ORDER BY seq",
                           (bot_id, work["origin_event_id"], work_id)).fetchall()
        direct = {work["origin_event_id"]}
        direct.update(row["id"] for row in seeds if row["kind"] == "user_message")
        direct.update(_payload(row).get("event_id") for row in seeds if row["kind"] == "work_instruction")
    else:
        seeds, direct = _event_scope(db, bot_id, selected)
    cases = {row["id"] for row in seeds}
    explicit_runs, attention_ids, revisions = set(), set(), set()
    for row in seeds:
        payload = _payload(row)
        attention_ids.add(payload.get("attention_id"))
        if not work and payload.get("work_id") and payload.get("work_revision"):
            revisions.add((payload["work_id"], payload["work_revision"]))
        prefixes = {"work_updated": "result:", "work_plan": "plan:"}
        if (prefix := prefixes.get(row["kind"])) and row["dedupe_key"].startswith(prefix):
            explicit_runs.add(row["dedupe_key"].removeprefix(prefix))
        if row["kind"] == "attention_suppressed":
            explicit_runs.add(payload.get("run_id"))
        if row["kind"] in {"user_message", "attention_resolved", "message_published"}:
            message_id = payload.get("message_id") if row["kind"] == "message_published" else f"input:{row['id']}"
            outbox = db.execute("SELECT payload FROM bot_outbox WHERE bot_id=? AND id=?", (bot_id, message_id)).fetchone()
            if outbox:
                facts = _payload(outbox)
                attention_ids.add(facts.get("attention_id"))
                explicit_runs.add(facts.get("run_id"))
                related = _events(db, bot_id, [facts.get("observation_event_id")])
                seeds = [*seeds, *related]
                cases.update(item["id"] for item in related)
    if not work:
        revisions.update(tuple(row) for row in db.execute(f"SELECT id,1 FROM bot_work_items WHERE bot_id=? AND origin_event_id IN {_IN}", (bot_id, _ids(direct))))
        explicit_runs.update(row[0] for row in db.execute(f"SELECT run_id FROM bot_attentions WHERE bot_id=? AND id IN {_IN}", (bot_id, _ids(attention_ids))))

    if work:
        batches = _batches(db, bot_id, work_id=work_id)
        links = db.execute(f"SELECT event_id FROM bot_work_event_links WHERE batch_id IN {_IN}", (_ids(item["id"] for item in batches),))
        linked = _events(db, bot_id, [row[0] for row in links])
        seeds = [*seeds, *linked]
        cases.update(row["id"] for row in linked)
    raw, reviews, records = _observation_context(db, bot_id, seeds, cases)
    if not work:
        batches = _batches(db, bot_id, event_ids=raw | cases)
        direct.update(reviews)
    events = _parents(db, bot_id, [*seeds, *_events(db, bot_id, raw | reviews | {record["event_id"] for record in records})])
    runs = _runs(db, service, bot_id, work_id=work_id, direct_events=direct, explicit_runs=explicit_runs, revisions=revisions, batches=batches)
    run_ids = [run["run_id"] for run in runs]
    selected_suppression = selected["id"] if selected is not None and selected["kind"] == "attention_suppressed" else None
    outcome_events = db.execute(
        f"SELECT * FROM bot_events WHERE bot_id=? AND (dedupe_key IN {_IN} OR (kind='attention_suppressed' "
        "AND (? IS NULL OR id=?) AND EXISTS "
        "(SELECT 1 FROM json_each(?) r WHERE dedupe_key LIKE 'suppressed:' || r.value || ':%')))",
        (bot_id, _ids(f"result:{rid}" for rid in run_ids), selected_suppression, selected_suppression, _ids(run_ids)),
    )
    events.update((row["id"], row) for row in outcome_events)
    ordered = sorted(events.values(), key=lambda row: row["seq"])
    attention_ids.update(_payload(row).get("origin_attention_id") for row in ordered if row["kind"] == "attention_suppressed")
    mandates = _authorities(db, bot_id, ordered, records, batches)
    grants = {record["evidence"].get("approval_id") for record in records}
    grants.update(record["price_analysis"]["approval_id"] for record in records if record.get("price_analysis"))
    grants.update(item["grant_id"] for item in mandates)
    grants.update(row[0] for row in db.execute(
        f"SELECT approval_id FROM bot_announcement_alerts WHERE bot_id=? AND event_id IN {_IN}", (bot_id, _ids(raw)),
    ))
    cards = _attentions(db, bot_id, work_id=work_id, explicit_ids=attention_ids, run_ids=run_ids, mandates=mandates, direct_grants=grants)
    return {"target": target, "events": [_event_summary(row, detailed=True) for row in ordered], "dispositions": records,
            "mandates": mandates, "batches": batches, "runs": runs, "attentions": cards,
            **_related(db, bot_id, runs, ordered)}


def replay(service, bot_id, *, event_id=None, work_id=None, before=None):
    with service.connect() as db:
        db.execute("BEGIN")
        service._bot(db, bot_id)
        if work_id is not None:
            work = service._owned(db, "bot_work_items", bot_id, work_id)
            trace = _trace(service, db, bot_id, {"kind": "work", "id": work_id, "title": work["title"]}, work=work)
            return {**cascades.replay(service, bot_id, work_id, db=db, runs=trace["runs"]), "trace": trace}
        selected = service._owned(db, "bot_events", bot_id, event_id)
        try:
            original = observations.replay(service, bot_id, event_id=event_id, before=before, db=db)
        except BotError as exc:
            if exc.code != "not_found":
                raise
            original = {"records": [], "rules": [], "window_days": observations.REPLAY_DAYS, "next_before": None}
        return {**original, "trace": _trace(service, db, bot_id, {"kind": "event", "id": event_id}, selected=selected)}
