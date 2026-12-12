"""Summarize unresolved Bot issues from durable observations and run receipts."""
from __future__ import annotations

from datetime import datetime, timedelta
import json

AGE = timedelta(hours=24)
SCAN_INTERVAL = timedelta(minutes=5)
CARD_KIND = "health_diagnostic"
_OBSERVED = {
    "would_notify", "alert_queued", "still_matched", "not_matched", "announcement_added",
    "announcement_unchanged", "announcement_routine_only", "announcement_baseline", "signal_reviewed",
    "risk_baseline", "risk_rebased", "risk_no_position", "risk_alert_expired", "risk_alert_withdrawn",
}
_MISSED = {"missed_check", "missed_announcement_check"}
_COVERAGE_CAPS = {
    "price_condition": ("market_data",), "announcement": ("web_research",),
    "holding_announcements": ("web_research", "portfolio_readonly"),
    "signal_review": ("market_data", "signal_evaluations"),
    "account_drawdown": ("market_data", "portfolio_readonly"), "holding_stop": ("market_data", "portfolio_readonly"),
}
_SUSPENSION_GAPS = {
    "suspension_source_unavailable": "停牌来源持续无法读取，请查看观察回放。",
    "suspension_listing_incomplete": "停牌列表持续读取不全，请查看观察回放。",
    "holding_ledger_unavailable": "模拟持仓暂时无法读取，停牌观察待恢复。",
    "risk_account_unavailable": "所选模拟账户暂时无法读取，停牌观察待恢复。",
    "risk_account_changed": "所选模拟账户已经变化，请重新交办停牌观察。",
}


def source_status(db, responsibility_id, source, *, unavailable, at):
    """Record continuity for probes that normally write nothing on a successful read."""
    if unavailable:
        db.execute("INSERT OR IGNORE INTO bot_watchdog_sources VALUES(?,?,?)", (responsibility_id, source, at))
    else:
        db.execute("DELETE FROM bot_watchdog_sources WHERE responsibility_id=? AND source=?", (responsibility_id, source))


def _issue(key, since, title, detail, *, event_id=None, work_id=None, waiting=False):
    return {"key": key, "since": since, "title": title, "detail": detail, "event_id": event_id,
            "work_id": work_id, "waiting": waiting}


def _observation_stream(evidence):
    kind = evidence["condition"]["kind"]
    symbol = evidence.get("symbol") or evidence["condition"].get("symbol") or ""
    if kind == "signal_review":
        return (kind, evidence.get("audit_id"), evidence.get("horizon"))
    return (kind, symbol)


