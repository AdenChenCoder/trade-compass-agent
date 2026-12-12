"""One-time, user-approved research across Bot seats."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta
from uuid import uuid4

from pydantic import Field

from trade_compass_agent.bots.models import Contract

from trade_compass_agent.bots import cascades
from trade_compass_agent.bots.delegation_artifacts import read_bound, verified
from trade_compass_agent.bots.store import BotError, encode, now
from trade_compass_agent.concurrency import atomic_write
from trade_compass_agent.runtime.bot_report_publication import persist_publication, read_owned_publication

REVIEW = "delegation_review"
QUEUED = "delegation_queued"
ACTIVE = "delegation_active"
WAITING = "waiting_specialist"

INTENT = (
    '只返回 JSON {"delegate":true,"market_data":false,"web_research":false} 或 {"delegate":false}。'
    "只有当前用户直接要求将一项具体、一次性的只读研究交给给出的专员席位才返回 true。"
    "从点名的旧报告摘录原句、核对报告记载或确认该报告缺少什么，都是具体的只读任务。"
    "判断是否已交办，资料可能不足不影响委派，后续由专员保留缺口。"
    "讨论如何委派、引述资料、请求交易、持续监控、修改设置或规则，以及要求多个席位都返回 false。"
    "分别判断两类公开来源：用户明确要求公开行情时才将 market_data 设为 true，"
    "明确要求公开网页、公告或网络资料时才将 web_research 设为 true。"
    "只用随附资料或已核验成果时两项均为 false，即使要核对的事实可能需要更多资料。"
)

MENTION_INTENT = (
    INTENT
    + "专员由用户在编辑器中选定。选中仅提供任务对象，本身不表示委托。"
    "把“核对附件里的审批状态”这类直接指令视为交办，即使原文没有专员姓名或委派等字样。"
    "只有打招呼、询问席位能力或谈到某位专员时，返回 delegate=false。"
)

MENTIONS_PLAN = (
    "你是牛来的委派规划步骤。结合原文判断用户是否明确交办了一次性的只读研究，"
    "并判断每项工作交给哪位已点名的 Bot。同一个名字出现多次只表示引用，"
    "任务可以是零项、一项或多项，是否拆分取决于用户表达的意图。汇报或发回结论属于原任务。"
    "讨论、打招呼、询问能力、需要澄清、持续监控、交易和写操作交回原对话处理。"
    "每项任务引用原文中可完整描述该项工作的连续片段，保留适用于该项工作的报告要求，"
    "包括用户指定的回答顺序、限定资料和交付内容。不改写、不添加指令。"
    "仅在该项引用明确要求读取公开行情或公开网页时分别开启相应来源。"
    '仅返回 JSON：{"tasks":[{"specialist_id":"已点名的 ID","quote":"原文片段",'
    '"market_data":false,"web_research":false}]}。不需要委派时返回 {"tasks":[]}。'
)


class Assignment(Contract):
    specialist_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    quote: str = Field(min_length=1, max_length=50000)
    market_data: bool = False
    web_research: bool = False


class DelegationPlan(Contract):
    tasks: list[Assignment]


ARTIFACT_REFERENCE = re.compile(r"#bot-artifact-([0-9a-f]{32})(?![0-9a-zA-Z])")
_EXCLUSIVE_READ = (
    r"(?:^|[。！!？?；;，,\r\n])\s*(?:(?:请|本次|这次)\s*){0,2}"
    r"[只仅](?:使用|用|读(?:取)?|查阅|查看|查|看|参考|依据|根据)\s*"
)
_BOUND_ARTIFACT_ONLY = re.compile(
    _EXCLUSIVE_READ + r"(?:本次|当前|这份|该份|该|此|上述)?(?:已核验的?|获批的?|指定的?)?"
    r"(?:原报告|旧报告|报告|成果|资料)?\s*[：:]?\s*$"
)
_APPROVED_SOURCES_ONLY = re.compile(_EXCLUSIVE_READ + r"(?:已核验|已批准|获批)的?(?:成果|报告|资料)\s*(?=$|[。！!？?；;，,\r\n])")
_ATTACHMENTS_ONLY = re.compile(
    _EXCLUSIVE_READ + r"(?:随附的?资料|所附的?(?:资料|文件|附件)|附件)(?!\s*(?:和|及|与|或|、))"
)
_EXCLUSIVE_PUBLIC_READ = re.compile(
    _EXCLUSIVE_READ + r"(?P<source>公开行情|公开网页)\s*(?=$|[。！!？?；;，,\r\n])"
)
_PUBLIC_SOURCES = {"公开行情": "market_data", "公开网页": "web_research"}


def artifact_only_request(text: str) -> bool:
    """Recognize an explicit exclusive scope bound to a workbench report reference."""
    references = tuple(ARTIFACT_REFERENCE.finditer(text))
    return bool(references and (
        _APPROVED_SOURCES_ONLY.search(text)
        or any(_BOUND_ARTIFACT_ONLY.search(text[:reference.start()]) for reference in references)
    ))


def _public_scope_limit(text: str) -> set[str]:
    """Apply clear user restrictions independently of the model's proposed sources."""
    if _ATTACHMENTS_ONLY.search(text) or artifact_only_request(text):
        return set()
    allowed = set(_PUBLIC_SOURCES.values())
    for match in _EXCLUSIVE_PUBLIC_READ.finditer(text):
        allowed.intersection_update({_PUBLIC_SOURCES[match["source"]]})
    return allowed


