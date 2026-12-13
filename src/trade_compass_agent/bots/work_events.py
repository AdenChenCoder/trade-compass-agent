"""Deliver already-observed market events to a human-approved existing work item."""

from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import datetime, timedelta
from uuid import uuid4

from trade_compass_agent.bots.models import ResponsibilitySpec
from trade_compass_agent.bots.store import BotError, encode, now

MERGE_WINDOW = timedelta(minutes=1)
MAX_BATCH_EVENTS = 20
_ACTIVE = """
FROM bot_work_subscriptions s JOIN bot_responsibilities r ON r.id=s.responsibility_id
JOIN bot_work_items w ON w.id=s.work_id JOIN bots b ON b.id=w.bot_id
WHERE b.owner_id=? AND r.state='active' AND b.lifecycle='active'
AND json_extract(b.spec,'$.autonomy_enabled')=1 AND w.state NOT IN ('completed','cancelled')
"""


def register(service, db, bot, responsibility_id, trigger) -> None:
    work = service._owned(db, "bot_work_items", bot["id"], trigger.work_id)
    caps = bot["spec"]["capabilities"]
    if not caps["market_data"] and not caps["web_research"]:
        raise BotError("events_not_allowed", "开启行情或公开研究权限后可以订阅观察事件", 422)
    if work["state"] in {"completed", "cancelled"} or work["responsibility_id"] or db.execute(
        "SELECT 1 FROM bot_workflow_links WHERE work_id=?", (work["id"],),
    ).fetchone():
        raise BotError("work_not_subscribable", "请选择一项尚未结束的对话工作")
    if db.execute(
        "SELECT 1 FROM bot_work_subscriptions s JOIN bot_responsibilities r ON r.id=s.responsibility_id "
        "WHERE s.work_id=? AND r.state='active'", (work["id"],),
    ).fetchone():
        raise BotError("work_already_subscribed", "请先结束这项工作的现有订阅")
    if trigger.lab_id:
        lab = service._owned(db, "bot_labs", bot["id"], trigger.lab_id)
        if not caps["experimental_lab"] or lab["state"] != "active" or lab["work_id"] != work["id"]:
            raise BotError("lab_scope_mismatch", "请选择这项工作创建的有效实验仓", 422)
    cursor = db.execute("SELECT COALESCE(MAX(seq),0) FROM bot_events WHERE bot_id=?", (bot["id"],)).fetchone()[0]
    db.execute("INSERT INTO bot_work_subscriptions(responsibility_id,work_id,after_seq) VALUES(?,?,?)", (responsibility_id, work["id"], cursor))


def maintain_work_subscriptions(service) -> None:
    from trade_compass_agent.bots.watchdog import source_status

    with service.connect() as db:
        rows = db.execute(
            "SELECT s.responsibility_id,r.spec,w.bot_id " + _ACTIVE
            + "AND EXISTS (SELECT 1 FROM bot_events e WHERE e.bot_id=w.bot_id AND e.seq>s.after_seq "
              "AND e.kind IN ('announcement','price_observation')) ORDER BY s.problem IS NOT NULL,s.after_seq LIMIT 30",
            (service.owner_id,),
        ).fetchall()
    for row in rows:
        trigger = ResponsibilitySpec.model_validate_json(row["spec"]).trigger
        lock = nullcontext()
        if trigger.lab_id:
            from trade_compass_agent.bots.labs import lab_ledger_path
            from trade_compass_agent.portfolio.trading_policy import portfolio_transaction

            ledger = lab_ledger_path(service.data_dir, row["bot_id"], trigger.lab_id)
            lock = portfolio_transaction(ledger)
        with lock, service.connect(write=True) as db:
            current = db.execute(
                "SELECT s.*,w.bot_id,b.spec AS bot_spec " + _ACTIVE + "AND s.responsibility_id=?",
                (service.owner_id, row["responsibility_id"]),
            ).fetchone()
            if current is None:
                continue
            symbols = set(trigger.symbols)
            if trigger.lab_id:
                from trade_compass_agent.portfolio import JsonPaperPortfolio

                lab = service._owned(db, "bot_labs", row["bot_id"], trigger.lab_id)
                if lab["state"] == "active":
                    try:
                        symbols = {p.symbol for p in JsonPaperPortfolio(ledger).positions() if p.quantity > 0}
                    except (OSError, ValueError, KeyError, TypeError):
                        db.execute(
                            "UPDATE bot_work_subscriptions SET problem='lab_ledger_unavailable' WHERE responsibility_id=?",
                            (row["responsibility_id"],),
                        )
                        source_status(db, row["responsibility_id"], "lab_ledger", unavailable=True, at=now())
                        continue
            if current["problem"]:
                db.execute("UPDATE bot_work_subscriptions SET problem=NULL WHERE responsibility_id=?", (row["responsibility_id"],))
                source_status(db, row["responsibility_id"], "lab_ledger", unavailable=False, at=now())
            _route(db, current, symbols)