def _coverage_issues(db, bot):
    bot_id, caps = bot["id"], bot["spec"]["capabilities"]
    streams = {}
    holdings = {(row["responsibility_id"], row["symbol"]): row["entered_at"] for row in db.execute(
        "SELECT h.* FROM bot_holding_announcement_symbols h JOIN bot_responsibilities r ON r.id=h.responsibility_id "
        "WHERE r.bot_id=? AND r.state='active'", (bot_id,),
    )}
    for row in db.execute(
        "SELECT e.id,e.created_at,e.payload,d.outcome,d.responsibility_id,s.state AS holding_state "
        "FROM bot_event_dispositions d JOIN bot_events e ON e.id=d.event_id "
        "JOIN bot_responsibilities r ON r.id=d.responsibility_id "
        "LEFT JOIN bot_holding_announcement_scopes s ON s.responsibility_id=r.id "
        "WHERE r.bot_id=? AND r.state='active' AND e.kind IN "
        "('observation_gap','price_observation','announcement_observation','signal_observation','risk_observation') ORDER BY e.seq", (bot_id,),
    ):
        evidence = json.loads(row["payload"])
        reason = evidence.get("reason")
        kind = evidence["condition"]["kind"]
        required = _COVERAGE_CAPS.get(kind)
        if not required or not all(caps[key] for key in required) or reason in _MISSED or reason == "signal_log_unavailable":
            continue
        rid = row["responsibility_id"]
        stream = (rid, *_observation_stream(evidence))
        if kind == "holding_announcements" and evidence.get("symbol"):
            entered = holdings.get((rid, evidence["symbol"]))
            if not entered or row["created_at"] < entered:
                continue
        if reason == "holding_ledger_unavailable" and row["holding_state"] != "unavailable":
            continue
        if row["outcome"] in _OBSERVED:
            streams.pop(stream, None)
        elif row["outcome"] == "observation_gap":
            # Scope gaps are emitted at each ledger failure transition. A successful
            # ledger read with existing holdings need not write a replay record.
            if reason == "holding_ledger_unavailable":
                streams[stream] = (row, evidence)
            else:
                streams.setdefault(stream, (row, evidence))
    for row, evidence in streams.values():
        symbol = evidence.get("symbol") or evidence["condition"].get("symbol", "")
        reason = evidence.get("reason")
        kind = evidence["condition"]["kind"]
        if reason == "holding_ledger_unavailable":
            detail = "模拟持仓暂时无法读取，请检查账本。"
        elif kind == "signal_review":
            detail = f"{evidence['due_date']} 到期的 {evidence['horizon']} 日信号缺少有效收盘价。行情补齐后会继续核对。"
        elif kind == "price_condition":
            detail = "持续缺少可用分钟行情，请检查行情来源。"
        elif kind in {"account_drawdown", "holding_stop"}:
            detail = "持续缺少可用于核对风控条件的账户数据或行情，请查看观察记录。"
        else:
            detail = "公告来源持续缺少有效记录，请查看观察回放。"
        title = evidence["objective"] + (f" · {symbol}" if symbol else "")
        yield _issue(f"observation:{row['id']}", row["created_at"], title, detail, event_id=row["id"])

    for row in db.execute(
        "SELECT d.*,r.spec,s.work_id FROM bot_watchdog_sources d JOIN bot_responsibilities r ON r.id=d.responsibility_id "
        "LEFT JOIN bot_work_subscriptions s ON s.responsibility_id=r.id "
        "LEFT JOIN bot_work_items w ON w.id=s.work_id "
        "LEFT JOIN bot_labs l ON l.id=json_extract(r.spec,'$.trigger.lab_id') WHERE r.bot_id=? AND r.state='active' "
        "AND (s.work_id IS NULL OR (w.state NOT IN ('cancelled','completed') AND l.state='active'))", (bot_id,),
    ):
        if row["source"] == "signal_log":
            if not (caps["signal_evaluations"] and caps["market_data"]):
                continue
            detail = "信号记录持续无法读取，请检查信号账本。"
        else:
            if not (caps["market_data"] or caps["web_research"]):
                continue
            detail = "实验仓持仓持续无法读取，已有观察事件仍在等待分派。请检查实验仓账本。"
        yield _issue(f"source:{row['responsibility_id']}:{row['source']}:{row['started_at']}",
                     row["started_at"], json.loads(row["spec"])["objective"], detail, work_id=row["work_id"])


def _suspension_issues(db, bot, at):
    from trade_compass_agent.bots.observations import SHANGHAI, _market_phase

    caps = bot["spec"]["capabilities"]
    if not (caps["market_data"] and caps["portfolio_readonly"]):
        return
    ongoing = {}
    for row in db.execute(
        "SELECT e.id,e.created_at,e.payload,d.outcome,d.responsibility_id,o.checkpoint,o.next_due_at "
        "FROM bot_event_dispositions d JOIN bot_events e ON e.id=d.event_id "
        "JOIN bot_suspension_observers o ON o.responsibility_id=d.responsibility_id "
        "JOIN bot_responsibilities r ON r.id=o.responsibility_id "
        "WHERE r.bot_id=? AND r.state='active' AND e.kind IN ('observation_gap','suspension_observation') ORDER BY e.seq",
        (bot["id"],),
    ):
        evidence = json.loads(row["payload"])
        reason = evidence.get("reason")
        if row["outcome"] == "market_closed" or reason in _MISSED:
            continue
        duty, symbol = row["responsibility_id"], evidence.get("symbol", "")
        if symbol or row["outcome"] == "suspension_no_holdings":
            ongoing.pop((duty, ""), None)
        key = (duty, symbol)
        if row["outcome"] == "observation_gap" and reason in _SUSPENSION_GAPS:
            previous = ongoing.get(key)
            if previous is None or previous[1]["reason"] != reason:
                ongoing[key] = row, evidence
        else:
            ongoing.pop(key, None)

    trading = _market_phase(at.astimezone(SHANGHAI)) == "trading"
    for (_, symbol), (row, evidence) in ongoing.items():
        state = json.loads(row["checkpoint"])
        if symbol and (state.get("scope") != "holding" or symbol not in state.get("symbols", {})):
            continue
        due = datetime.fromisoformat(row["next_due_at"])
        # The next minute belongs to the probe that last persisted this scope.
        checked = trading and state.get("phase") == "trading" and at - SCAN_INTERVAL < due <= at + timedelta(minutes=1)
        title = evidence["objective"] + (f" · {symbol}" if symbol else "")
        yield _issue(f"observation:{row['id']}", row["created_at"], title, _SUSPENSION_GAPS[evidence["reason"]],
                     event_id=row["id"], waiting=not checked)