def _public_scope_conflicts(scope: dict) -> bool:
    enabled = {name for name in _PUBLIC_SOURCES.values() if scope[name]}
    return bool(enabled and enabled - _public_scope_limit(scope["objective"]))


def direct_request(claim):
    event = claim.get("event")
    return (
        claim["purpose"] == "coordinate" and claim["bot"]["is_primary"]
        and claim["bot"]["lifecycle"] == "active" and event is not None
        and event["kind"] == "user_message" and claim["taint"] != "external"
        and not any(event["payload"].get(key) for key in ("attention_id", "work_id", "task_context"))
    )


def candidates(service, claim):
    if not direct_request(claim):
        return []
    return [bot for bot in service.list() if not bot["is_primary"] and bot["lifecycle"] == "active"]


def propose(service, claim, specialist_id, *, market_data=False, web_research=False):
    request = claim["event"]["payload"]["content"]
    propose_plan(service, claim, [Assignment(
        specialist_id=specialist_id, quote=request, market_data=market_data, web_research=web_research,
    )])


def propose_plan(service, claim, tasks):
    with service.connect(write=True) as db:
        if not service._valid(db, claim) or not direct_request(claim):
            raise BotError("stale_run", "当前请求已失效，请重新交办。")
        service.require_internal_authority(db, claim)
        main = service._bot(db, claim["bot"]["id"])
        event = claim["event"]
        original = event["payload"]["content"]
        keys = [(task.specialist_id, task.quote) for task in tasks]
        if not tasks or len(set(keys)) != len(keys) or any(not task.quote.strip() or task.quote not in original for task in tasks):
            raise BotError("invalid_delegation_scope", "委派范围需要与原消息一致，请重新说明要交办的内容。", 422)
        base = f"delegation:{event['id']}"
        for index, task in enumerate(tasks):
            key = base if index == 0 else f"{base}:{index}"
            attention_id, created = _propose_assignment(service, db, claim, main, event, key, task)
            if created:
                result = f"result:{claim['run_id']}" if index == 0 else f"result:{claim['run_id']}:{index}"
                service._publish(db, main, result, "assistant",
                                 "请确认要交给 Bot 的研究和资料。", attention_id=attention_id)
        db.execute("UPDATE job_runs SET status='completed',finished_at=? WHERE id=?", (now(), claim["run_id"]))
        db.execute("UPDATE bot_events SET state='consumed' WHERE id=?", (event["id"],))


