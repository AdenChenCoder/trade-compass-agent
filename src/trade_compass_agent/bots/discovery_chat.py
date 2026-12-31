"""Bind a user's reference at enqueue time, independently of model latency."""
import json
import re

from trade_compass_agent.bots.discovery_review import (
    ResearchControl, _active, _control_followup, _load, native_reviews,
)
from trade_compass_agent.bots.store import BotError

# Only a routing hint. Neither a keyword nor an assistant message grants authority.
CUES = {"pause": ("暂停", "暂缓", "先停", "先别跟", "先放一放"),
        "resume": ("恢复", "继续跟", "重新跟", "接着跟"),
        "takeover": ("接管", "我来", "我自己跟")}
INTENT = """仅判断用户本轮是否明确要求立刻控制一条已有的主动研究跟踪。只输出 JSON。
控制请求必须返回 {"kind":"pause"|"resume"|"takeover","hypothesis":字符串或null}。
暂时停止用 pause，恢复用 resume，明确由用户接管、Bot 不再跟踪用 takeover。
hypothesis 必须逐字摘取用户指定的完整研究主题，不含操作、证券代码或泛称“跟踪”。
即使有证券代码也不能忽略主题。仅指定代码或仅用指代时填 null。
这条指紧邻的研究判断。若未给出唯一目标也只判操作，不猜目标。
对象由本机独立匹配，不猜测省略的对象。指代冲突或包含多个对象时返回 {"kind":"discuss"}。
讨论、引用、假设性说法、提问、否定、附条件、多个要求、仅修改提醒、全局开关、交易、
其他工作或不能确定意图均返回 {"kind":"discuss"}。"""


CODE = re.compile(r"(?<!\d)\d{6}(?!\d)(?:\.[A-Z]{2})?", re.I)


def _code_only(text, kind):
    """A missing model extraction cannot authorize dropping a qualifier."""
    rest, count = CODE.subn("", text)
    if count != 1:
        return False
    for cue in CUES[kind]:
        if cue in rest:
            rest = rest.replace(cue, "", 1)
            break
    return bool(re.fullmatch(r"(?:[\s，。！？、,.!请的把先]|跟踪|研究|假设)*", rest))


def _multiple_alerts(messages):
    """Only count delivered siblings in this run of related assistant messages."""
    last = messages[-1].metadata
    series = last.get("research_series") or {}
    if not series.get("id"):
        return False
    for i in range(len(messages)-2, -1, -1):
        message = messages[i]
        meta = message.metadata
        if (message.role != "assistant" or meta.get("discovery_study") != last["discovery_study"]
                or not meta.get("research_series") or meta.get("attention_id")):
            break
        if meta["research_series"].get("id") == series["id"]:
            return True
    return False


def bind(service, db, bot, request):
    if (request.sources or request.task_context or request.work_id or request.reply_to_question
            or request.specialist_id or request.specialist_mentions):
        return {}
    text = request.content
    if not any(word in text for words in CUES.values() for word in words):
        return {}
    _, state = _load(service, db, bot["id"])
    if not state or not state.get("native_research"):
        return {}
    from trade_compass_agent.bots.discovery_settings import review_scope
    reviews = native_reviews(bot["id"], state, {}, scope=review_scope(service, db, bot))
    notes = [n for r in reviews for n in r["decisions"] if n.get("control") or n.get("tracking_blocked")]
    if not notes:
        return {}
    codes = set(CODE.findall(text.upper()))
    named = [n for n in notes if n.get("hypothesis") and n["hypothesis"] in text]
    if codes or named:
        matches = [n for n in (named or notes) if not codes or codes <= {n["subject"], n["subject"][:6]}]
        if not matches and not named and not any(n["subject"][:6] == code[:6] for code in codes for n in notes):
            return {}
    elif any(word in text for word in ("这条", "这项", "这个", "刚才那条", "上一条")):
        session = service.sessions.get(bot["main_session_id"])
        last = session.messages[-1] if session and session.messages else None
        ref = None
        if last and last.role == "assistant":
            if last.metadata.get("discovery_study"):
                if _multiple_alerts(session.messages):
                    return {"followup_target": {}}
                ref = (last.message_id or "").removeprefix("research-")
            elif last.metadata.get("controlled_followup"):
                ref = last.metadata["controlled_followup"]
        matches = [n for n in notes if n["id"] == ref]
        if not ref and not any(word in text for word in ("跟踪", "研究", "假设")):
            return {}
    else:
        return {}
    target = {}
    if len(matches) == 1 and matches[0].get("control"):
        note, = matches
        target = dict(active=_active(bot, state), global_revision=state.get("control_revision", 0),
                      study_id=note["id"], expected_revision=note["control"]["revision"],
                      subject=note["subject"], hypothesis=note.get("hypothesis"))
    return {"followup_target": target}