def _backlog_issues(db, bot, stamp, cutoff, cooling):
    from trade_compass_agent.bots import announcement_review, cascades, work_events

    bot_id = bot["id"]
    busy_events, busy_work = set(), set()
    for run in db.execute(
        "SELECT r.event_id,r.work_id FROM bot_runs r JOIN job_runs j ON j.id=r.run_id WHERE r.bot_id=? "
        "AND ((j.status='running' AND r.lease_until>=? AND r.deadline>=?) OR r.retry_after>?)", (bot_id, stamp, stamp, stamp),
    ):
        busy_events.add(run["event_id"])
        busy_work.add(run["work_id"])
    caps = bot["spec"]["capabilities"]
    if all(caps[key] for key in ("portfolio_readonly", "web_research", "pdf_filing_evidence")):
        for row in db.execute(
            "SELECT a.*,e.created_at,e.state FROM bot_announcement_reviews a JOIN bot_events e ON e.id=a.id "
            "WHERE a.bot_id=? AND e.created_at<=? AND a.ready_at<=? AND (e.state<>'consumed' OR EXISTS "
            "(SELECT 1 FROM json_each(a.finding) f WHERE json_extract(f.value,'$.status') IN ('document_gap','assessment_gap')))",
            (bot_id, cutoff, stamp),
        ):
            findings = json.loads(row["finding"] or "{}")
            unresolved = [event_id for event_id, item in announcement_review.decisions(db, row["id"]).items()
                          if item["state"] == "eligible" and findings.get(event_id, {}).get("status") not in {"routine", "material"}]
            if not unresolved:
                continue
            evidence = db.execute("SELECT observation_id FROM bot_announcement_review_grants WHERE event_id=? ORDER BY observation_id LIMIT 1",
                                  (unresolved[0],)).fetchone()
            yield _issue(f"review:{row['id']}", row["created_at"], f"{row['symbol']} 持仓公告研判",
                         f"还有 {len(unresolved)} 条公告未能核实。可打开回放查看原公告及核对状态。",
                         event_id=evidence[0] if evidence else None, waiting=row["id"] in busy_events or cooling)

    for row in db.execute(
        "SELECT x.*,w.title,w.state AS work_state FROM bot_work_event_batches x JOIN bot_work_items w ON w.id=x.work_id "
        "WHERE w.bot_id=? AND w.state NOT IN ('cancelled','completed') AND x.state IN ('pending','attached') AND x.ready_at<=?",
        (bot_id, cutoff),
    ):
        if not work_events.live_batch(db, row["id"]) or cascades.stopped(db, {"bot_id": bot_id, "id": row["work_id"]}):
            continue
        yield _issue(f"batch:{row['id']}", row["ready_at"], row["title"],
                     f"{row['symbol']} 的订阅事件仍未完成核对。可打开原工作查看进度。", work_id=row["work_id"],
                     waiting=row["work_id"] in busy_work or row["work_state"] == "waiting_input" or cooling)

    for row in db.execute(
        "SELECT e.id,e.created_at,r.spec FROM bot_events e JOIN bot_responsibilities r "
        "ON r.id=json_extract(e.payload,'$.responsibility_id') AND r.bot_id=e.bot_id "
        "WHERE e.bot_id=? AND e.kind='trigger' AND e.state IN ('pending','processing','failed') "
        "AND e.created_at<=? AND r.state='active'", (bot_id, cutoff),
    ):
        yield _issue(f"trigger:{row['id']}", row["created_at"], json.loads(row["spec"])["objective"],
                     "这次职责触发仍未处理。可在工作与设置中检查职责和模型状态。",
                     waiting=row["id"] in busy_events or cooling)

    for row in db.execute(
        "SELECT w.id,w.title,w.revision,MIN(j.finished_at) AS since FROM bot_work_items w "
        "JOIN bot_runs r ON r.work_id=w.id AND r.work_revision=w.revision JOIN job_runs j ON j.id=r.run_id "
        "WHERE w.bot_id=? AND w.state='failed' AND j.status='timed_out' AND NOT EXISTS "
        "(SELECT 1 FROM bot_work_event_batches x WHERE x.work_id=w.id AND x.state='attached') "
        "GROUP BY w.id HAVING since<=?", (bot_id, cutoff),
    ):
        yield _issue(f"work:{row['id']}:{row['revision']}", row["since"], row["title"],
                     "执行超时后仍未完成。已有记录已保存，可打开原工作检查进度。", work_id=row["id"])