def _propose_assignment(service, db, claim, main, event, dedupe_key, task):
    specialist_id = task.specialist_id
    request = task.quote
    market_data, web_research = task.market_data, task.web_research
    specialist = service._bot(db, specialist_id)
    mention = event["payload"].get("specialist")
    mentions = event["payload"].get("specialist_mentions", [])
    if (mention and mention["id"] != specialist_id) or (mentions and not any(item["id"] == specialist_id for item in mentions)):
        raise BotError("specialist_changed", "本次委派只能交给你选中的专员")
    if not main["is_primary"] or specialist["is_primary"] or specialist["lifecycle"] != "active":
        raise BotError("specialist_unavailable", "专员席位已变更，请重新交办。")
    source_ids = list(event["payload"]["source_ids"])
    artifact_ids = list(dict.fromkeys(ARTIFACT_REFERENCE.findall(request)))
    public_limit = _public_scope_limit(request) & _public_scope_limit(event["payload"]["content"])
    artifacts = []
    for artifact_id in artifact_ids:
        record = verified(service, db, main["id"], artifact_id)
        artifacts.append({key: value for key, value in record.items() if key != "content"})
    for source_id in dict.fromkeys(re.findall(r"(?<![0-9a-z])[0-9a-f]{32}(?![0-9a-z])", request)):
        if source_id not in artifact_ids and source_id not in source_ids and db.execute(
            "SELECT 1 FROM bot_sources WHERE id=? AND bot_id=? AND collection!='conversation'", (source_id, main["id"])
        ).fetchone():
            source_ids.append(source_id)
    sources = []
    for source_id in source_ids:
        row = service._owned(db, "bot_sources", main["id"], source_id)
        if row["media_type"].startswith("image/"):
            raise BotError("delegation_source_unavailable", "这次委派含有图片。请先补充可核对的文字资料。", 422)
        service._read_verified(row)
        sources.append({key: row[key] for key in ("id", "name", "sha256")})
    root_hop = event["payload"].get("hop_count", 0)
    scope = {
        "specialist_id": specialist["id"], "specialist_name": specialist["spec"]["name"],
        "specialist_revision": specialist["revision"], "main_revision": main["revision"],
        "objective": request, "sources": sources,
        **({"artifacts": artifacts} if artifacts else {}),
        "root_event_id": event["id"], "hop_count": root_hop + 1,
        "market_data": market_data and "market_data" in public_limit and specialist["spec"]["capabilities"]["market_data"],
        "web_research": web_research and "web_research" in public_limit and specialist["spec"]["capabilities"]["web_research"],
    }
    attention_id, _, created = service._insert_attention(
        db, main, work_id=None, run_id=claim["run_id"], kind="delegation",
        dedupe_key=dedupe_key, title=f"委派给{scope['specialist_name']}",
        question="同意后，专员将按以下范围研究，并在此对话汇报核验结果。",
        choices=[], evidence_refs=source_ids, payload_dict={"delegation": scope},
    )
    return attention_id, created


def _read_source(service, db, main_id, binding):
    row = service._owned(db, "bot_sources", main_id, binding["id"])
    if row["sha256"] != binding["sha256"]:
        raise BotError("source_changed", "委派资料已改变，请重新确认。")
    return {
        **{key: row[key] for key in ("id", "name", "sha256", "media_type")},
        "authority": "evidence", "content": service._read_verified(row),
    }