def classify(review, config, payload, cancelled):
    # The bound target may predate a revocation. Only commit needs its contents.
    text = payload["content"]
    try:
        result = review(config, {"用户本轮": text}, INTENT, cancelled, require_complete=True)
    except ValueError:
        return "unclear"
    if result == {"kind": "discuss"}:
        return None
    if not isinstance(result, dict) or set(result) != {"kind", "hypothesis"}:
        return "unclear"
    kind, named = result["kind"], result["hypothesis"]
    if not isinstance(kind, str) or not any(word in text for word in CUES.get(kind, ())):
        return "unclear"
    target = payload["followup_target"]
    if target:
        title = target.get("hypothesis")
        if named is None:
            if (title and title in text) or (CODE.search(text) and not _code_only(text, kind)):
                return "mismatch"
        elif not isinstance(named, str) or not named or named not in text or named != title:
            return "mismatch"
    return kind


def commit(service, db, claim, kind):
    """Called in the transaction that consumes the message and publishes the receipt."""
    event = claim.get("event") or {}
    bot = claim["bot"]
    if claim["purpose"] != "coordinate" or claim.get("work") or event.get("kind") != "user_message":
        raise BotError("scope_violation", "只有本人在主对话中可以控制跟踪。", 403)
    service.require_internal_authority(db, claim)
    row = db.execute("SELECT e.payload FROM bot_events e JOIN bot_runs r ON r.event_id=e.id AND r.bot_id=e.bot_id "
                     "WHERE e.id=? AND e.bot_id=? AND e.kind='user_message' AND e.state='processing' "
                     "AND r.run_id=? AND r.purpose='coordinate'", (event["id"], bot["id"], claim["run_id"])).fetchone()
    payload = json.loads(row[0]) if row else {}
    if payload != event.get("payload") or "followup_target" not in payload:
        raise BotError("scope_violation", "原消息无法核实。", 403)
    target = payload["followup_target"]
    if kind == "mismatch":
        return "未改变跟踪。请核对证券代码和研究主题后再试。", {}
    if kind not in CUES or not any(word in payload["content"] for word in CUES[kind]):
        return "未改变跟踪。请明确要暂停、恢复还是由你接管。", {}
    if not target:
        return "还未改变跟踪。你指的是哪一条？请带上证券代码、假设名称和要执行的操作。", {}
    current, state = _load(service, db, bot["id"])
    if not target["active"] or not _active(current, state) or state.get("control_revision", 0) != target["global_revision"]:
        return "主动研究状态已改变或暂不可用，未改变单条跟踪。", {}
    request = ResearchControl(action=kind, request_id=event["id"], study_id=target["study_id"],
                              expected_revision=target["expected_revision"])
    try:
        _control_followup(service, db, current, state, request)
    except BotError as exc:
        if exc.code not in {"revision_conflict", "not_available"}:
            raise
        return "该判断已变化或当前不支持此操作，未改变跟踪。请查看最新研究记录。", {}
    label = target["subject"] + (" " + target["hypothesis"] if target.get("hypothesis") else "")
    result = {"pause": "已暂停跟踪和待发提醒", "resume": "已恢复跟踪，将从下一次观察继续复查",
              "takeover": "已由你接管，Bot 不再跟踪或提醒"}[kind]
    return f"{label}，{result}。", {"controlled_followup": target["study_id"]}