def _route(db, sub, symbols) -> None:
    caps = json.loads(sub["bot_spec"])["capabilities"]
    rows = db.execute(
        "SELECT e.*,d.outcome,d.observed_at FROM bot_events e LEFT JOIN bot_event_dispositions d ON d.event_id=e.id "
        "WHERE e.bot_id=? AND e.seq>? AND e.kind IN ('announcement','price_observation') ORDER BY e.seq LIMIT 250",
        (sub["bot_id"], sub["after_seq"]),
    ).fetchall()
    for row in rows:
        payload = json.loads(row["payload"])
        if row["kind"] == "announcement":
            if not caps["web_research"] or payload.get("data_quality") != "verified_listing" or payload.get("taint") != "external":
                continue
            symbol = payload["symbol"]
        else:
            if not caps["market_data"] or not row["observed_at"] or row["outcome"] not in {"would_notify", "alert_queued"}:
                continue
            symbol = payload["condition"]["symbol"]
        if symbol in symbols:
            _queue(db, sub, symbol, row)
    if rows:
        db.execute("UPDATE bot_work_subscriptions SET after_seq=? WHERE responsibility_id=?", (
            rows[-1]["seq"], sub["responsibility_id"],
        ))


def _queue(db, sub, symbol, event):
    if db.execute("SELECT 1 FROM bot_work_event_links WHERE work_id=? AND event_id=?", (sub["work_id"], event["id"])).fetchone():
        return
    ready = (datetime.fromisoformat(event["created_at"]) + MERGE_WINDOW).isoformat()
    row = db.execute(
        "SELECT b.id FROM bot_work_event_batches b WHERE b.responsibility_id=? AND b.symbol=? AND b.state='pending' "
        "AND b.ready_at>? AND b.ready_at<=? AND (SELECT COUNT(*) FROM bot_work_event_links l WHERE l.batch_id=b.id)<? "
        "ORDER BY b.ready_at LIMIT 1",
        (sub["responsibility_id"], symbol, event["created_at"], ready, MAX_BATCH_EVENTS),
    ).fetchone()
    batch_id = row["id"] if row else uuid4().hex
    if row is None:
        db.execute(
            "INSERT INTO bot_work_event_batches(id,work_id,responsibility_id,symbol,ready_at,state) VALUES(?,?,?,?,?,'pending')",
            (batch_id, sub["work_id"], sub["responsibility_id"], symbol, ready),
        )
    db.execute("INSERT INTO bot_work_event_links VALUES(?,?,?)", (event["id"], sub["work_id"], batch_id))


def live_batch(db, batch_id):
    return db.execute(
        "SELECT x.id FROM bot_work_event_batches x JOIN bot_responsibilities r ON r.id=x.responsibility_id "
        "JOIN bot_work_items w ON w.id=x.work_id JOIN bots b ON b.id=w.bot_id "
        "WHERE x.id=? AND x.state IN ('pending','attached') AND r.state='active' AND json_extract(b.spec,'$.autonomy_enabled')=1 "
        "AND (json_extract(r.spec,'$.trigger.lab_id') IS NULL OR EXISTS "
        "(SELECT 1 FROM bot_labs l WHERE l.id=json_extract(r.spec,'$.trigger.lab_id') AND l.work_id=w.id AND l.state='active')) "
        "AND NOT EXISTS (SELECT 1 FROM bot_work_event_links l JOIN bot_events e ON e.id=l.event_id WHERE l.batch_id=x.id AND "
        "((e.kind='announcement' AND json_extract(b.spec,'$.capabilities.web_research')=0) OR "
        "(e.kind='price_observation' AND json_extract(b.spec,'$.capabilities.market_data')=0)))",
        (batch_id,),
    ).fetchone() is not None


def pending_batch(db, work, stamp):
    active = db.execute(
        "SELECT id FROM bot_work_event_batches WHERE work_id=? AND state='attached'", (work["id"],),
    ).fetchone()
    if active:
        return active["id"]
    if work["state"] != "waiting_source":
        return None
    pending = db.execute(
        "SELECT id FROM bot_work_event_batches WHERE work_id=? AND state='pending' AND ready_at<=? ORDER BY ready_at,id",
        (work["id"], stamp),
    )
    return next((row["id"] for row in pending if live_batch(db, row["id"])), None)