def approve(service, db, main, attention_id, proposal):
    scope = proposal["delegation"]
    if _public_scope_conflicts(scope):
        raise BotError("delegation_scope_changed", "确认卡片中的公开来源超出原委托范围，请按原范围重新交办。")
    specialist = service._bot(db, scope["specialist_id"])
    if (not main["is_primary"] or main["lifecycle"] != "active" or specialist["is_primary"]
            or specialist["lifecycle"] != "active" or main["revision"] != scope["main_revision"]
            or specialist["revision"] != scope["specialist_revision"]):
        raise BotError("specialist_changed", "委派席位或权限已有变化，请重新交办。")
    for binding in scope["sources"]:
        try:
            _read_source(service, db, main["id"], binding)
        except (OSError, UnicodeError) as exc:
            raise BotError("delegation_source_unavailable", "委派资料暂时无法读取，请重新附上原始资料。") from exc
    for binding in scope.get("artifacts", []):
        read_bound(service, db, main["id"], binding)
    if not 1 <= scope["hop_count"] < cascades.MAX_HOPS:
        raise BotError("cascade_stopped", cascades.STOPPED_MESSAGE)
    stamp = now()
    seconds = min(bot["spec"]["budget"]["run_seconds"] for bot in (main, specialist))
    deadline = (datetime.fromisoformat(stamp) + timedelta(seconds=seconds)).isoformat()
    root = scope["root_event_id"]
    main_work = service._new_work(db, main["id"], f"{scope['specialist_name']}的研究", scope["objective"], event_id=root)
    handoff = service._event(db, specialist["id"], "delegation_assignment", f"delegation:{attention_id}", {
        "delegation_id": attention_id, "root_event_id": root, "parent_event_id": root,
        "hop_count": scope["hop_count"], "source_ids": [source["id"] for source in scope["sources"]],
        **({"artifact_ids": [item["id"] for item in scope["artifacts"]], "taint": "external"} if scope.get("artifacts") else {}),
    }, state="consumed")
    child_work = service._new_work(db, specialist["id"], "受托研究", scope["objective"], event_id=handoff)
    db.execute("UPDATE bot_work_items SET state=? WHERE id=?", (WAITING, main_work))
    db.execute("UPDATE bot_work_items SET state=? WHERE id=?", (QUEUED, child_work))
    db.execute(
        "INSERT INTO bot_delegations(id,main_bot_id,specialist_bot_id,main_work_id,child_work_id,deadline,scope,state) "
        "VALUES(?,?,?,?,?,?,?,'pending')",
        (attention_id, main["id"], specialist["id"], main_work, child_work, deadline, encode(scope)),
    )
    return {"delegation_id": attention_id, "work_id": main_work}


def for_child(db, work_id):
    row = db.execute("SELECT * FROM bot_delegations WHERE child_work_id=?", (work_id,)).fetchone()
    return dict(row) if row else None


def original_request(service, claim):
    with service.connect() as db:
        row = db.execute(
            "SELECT json_extract(event.payload, '$.content') AS content FROM bot_delegations d "
            "JOIN bot_events event ON event.id=json_extract(d.scope, '$.root_event_id') AND event.bot_id=d.main_bot_id "
            "WHERE d.child_work_id=? AND d.specialist_bot_id=? AND event.kind='user_message'",
            (claim["work"]["id"], claim["bot"]["id"]),
        ).fetchone()
    return row["content"] if row else None


def for_work(db, work_id):
    return db.execute("SELECT id FROM bot_delegations WHERE child_work_id=? OR main_work_id=?", (work_id, work_id)).fetchone()


def _eligibility(service, db, row, stamp):
    if row["state"] != "pending":
        return row["state"]
    main = service._bot(db, row["main_bot_id"])
    specialist = service._bot(db, row["specialist_bot_id"])
    scope = json.loads(row["scope"])
    if _public_scope_conflicts(scope):
        return "changed"
    states = dict(db.execute("SELECT id,state FROM bot_work_items WHERE id IN (?,?)", (row["main_work_id"], row["child_work_id"])))
    if states[row["main_work_id"]] != WAITING or states[row["child_work_id"]] == "cancelled":
        return "stopped"
    if (not main["is_primary"] or specialist["is_primary"] or main["lifecycle"] != "active"
            or specialist["lifecycle"] != "active" or main["revision"] != scope["main_revision"]
            or specialist["revision"] != scope["specialist_revision"]):
        return "changed"
    if row["deadline"] <= stamp:
        return "timed_out"
    if states[row["child_work_id"]] == "failed":
        return "execution_failed"
    if states[row["child_work_id"]] == "paused":
        return "incomplete"
    return "pending"


