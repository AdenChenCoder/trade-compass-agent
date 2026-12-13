"""Publish a weekly review from the primary Bot's own recorded evidence."""
from __future__ import annotations

import json
import math
import re
from collections import Counter
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from trade_compass_agent.bots.close_review import CLOSE_TIME, LABEL, _prior
from trade_compass_agent.bots.models import ResponsibilitySpec
from trade_compass_agent.bots.orders import OrderCardPayload
from trade_compass_agent.bots.premarket import market_now, scheduled_primary, workbench_delivery_enabled
from trade_compass_agent.bots.premarket_activity import _complete, markdown_label, study_changes, verified_study
from trade_compass_agent.bots.store import BotError, digest, encode
from trade_compass_agent.data.corporate_calendar import SHANGHAI
from trade_compass_agent.ops.trading_calendar import prev_trading_day
from trade_compass_agent.portfolio.simulator import JsonPaperPortfolio
from trade_compass_agent.runtime.bot_report_publication import read_owned_publication
from trade_compass_agent.runtime.workflows.inspection import receipt_path

_KIND = "weekly_publication"
_PENDING = "weekly_pending"
_PREVIEW = 6
_QUIET_SESSIONS = 20
_TERMINAL = {"completed": "", "degraded": "本次周度策略分析部分完成。", "failed": "本次周度策略分析未完成。",
             "timed_out": "本次周度策略分析超时。"}
_STRATEGY_STEP = "agent_strategy_review"


def _week(at):
    year, week, _ = at.isocalendar()
    return f"{year}-W{week:02d}"


def _utc(at):
    return at.astimezone(timezone.utc).isoformat()


def enqueue(db, *, run_id, cutoff):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bot_owner_settings'").fetchone():
        return
    bot = scheduled_primary(db, "local")
    if bot is None or not workbench_delivery_enabled(db, "weekly"):
        return
    key = f"weekly-review:local:{_week(cutoff)}"
    if db.execute("SELECT 1 FROM bot_events WHERE kind=? AND dedupe_key=? AND state!=?", (_KIND, key, "withdrawn")).fetchone():
        return
    payload = {"run_id": run_id, "cutoff": cutoff.isoformat(), "session_id": bot["main_session_id"]}
    db.execute(
        "INSERT OR IGNORE INTO bot_events(id,bot_id,kind,dedupe_key,payload,created_at,state) VALUES(?,?,?,?,?,?,?)",
        (uuid4().hex, bot["id"], _KIND, key, encode(payload), _utc(cutoff), _PENDING),
    )


def flush(service):
    """Run under the existing publication lock. Older workers ignore this event state."""
    at = market_now()
    with service.connect() as db:
        pending = db.execute(
            "SELECT e.* FROM bot_events e JOIN bots b ON b.id=e.bot_id AND b.owner_id=? "
            "WHERE e.kind=? AND e.state=? AND COALESCE(json_extract(e.payload,'$.retry_at'),'')<=? ORDER BY e.seq LIMIT 20",
            (service.owner_id, _KIND, _PENDING, _utc(at)),
        ).fetchall()
    for event in pending:
        payload = json.loads(event["payload"])
        try:
            _deliver(service, event, payload, at)
        except (OSError, ValueError):
            attempts = payload.get("attempts", 0) + 1
            payload.update(attempts=attempts, retry_at=_utc(at + timedelta(seconds=min(300, 2 ** min(attempts, 8)))))
            with service.connect(write=True) as db:
                db.execute("UPDATE bot_events SET payload=? WHERE id=? AND state=?",
                           (encode(payload), event["id"], _PENDING))