def maintain(service, *, stamp, config):
    at = datetime.fromisoformat(stamp)
    cutoff = (at - AGE).isoformat()
    with service.connect() as db:
        next_scan = db.execute("SELECT next_at FROM bot_watchdog_scans WHERE owner_id=?", (service.owner_id,)).fetchone()
        if next_scan and next_scan[0] > stamp:
            return
    with service.connect(write=True) as db:
        if not db.execute(
            "INSERT INTO bot_watchdog_scans VALUES(?,?) ON CONFLICT(owner_id) DO UPDATE SET next_at=excluded.next_at "
            "WHERE bot_watchdog_scans.next_at<=?", (service.owner_id, (at + SCAN_INTERVAL).isoformat(), stamp),
        ).rowcount:
            return
        cooling = bool(service._model_limited_until(db, config, stamp))
        for row in db.execute("SELECT id FROM bots WHERE owner_id=? AND lifecycle='active' "
                              "AND json_extract(spec,'$.autonomy_enabled')=1", (service.owner_id,)).fetchall():
            bot = service._bot(db, row["id"])
            issues = {item["key"]: item for item in (*_coverage_issues(db, bot), *_suspension_issues(db, bot, at),
                                                     *_backlog_issues(db, bot, stamp, cutoff, cooling))}
            known = set()
            for card in db.execute("SELECT id,state,payload,resolution FROM bot_attentions WHERE bot_id=? AND kind=?",
                                   (bot["id"], CARD_KIND)):
                keys = {item["key"] for item in json.loads(card["payload"])["diagnostics"]}
                known.update(keys)
                if card["state"] not in {"open", "resolved"}:
                    continue
                resolution = json.loads(card["resolution"] or "{}")
                pending = sorted(keys.intersection(issues))
                if pending == resolution.get("diagnostic_pending_keys", sorted(keys)):
                    continue
                resolution["diagnostic_pending_keys"] = pending
                state = "superseded" if card["state"] == "open" and not pending else card["state"]
                db.execute(
                    "UPDATE bot_attentions SET state=?,resolution=?,revision=revision+1,updated_at=? WHERE id=?",
                    (state, json.dumps(resolution, ensure_ascii=False), stamp, card["id"]),
                )
            due = sorted((item for key, item in issues.items() if key not in known and item["since"] <= cutoff and not item["waiting"]),
                         key=lambda item: (item["since"], item["key"]))
            if due:
                question = f"检查时有 {len(due)} 项观察或研判满 24 小时仍待处理。"
                attention, _, created = service._insert_attention(
                    db, bot, work_id=None, run_id=None, kind=CARD_KIND, dedupe_key=f"watchdog:{stamp}",
                    title="观察与研判待处理", question=question, choices=[],
                    payload_dict={"diagnostics": due, "reported_at": stamp},
                )
                if created:
                    service._publish(db, bot, f"watchdog:{attention}", "assistant", question, attention_id=attention)