def eligible(service, db, row, stamp):
    return _eligibility(service, db, row, stamp) == "pending"


def read_source(service, claim, source_id):
    with service.connect() as db:
        if not service._valid(db, claim):
            raise BotError("stale_run", "这次委派已停止或失效。")
        row = for_child(db, claim["work"]["id"])
        binding = next((source for source in json.loads(row["scope"])["sources"] if source["id"] == source_id), None)
        if binding:
            return _read_source(service, db, row["main_bot_id"], binding)
        # Public material fetched during this same assignment may be restored after a checkpoint.
        fetched = db.execute(
            "SELECT 1 FROM bot_evidence_reads e JOIN bot_runs r ON r.run_id=e.run_id "
            "JOIN bot_sources s ON s.id=e.source_id AND s.bot_id=r.bot_id "
            "WHERE e.source_id=? AND r.work_id=? AND s.collection='external'",
            (source_id, row["child_work_id"]),
        ).fetchone()
        if fetched:
            return service.read_source(row["specialist_bot_id"], source_id)
        raise BotError("delegation_source_scope", "这份资料不在委派授权范围内。", 403)


def read_artifact(service, claim, artifact_id):
    with service.connect() as db:
        if not service._valid(db, claim):
            raise BotError("stale_run", "这次委派已停止或失效。")
        row = for_child(db, claim["work"]["id"])
        binding = next((item for item in json.loads(row["scope"]).get("artifacts", []) if item["id"] == artifact_id), None)
        if binding is None:
            raise BotError("delegation_artifact_scope", "这份成果不在委派授权范围内。", 403)
        record = read_bound(service, db, row["main_bot_id"], binding)
        if not service._valid(db, claim):
            raise BotError("stale_run", "这次委派已停止或失效。")
        return {**record, "authority": "evidence", "verified_artifact": True}


MESSAGES = {
    "verified": "专员已完成研究，可以查看核验后的报告。",
    "incomplete": "专员未能完成核验，本次没有可交付的报告。",
    "missing_evidence": "专员缺少完成核对所需的资料，本次没有可交付的报告。",
    "execution_failed": "专员研究执行失败，本次没有可交付的报告。",
    "stopped": "这项专员研究已停止。",
    "changed": "委派席位或权限已有变化，本次研究已结束。",
    "timed_out": "这项专员研究已超时，本次没有可交付的报告。",
}


def _settle(service, db, row, state, *, run_id=None, artifact_id=None, missing_items=()):
    stamp = now()
    if not db.execute(
        "UPDATE bot_delegations SET state=?,result_run_id=?,result_artifact_id=? WHERE id=? AND state='pending'",
        (state, run_id, artifact_id, row["id"]),
    ).rowcount:
        return
    message = MESSAGES[state]
    terminal = "completed" if state == "verified" else "cancelled" if state in {"stopped", "changed"} else "failed"
    db.execute(
        "UPDATE bot_work_items SET state=?,outcome=?,updated_at=? WHERE id IN (?,?)",
        (terminal, message, stamp, row["main_work_id"], row["child_work_id"]),
    )
    db.execute(
        "UPDATE job_runs SET status='skipped',finished_at=?,error=? WHERE status='running' "
        "AND id IN (SELECT run_id FROM bot_runs WHERE work_id=?)",
        (stamp, message, row["child_work_id"]),
    )
    main = service._bot(db, row["main_bot_id"])
    scope = json.loads(row["scope"])
    receipt = {"state": state, "specialist_name": scope["specialist_name"]}
    if artifact_id:
        receipt["artifact_id"] = artifact_id
    if state == "missing_evidence" and missing_items:
        receipt["missing_items"] = list(missing_items)
    original = scope["root_event_id"]
    returned_from = db.execute("SELECT origin_event_id FROM bot_work_items WHERE id=?", (row["child_work_id"],)).fetchone()[0]
    service._event(db, main["id"], "delegation_result", f"delegation-result:{row['id']}", {
        **receipt, "work_id": row["main_work_id"], "root_event_id": original,
        "parent_event_id": returned_from, "hop_count": scope["hop_count"] + 1,
    }, state="consumed")
    service._publish(db, main, f"delegation-result:{row['id']}", "assistant", message,
                     work_id=row["main_work_id"], delegation_receipt=receipt,
                     **({"artifact_id": artifact_id} if artifact_id else {}))