def read_batch(db, batch_id):
    rows = db.execute(
        "SELECT e.id,e.kind,e.payload FROM bot_work_event_links l JOIN bot_events e ON e.id=l.event_id "
        "WHERE l.batch_id=? ORDER BY e.seq", (batch_id,),
    ).fetchall()
    events = []
    for row in rows:
        payload = json.loads(row["payload"])
        event = {"event_id": row["id"], "kind": row["kind"]}
        if row["kind"] == "announcement":
            event.update(symbol=payload["symbol"], published_on=payload["published_on"], source_id=payload["source_id"])
        else:
            event.update(symbol=payload["condition"]["symbol"], price=payload["price"], price_as_of=payload["price_as_of"],
                         source=payload["source"])
        events.append(event)
    return events


def run_batch(db, run_id):
    return db.execute(
        "SELECT x.* FROM bot_work_event_runs r JOIN bot_work_event_batches x ON x.id=r.batch_id WHERE r.run_id=?", (run_id,),
    ).fetchone()


def finish_batch(service, db, claim, batch, action, *, verification, degraded):
    if action.kind not in {"continue_work", "wait", "finish_work"} or action.study is not None:
        raise BotError("subscription_scope", "订阅续跑仅能读取、分析并记录原工作", 403)
    work = claim["work"]
    stamp = now()
    count = work["continuation_count"] + 1
    text = action.text
    if action.kind == "continue_work":
        state = "queued"
        if count > claim["bot"]["spec"]["budget"]["continuation_limit"]:
            state = "paused"
            text += "\n\n已达到本次研究的连续执行上限，已有资料已保存。"
    elif not degraded and (verification or {}).get("status") == "complete" and db.execute(
        "SELECT 1 FROM bot_work_event_runs x JOIN bot_runs r ON r.run_id=x.run_id "
        "WHERE x.batch_id=? AND r.work_revision=? AND x.read_at IS NOT NULL", (batch["id"], work["revision"]),
    ).fetchone():
        state = "waiting_source"
        db.execute(
            "UPDATE bot_work_event_batches SET state='analyzed',analyzed_at=?,result_run_id=? WHERE id=?",
            (stamp, claim["run_id"], batch["id"]),
        )
        db.execute(
            "UPDATE bot_event_dispositions SET analyzed_at=COALESCE(analyzed_at,?) WHERE event_id IN "
            "(SELECT event_id FROM bot_work_event_links WHERE batch_id=?)", (stamp, batch["id"]),
        )
    else:
        state = "failed"
        text = (text + "\n\n" if text else "") + "这批订阅事件尚未完成核验，已有资料已保存。"
    db.execute("UPDATE bot_work_items SET state=?,outcome=?,continuation_count=?,updated_at=? WHERE id=?", (
        state, text, count, stamp, work["id"],
    ))
    db.execute("UPDATE job_runs SET status=?,finished_at=?,message=? WHERE id=?", (
        "degraded" if state == "failed" else "completed", stamp, text, claim["run_id"],
    ))
    db.execute("UPDATE bot_runs SET checkpoint=?,publication_state=? WHERE run_id=?", (
        encode({"event_batch": batch["id"], "action": action.model_dump(mode="json"), "verification": verification or {}}),
        "published" if state == "waiting_source" else "pending", claim["run_id"],
    ))
    service._event(db, claim["bot"]["id"], "work_updated", f"result:{claim['run_id']}", {
        "work_id": work["id"], "batch_id": batch["id"], "state": state,
    }, state="consumed")


def withdraw(db, *, responsibility_id=None, work_id=None):
    rows = db.execute(
        "SELECT * FROM bot_work_event_batches WHERE (responsibility_id=? OR work_id=?) AND state IN ('pending','attached')",
        (responsibility_id, work_id),
    ).fetchall()
    for row in rows:
        db.execute("UPDATE bot_work_event_batches SET state='withdrawn' WHERE id=?", (row["id"],))
        if row["state"] == "attached":
            stamp = now()
            db.execute(
                "UPDATE job_runs SET status='skipped',finished_at=?,error='工作订阅已结束' WHERE status='running' "
                "AND id IN (SELECT run_id FROM bot_work_event_runs WHERE batch_id=?)", (stamp, row["id"]),
            )
            db.execute(
                "UPDATE bot_work_items SET state='waiting_source',outcome='工作订阅已结束',updated_at=? "
                "WHERE id=? AND state IN ('active','queued')", (stamp, row["work_id"]),
            )


def end_work_subscriptions(db, work_id):
    db.execute(
        "UPDATE bot_responsibilities SET state='ended',revision=revision+1 WHERE state='active' AND id IN "
        "(SELECT responsibility_id FROM bot_work_subscriptions WHERE work_id=?)", (work_id,),
    )
    withdraw(db, work_id=work_id)