def _deliver(service, event, payload, at):
    delivery = dict(event)
    delivery["id"], delivery["session_id"] = event["dedupe_key"], payload["session_id"]
    run_id = payload["run_id"]
    cutoff = datetime.fromisoformat(payload["cutoff"])
    with service.connect(write=True) as db:
        session = service.sessions.load(delivery["session_id"])
        prior = next((message for message in session.messages if message.message_id == delivery["id"]), None) if session else None
        if prior and (prior.metadata or {}).get("weekly_run_id") != run_id:
            raise ValueError("Weekly review has a different origin")
        if prior is None:
            bot = scheduled_primary(db, service.owner_id)
            allowed = (bot and (bot["id"], bot["main_session_id"]) == (event["bot_id"], delivery["session_id"])
                       and _week(at) == _week(cutoff) and workbench_delivery_enabled(db, "weekly"))
            run = db.execute(
                "SELECT status FROM job_runs WHERE id=? AND job_id='weekly' AND trigger='scheduler'", (run_id,),
            ).fetchone()
            if not allowed or not run or run["status"] not in _TERMINAL:
                db.execute("UPDATE bot_events SET state='withdrawn' WHERE id=?", (event["id"],))
                return
            caps = json.loads(bot["spec"])["capabilities"]
            text = _review(service, db, bot["id"], cutoff, caps["portfolio_readonly"])
            if status := _TERMINAL[run["status"]]:
                text += f"\n\n{status}"
            text += f"\n\n[查看本次周度任务](/jobs/weekly/workspace?run={run_id})"
            service._materialize_publication(delivery, {"role": "assistant", "content": text,
                "weekly_run_id": run_id, "weekly_cutoff": cutoff.isoformat(), "bot_id": bot["id"]})
        db.execute("UPDATE bot_events SET state='consumed' WHERE id=?", (event["id"],))
        service._event(db, event["bot_id"], "message_published", f"published:{delivery['id']}",
                       {"message_id": delivery["id"], "run_id": run_id}, state="consumed")


def _review(service, db, bot_id, cutoff, portfolio_allowed):
    start = cutoff - timedelta(days=7)
    since, until = _utc(start), _utc(cutoff)
    lines = ["## 周末回顾", f"{start:%m-%d %H:%M} 至 {cutoff:%m-%d %H:%M}（上海时间）",
             "### 判断变化", *_judgments(service, db, bot_id, since, until), "### 模拟交易执行"]
    lines.extend(_orders(service, db, bot_id, start, cutoff) if portfolio_allowed else ["主模拟账户读取权限未开启。"])
    lines.extend(["### 长期职责", *_responsibilities(db, bot_id, cutoff)])
    return "\n\n".join(lines)