def reconcile(service, db, stamp):
    rows = db.execute(
        "SELECT d.* FROM bot_delegations d JOIN bots b ON b.id=d.main_bot_id WHERE b.owner_id=? AND d.state='pending'",
        (service.owner_id,),
    ).fetchall()
    for row in rows:
        state = _eligibility(service, db, row, stamp)
        if state != "pending":
            _settle(service, db, row, state)



def persist_report(data_dir, claim, publication, check_active):
    publication.artifact["delegation"] = {"work_id": claim["work"]["id"], "bot_id": claim["bot"]["id"]}
    publication.artifact["delegation_report"] = publication.text
    return persist_publication(data_dir, publication, check_active=check_active)


def _read_publication(service, verification, run_id, work_id, bot_id):
    publication = read_owned_publication(service.data_dir, verification, run_id)
    if publication["delegation"] != {"work_id": work_id, "bot_id": bot_id}:
        raise ValueError("different specialist assignment")
    return publication


def _verified_publication(service, verification, run_id, work_id, bot_id):
    if verification.get("status") != "complete":
        raise ValueError("incomplete specialist report")
    publication = _read_publication(service, verification, run_id, work_id, bot_id)
    if (publication["verification"]["status"] != "complete" or not publication["published_document"]
            or not isinstance(publication["delegation_report"], str) or not publication["delegation_report"].strip()):
        raise ValueError("invalid specialist report")
    return publication


def _verified_inputs(service, db, row, publication):
    bindings = json.loads(row["scope"]).get("artifacts", [])
    if not bindings:
        return True
    receipts = [json.loads(receipt["result"]) for receipt in publication.get("receipts", [])
                if receipt["tool"] == "bot_read_artifact"]
    for binding in bindings:
        try:
            original = read_bound(service, db, row["main_bot_id"], binding)
        except BotError:
            return False
        if not any(receipt == {**original, "authority": "evidence", "verified_artifact": True} for receipt in receipts):
            return False
    return True


def _missing_items(service, row, run_id, action, verification):
    from trade_compass_agent.runtime.report_coverage import DelegationCoverageReview, UnmetData

    objective = json.loads(row["scope"])["objective"]
    if action.kind == "ask_user" and verification is None:
        quotes = action.requested_data_quotes
    elif action.kind == "finish_work" and verification:
        try:
            publication = _read_publication(service, verification, run_id, row["child_work_id"], row["specialist_bot_id"])
            verdict = publication["verification"]
            if verdict["execution"] != "completed" or verdict["data"] != "insufficient":
                return []
            gaps = {finding["item_id"] for finding in verdict["findings"]
                    if finding["category"] == "data" and finding["code"] == "declared_gap"}
            review = DelegationCoverageReview.model_validate(publication["review"])
            quotes = [item.requirement if item.requirement in item.request_quote else item.request_quote
                      for item in review.missing if isinstance(item, UnmetData)
                      and item.request_quote in objective and set(item.gap_ids) <= gaps]
        except (OSError, ValueError, TypeError, KeyError):
            return []
    else:
        return []
    # Only the original user's literal requirements can cross this boundary.
    return list(dict.fromkeys(quote for quote in quotes if quote.strip() and len(quote) <= 160 and quote in objective))[:6]


