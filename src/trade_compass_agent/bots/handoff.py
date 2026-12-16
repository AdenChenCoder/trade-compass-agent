"""Bind a conversational decision to human inputs and existing task records."""
from __future__ import annotations

import json


def user_inputs(db, event, references):
    from trade_compass_agent.bots.store import BotError

    wanted = {ref.removeprefix("input:") for ref in references}
    if not wanted:
        return []
    if not event or event["kind"] != "user_message":
        raise BotError("invalid_task_context", "这项工作没有可引用的用户对话", 422)
    marks = ",".join("?" for _ in wanted)
    rows = db.execute(
        f"SELECT id,payload FROM bot_events WHERE bot_id=? AND kind='user_message' AND seq<=? "
        f"AND id IN ({marks}) ORDER BY seq", (event["bot_id"], event["seq"], *wanted),
    ).fetchall()
    if len(rows) != len(wanted):
        raise BotError("invalid_task_context", "这项工作引用了无法核对的对话内容")
    inputs = [{"event_id": row["id"], **json.loads(row["payload"])} for row in rows]
    if any(item.get("taint") == "external" for item in inputs):
        raise BotError("invalid_task_context", "外部资料不能作为用户交办")
    return inputs


def offer_inputs(db, event, action):
    from trade_compass_agent.bots.store import BotError

    if not event or event["kind"] != "user_message":
        raise BotError("follow_up_scope", "只在当前用户对话中建议后续研究", 403)
    related = user_inputs(db, event, action.related_inputs)
    subject = action.offered_research.subject.strip()
    if not subject or not any(subject in item["content"] for item in [*related, event["payload"]]):
        raise BotError("invalid_task_context", "跟进建议需要对应本次讨论的对象")
    return related


def offered_research(db, event):
    if not event or event["kind"] != "user_message":
        return None
    payload = event["payload"]
    if not payload.get("attention_id"):
        return None
    row = db.execute(
        "SELECT payload,answer,resolution FROM bot_attentions WHERE id=? AND bot_id=? "
        "AND kind='question' AND state='resolved' AND json_type(payload,'$.research_offer')='object'",
        (payload["attention_id"], event["bot_id"]),
    ).fetchone()
    answer = payload.get("current_reply", payload["content"])
    if not row or row["answer"] != answer or json.loads(row["resolution"] or "{}").get("decision") != "answer":
        return None
    return {"id": payload["attention_id"], **json.loads(row["payload"])["research_offer"]}


def work_named_by_user(db, bot_id, event, reference, proposed_id):
    if not reference or not event or event["kind"] != "user_message":
        return False
    label = reference.quote.strip()
    text = event["payload"].get("current_reply", event["payload"]["content"])
    if not label or label not in text:
        return False
    rows = db.execute(
        "SELECT id,revision,title,objective FROM bot_work_items "
        "WHERE bot_id=? AND state NOT IN ('cancelled','completed')", (bot_id,),
    ).fetchall()
    matches = [row for row in rows if label.casefold() in (row["title"] + "\n" + row["objective"]).casefold()]
    return len(matches) == 1 and matches[0]["id"] == proposed_id and matches[0]["revision"] == reference.revision