def read_report(service, bot_id, run_id):
    """Read the published strategy body linked from this Bot's weekly history."""
    missing = BotError("weekly_review_not_found", "找不到这次周度回顾", 404)
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,200}", run_id):
        raise missing
    with service.connect() as db:
        bot = service._bot(db, bot_id)
        record = db.execute(
            "SELECT e.dedupe_key, j.status, s.data_json FROM bot_events e JOIN job_runs j "
            "ON j.id=json_extract(e.payload,'$.run_id') "
            "LEFT JOIN step_runs s ON s.run_id=j.id AND s.step_id='workflow' AND s.status='completed' "
            "WHERE e.bot_id=? AND e.kind=? AND e.state='consumed' "
            "AND json_extract(e.payload,'$.session_id')=? "
            "AND j.id=? AND j.job_id='weekly' AND j.trigger='scheduler'",
            (bot_id, _KIND, bot["main_session_id"], run_id),
        ).fetchone()
    if record is None or record["status"] not in _TERMINAL:
        raise missing
    session = service.sessions.load(bot["main_session_id"])
    if session is None or not any(
        message.message_id == record["dedupe_key"] and message.role == "assistant"
        and (message.metadata or {}).get("weekly_run_id") == run_id
        and (message.metadata or {}).get("bot_id") == bot_id
        for message in session.messages
    ):
        raise missing

    status = record["status"]
    report = None
    if status in {"completed", "degraded"}:
        try:
            report = _strategy_body(service, run_id, record["data_json"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise BotError("weekly_review_unavailable", "本次周度策略正文暂时无法读取", 409) from exc
    return {"status": status, "report": report}


def _strategy_body(service, run_id, workflow_json):
    run_directory = service.data_dir / "workflow_runs" / run_id
    path = receipt_path(run_directory, _STRATEGY_STEP)
    if not path.resolve().is_relative_to(service.data_dir.resolve() / "workflow_runs" / run_id):
        raise ValueError("Weekly strategy receipt path is invalid")
    receipt = json.loads(path.read_text(encoding="utf-8"))
    if receipt["step_id"] != _STRATEGY_STEP:
        raise ValueError("Unexpected weekly step")
    output = receipt["output"]
    if isinstance(output, str):
        output = json.loads(output)
    data = output["data"]
    verification, body = data["verification"], data["analysis"]
    workflow = json.loads(workflow_json)
    if (not isinstance(body, str) or not body.strip() or workflow["run_id"] != run_id
            or workflow["workflow_id"] != "weekend_review" or workflow["analysis"] != body
            or workflow["verification"]["steps"][_STRATEGY_STEP] != verification):
        raise ValueError("Weekly strategy body differs from the saved run result")
    proof = read_owned_publication(service.data_dir, verification, run_id)
    if (proof["verification"] != {key: value for key, value in verification.items()
                                  if key not in {"artifact_id", "artifact_sha256", "run_id"}}
            or not isinstance(proof["published_document"], dict)):
        raise ValueError("Weekly strategy verification differs from its saved evidence")
    return body


def _close_proof(service, row):
    if row["evidence_state"] != "validated":
        raise ValueError("Unverified close record")
    content = json.loads(service._read_verified(row))
    verification = json.loads(row["verification"] or "{}")
    proof = read_owned_publication(service.data_dir, verification, row["run_id"])
    if (not _complete(verification) or not _complete(proof["verification"]) or proof["close_text"] != content
            or proof["close_judgment"] != json.loads(row["judgment"])
            or proof["close_assessment_confirmation"] != proof["close_judgment"]["assessment"]):
        raise ValueError("Close review differs from its evidence")
    return proof["close_judgment"]["assessment"]


def _judgments(service, db, bot_id, since, until):
    closes = db.execute(
        """SELECT a.*,c.responsibility_id,c.responsibility_revision,c.day,c.state,c.judgment,c.verification,
                  c.version AS judgment_version,w.objective
           FROM bot_close_checks c JOIN bot_responsibilities d ON d.id=c.responsibility_id
           LEFT JOIN bot_work_items w ON w.id=c.work_id AND w.bot_id=d.bot_id
           LEFT JOIN job_runs j ON j.id=c.result_run_id
           LEFT JOIN bot_artifacts a ON a.id=c.artifact_id AND a.bot_id=d.bot_id AND a.work_id=w.id AND a.run_id=j.id
           WHERE d.bot_id=? AND COALESCE(j.finished_at,c.started_at)>=? AND COALESCE(j.finished_at,c.started_at)<?
           ORDER BY c.day DESC,c.responsibility_id""", (bot_id, since, until),
    )
    entries, gaps = [], 0
    for row in closes:
        if row["state"] in {"incomplete", "missed", "queued"}:
            gaps += 1
        if row["state"] != "changed":
            continue
        try:
            after = LABEL[_close_proof(service, row)]
            previous = _prior(db, service, row)
            if previous is None or previous["version"] + 1 != row["judgment_version"]:
                raise ValueError("Missing preceding judgment")
            before = LABEL[_close_proof(service, previous)]
            if before == after:
                raise ValueError("Unchanged judgment")
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            gaps += 1
            continue
        label = markdown_label(row["objective"][:100])
        entries.append(f"- {row['day']} · {label} · [{before}（第 {previous['version']} 版）](#bot-artifact-{previous['id']})"
                       f" → [{after}（第 {row['judgment_version']} 版）](#bot-artifact-{row['id']})")

    studies = db.execute(
        """SELECT a.*,j.status AS run_status FROM bot_artifacts a JOIN job_runs j ON j.id=a.run_id
           WHERE a.bot_id=? AND a.kind='study' AND j.finished_at>=? AND j.finished_at<?
           ORDER BY j.finished_at DESC,a.id""", (bot_id, since, until),
    )
    for row in studies:
        try:
            study = verified_study(service, row) if row["run_status"] == "completed" and row["evidence_state"] == "validated" else None
            if not study:
                gaps += 1
                continue
            changes, limitation = study_changes(db, service, row, study)
        except (OSError, KeyError, ValueError, AttributeError, TypeError):
            gaps += 1
            continue
        if limitation:
            gaps += 1
        if changes:
            entries.append(f"- [{markdown_label(row['title'])} · 第 {row['revision']} 版](#bot-artifact-{row['id']})\n" +
                           "\n".join(changes[:3]) + ("\n  - 其余变化见原成果。" if len(changes) > 3 else ""))
    lines = entries[:_PREVIEW] or ["本期已核验记录中没有可报告的判断变化。"]
    if gaps:
        lines.append(f"另有 {gaps} 条复查或研究结果待核实或暂无法比较。")
    if len(entries) > _PREVIEW:
        lines.append(f"其余 {len(entries) - _PREVIEW} 项变化可在工作记录中查看。")
    return lines


def _trade_time(trade):
    return trade.timestamp.replace(tzinfo=SHANGHAI) if trade.timestamp.tzinfo is None else trade.timestamp


def _orders(service, db, bot_id, start, cutoff):
    ledger = service.data_dir / "paper_trades.jsonl"
    ledger_exists = ledger.is_file()
    try:
        trades = [trade for trade in JsonPaperPortfolio(ledger).trades
                  if start <= _trade_time(trade) < cutoff]
    except (OSError, ValueError, KeyError, TypeError):
        return ["主模拟账本暂时无法读取，本期执行情况待核实。"]
    by_id = {trade.trade_id: trade for trade in trades}
    occurrences = Counter(trade.trade_id for trade in trades)
    counts, notes, matched = Counter(), [], set()
    rows = db.execute(
        """SELECT id,payload,payload_sha256,resolution FROM bot_attentions WHERE bot_id=? AND kind='order_card'
           AND json_extract(resolution,'$.approved_at')<?
           AND (json_extract(resolution,'$.approved_at')>=? OR json_extract(resolution,'$.resolved_at')>=?)
           ORDER BY json_extract(resolution,'$.approved_at') DESC,id""", (bot_id, _utc(cutoff), _utc(start), _utc(start)),
    )
    for row in rows:
        link = f"[确认记录](#bot-attention-{row['id']})"
        try:
            approval = json.loads(row["resolution"])
            state = approval["status"] if (approval.get("resolved_at") or "") < _utc(cutoff) else "waiting_price"
            card = OrderCardPayload.model_validate_json(row["payload"])
            if card.bot_id != bot_id or digest(json.loads(row["payload"])) != row["payload_sha256"]:
                raise ValueError("Different approved card")
            trade = by_id.get(approval.get("trade_id"))
            if state == "executed":
                if not trade or occurrences[trade.trade_id] != 1 or trade.trade_id in matched:
                    raise ValueError("Missing or duplicate ledger fill")
                if (trade.symbol, trade.account.value, trade.side, trade.quantity) != (card.symbol, card.account, card.side, card.quantity):
                    raise ValueError("Different execution scope")
                matched.add(trade.trade_id)
                delta = Decimal(str(trade.price)) - Decimal(str(card.reference_price))
                in_band = card.price_min <= trade.price <= card.price_max
                band = "区间内" if in_band else "超出你同意的价格区间 · 请核对"
                if not in_band:
                    counts["outside"] += 1
                notes.append(f"- {card.symbol} · 成交 {trade.price} 元/股 · 较卡片参考价 {delta:+f} 元/股 · {band} · {link}")
            elif state in {"expired", "withdrawn", "rejected"}:
                labels = {"expired": "到期未成交", "withdrawn": "已撤销", "rejected": "执行未通过"}
                notes.append(f"- {card.symbol} · {labels[state]} · {link}")
            elif state != "waiting_price":
                raise ValueError("Unknown execution outcome")
        except (ValueError, KeyError, TypeError):
            state = "unverified"
            notes.append(f"- 订单与账本待核对 · {link}")
        counts[state] += 1
    labels = {"executed": "已核对成交", "expired": "到期未成交", "withdrawn": "已撤销", "rejected": "执行未通过",
              "waiting_price": "截至回顾时仍未结算", "unverified": "待核对", "outside": "超出你同意的价格区间"}
    numbers = "、".join(f"{label} {counts[key]} 笔" for key, label in labels.items() if counts[key])
    summary = ("主模拟账本文件缺失，本期成交总数待核实。" if not ledger_exists and counts["unverified"]
               else f"本期主模拟账本记有 {len(trades)} 笔成交。")
    if numbers:
        summary += f"已同意的订单：{numbers}。"
    if len(trades) > len(matched):
        unmatched = [trade for trade in trades if trade.trade_id not in matched]
        available = [trade for trade in unmatched if trade.requested_price and math.isfinite(trade.requested_price)
                     and trade.requested_price > 0 and math.isfinite(trade.price)]
        summary += f"另有 {len(unmatched)} 笔未与本 Bot 的订单卡片对照"
        summary += f"，其中 {len(available)} 笔有账本记录的委托价。" if available else "，缺少可对照的委托价。"
        for trade in sorted(available, key=_trade_time, reverse=True):
            delta = Decimal(str(trade.price)) - Decimal(str(trade.requested_price))
            if delta:
                notes.append(f"- {markdown_label(trade.symbol)} · 成交 {trade.price} 元/股 · 较账本记录委托价 {delta:+f} 元/股")
    if len(notes) > _PREVIEW:
        return [summary, *notes[:_PREVIEW], f"其余 {len(notes) - _PREVIEW} 笔订单见原确认记录。"]
    return [summary, *notes]


def _responsibilities(db, bot_id, cutoff):
    sessions = []
    before = cutoff.date() + timedelta(days=cutoff.time() >= CLOSE_TIME)
    for _ in range(_QUIET_SESSIONS):
        before = prev_trading_day(before)
        sessions.append(before.isoformat())
    recent = set(sessions)
    quiet, unproven, active = [], 0, 0
    for row in db.execute("SELECT * FROM bot_responsibilities WHERE bot_id=? AND state='active' AND created_at<? ORDER BY id",
                          (bot_id, _utc(cutoff))):
        active += 1
        duty = ResponsibilitySpec.model_validate_json(row["spec"])
        stable = None
        if duty.trigger.kind == "close_review":
            checks = db.execute(
                "SELECT c.day,c.state,c.version FROM bot_close_checks c LEFT JOIN job_runs j ON j.id=c.result_run_id "
                "WHERE c.responsibility_id=? AND c.responsibility_revision=? AND c.day>=? AND c.day<=? "
                "AND COALESCE(j.finished_at,c.started_at)<?",
                (row["id"], row["revision"], sessions[-1], sessions[0], _utc(cutoff)),
            ).fetchall()
            if {check["day"] for check in checks if check["version"] is not None
                    and check["state"] in {"baseline", "unchanged", "changed"}} == recent:
                stable = len({check["version"] for check in checks}) == 1 and all(check["state"] != "changed" for check in checks)
        elif duty.trigger.kind == "announcement":
            stable = _announcement_stability(db, row, sessions, cutoff)
        if stable is None:
            unproven += 1
        elif stable:
            description = "结论一致" if duty.trigger.kind == "close_review" else "公告观察未发现新增"
            quiet.append(f"- {markdown_label(duty.objective[:120])} · 连续 {_QUIET_SESSIONS} 个交易日{description}，可考虑降低复查频率或结束。")
    lines = quiet[:_PREVIEW] or (["本期没有达到连续核验条件的调整建议。"] if active else ["暂无长期职责。"])
    if len(quiet) > _PREVIEW:
        lines.append(f"另有 {len(quiet) - _PREVIEW} 项职责达到同一条件，可在长期职责中查看。")
    if unproven:
        lines.append(f"另有 {unproven} 项职责缺少足够的连续核对记录，暂无法判断是否长期无变化。")
    return lines


def _announcement_stability(db, duty, sessions, cutoff):
    oldest = datetime.fromisoformat(sessions[-1]).date()
    window_start = _utc(datetime.combine(oldest, time.min, SHANGHAI))
    observed, changed, gaps = set(), False, False
    for item in db.execute(
        """SELECT e.created_at,d.observed_at,d.outcome FROM bot_event_dispositions d
           JOIN bot_events e ON e.id=d.event_id AND e.bot_id=?
           WHERE d.responsibility_id=? AND d.responsibility_revision=? AND e.created_at>=? AND e.created_at<?""",
        (duty["bot_id"], duty["id"], duty["revision"], window_start, _utc(cutoff)),
    ):
        day = datetime.fromisoformat(item["created_at"]).astimezone(SHANGHAI).date().isoformat()
        if day in sessions:
            if item["observed_at"] and item["outcome"] in {"announcement_unchanged", "announcement_added"}:
                observed.add(day)
            changed |= item["outcome"] == "announcement_added"
            gaps |= item["outcome"] == "observation_gap"
    return None if gaps or observed != set(sessions) else not changed