def finish(service, db, claim, action, verification, *, degraded):
    row = for_child(db, claim["work"]["id"])
    run_id = claim["run_id"]
    specialist = row["specialist_bot_id"]
    work_id = row["child_work_id"]
    artifact_id = None
    if verification and verification.get("execution") in {"failed", "incomplete", "interrupted"}:
        state = "execution_failed"
    elif action.kind in {"ask_user", "wait"} or (verification and verification.get("data") == "insufficient"):
        state = "missing_evidence"
    else:
        state = "incomplete"
    if action.kind == "finish_work" and not degraded and verification:
        try:
            publication = _verified_publication(service, verification, run_id, work_id, specialist)
        except (OSError, ValueError, TypeError, KeyError):
            pass
        else:
            if not _verified_inputs(service, db, row, publication):
                db.execute("UPDATE job_runs SET status='degraded',finished_at=?,message=? WHERE id=?",
                           (now(), MESSAGES["missing_evidence"], run_id))
                _settle(service, db, row, "missing_evidence", run_id=run_id)
                return
            text = publication["delegation_report"]
            artifact_id = uuid4().hex
            main = row["main_bot_id"]
            relative = f"bots/{main}/artifacts/{artifact_id}.json"
            content = encode(text)
            atomic_write(service.data_dir / relative, content)
            sources = json.loads(row["scope"])["sources"]
            db.execute("INSERT INTO bot_artifacts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
                artifact_id, main, row["main_work_id"], run_id, 1, f"{claim['bot']['spec']['name']}的研究",
                "delegation_report", relative, hashlib.sha256(content.encode()).hexdigest(),
                "validated", encode([source["id"] for source in sources]), now(),
            ))
            db.execute("INSERT INTO bot_workflow_reports VALUES(?,?,?,?)", (run_id, work_id, artifact_id, encode(verification)))
            state = "verified"
    db.execute("UPDATE job_runs SET status=?,finished_at=?,message=?,artifact=? WHERE id=?",
               ("completed" if artifact_id else "degraded", now(), MESSAGES[state], artifact_id, run_id))
    missing_items = _missing_items(service, row, run_id, action, verification) if state == "missing_evidence" else ()
    _settle(service, db, row, state, artifact_id=artifact_id, run_id=run_id, missing_items=missing_items)


def read_report(service, db, bot_id, artifact_id):
    service._bot(db, bot_id)
    row = db.execute(
        "SELECT a.*,r.verification,d.child_work_id,d.specialist_bot_id "
        "FROM bot_delegations d JOIN bot_artifacts a ON a.id=d.result_artifact_id "
        "AND a.bot_id=d.main_bot_id AND a.work_id=d.main_work_id AND a.run_id=d.result_run_id "
        "JOIN bot_workflow_reports r ON r.run_id=a.run_id AND r.work_id=d.child_work_id AND r.artifact_id=a.id "
        "WHERE d.main_bot_id=? AND d.state='verified' AND a.id=? AND a.kind='delegation_report' AND a.evidence_state='validated'",
        (bot_id, artifact_id),
    ).fetchone()
    if not row:
        raise BotError("not_found", "找不到这份研究成果", 404)
    record = dict(row)
    try:
        verified = _verified_publication(service, json.loads(record.pop("verification")), record["run_id"],
                                         record.pop("child_work_id"), record.pop("specialist_bot_id"))["delegation_report"]
        content = json.loads(service._read_verified(record))
        if content != verified:
            raise ValueError("changed report")
    except (BotError, OSError, ValueError, TypeError, KeyError) as exc:
        raise BotError("delegation_report_unavailable", "报告暂时无法通过校验。", 409) from exc
    return {**record, "content": content}
