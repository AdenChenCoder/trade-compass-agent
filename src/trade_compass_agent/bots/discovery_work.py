"""Owner-approved, one-way handoff from public judgments to ordinary read-only Bot work."""
from __future__ import annotations

import json
from uuid import uuid4

from pydantic import Field, StrictBool, model_validator

from trade_compass_agent.bots import discovery_review, discovery_settings, tracking
from trade_compass_agent.bots.models import Contract, SourceInput
from trade_compass_agent.bots.store import TEXT_SOURCE_LIMIT, BotError, encode
from trade_compass_agent.evaluation.discovery_followup import delivery_key, evidence, owner_key, source_receipts


class Assignment(Contract):
    request_id: str = Field(min_length=8, max_length=128)
    study_id: str = Field(pattern="^[a-f0-9]{64}$")
    expected_revision: int = Field(ge=0, strict=True)
    bot_revision: int = Field(ge=1, strict=True)
    settings_revision: int = Field(ge=1, strict=True)
    objective: str | None = Field(None, max_length=50000)
    work_id: str | None = Field(None, pattern="^[a-f0-9]{32}$")
    expected_work_revision: int | None = Field(None, ge=1, strict=True)
    follow_updates: StrictBool = False

    @model_validator(mode="after")
    def destination(self):
        if self.work_id:
            if self.objective is not None or self.expected_work_revision is None:
                raise ValueError("附入原工作需要当前工作版本，不能改写目标。")
        elif not (self.objective or "").strip() or self.expected_work_revision is not None:
            raise ValueError("新工作需写明希望核对的问题。")
        return self


def _eligible(db, work):
    return (work["state"] not in {"cancelled", "completed", "failed"} and
            tracking.context(tracking.work_plan(db, work)) is not None)


def destinations(service, bot_id):
    with service.connect() as db:
        db.execute("BEGIN")
        bot = service._bot(db, bot_id)
        revision, _ = discovery_settings._settings(db, bot_id)
        items = [dict(r) for r in db.execute(
            "SELECT bot_id,id,revision,state,title FROM bot_work_items WHERE bot_id=? "
            "AND state NOT IN ('completed','failed','cancelled') ORDER BY updated_at DESC", (bot_id,))]
        return dict(bot_revision=bot["revision"], settings_revision=revision,
                    work=[r for r in items if _eligible(db, r)])


def _shared(service, bot, settings, report):
    options = discovery_settings.Options.model_validate(settings.get("options", {}))
    return discovery_settings.report_shared(service, bot, options, report)


def _observation(key, receipt):
    result = receipt["result"]
    tool = receipt["tool"].split("/")[0]
    if receipt["subject"].startswith("CSI:"):
        from trade_compass_agent.evaluation.discovery_indices import description
        return [description(receipt), encode(result)]
    if tool == "pdf" and result.get("excerpt"):
        number = key.split("/pdf/", 1)[1].split("/")[0]
        pages = (f"第 {result['page']} 至 {result['through']} 页"
                 if result.get("page") and result.get("through") else "")
        return [f"留存公告节选　{number} {pages}", result["excerpt"]]
    from yaml import safe_dump
    label = discovery_review.KINDS.get(tool, tool)
    return [f"留存观测　{label}", safe_dump(result, allow_unicode=True, sort_keys=False).strip()]


def _source(service, db, bot_id, report_id, report, note):
    from trade_compass_agent.evaluation.discovery_claims import conflict

    proof = evidence(note, report)
    if note.get("source") and (proof or {}).get("status") != "observed":
        raise BotError("evidence_changed", "无法核对这条判断的留存依据。")
    ref = dict(report_id=report_id, study_id=delivery_key(report_id, note), day=report["day"])
    # User-visible quotations must be intelligible without internal event or receipt identifiers.
    lines = [f"{report['day']} · {note['subject']} · 待核实的历史判断"]
    if conflict(note, proof):
        lines.append("该判断的数值或比较口径与来源存在分歧，需核对原始依据。")
    if note.get("members"):
        lines.append("原观察样本　" + "、".join(note["members"]))
    for key, label in (("benchmark", "比较基准"), ("hypothesis", "假设"), ("parent", "复查的观察日"),
                       ("method", "方法"), ("finding", "原判断"), ("invalidate", "反证条件"),
                       ("revisit", "复查日期"), ("above", "上破"), ("below", "下破")):
        if note.get(key) is not None:
            lines.append(f"{label}　{note[key]}")
    seen = set()
    refs = list((proof or {}).get("citations", []))
    if note.get("benchmark") and note["action"] == "alert":
        from trade_compass_agent.evaluation.discovery_native_comparison import review_pairs, supports_alert
        selected = next(((raw, pair) for raw, pair in zip(report.get("comparisons", []), review_pairs(report), strict=True)
                         if supports_alert(note, pair)), None)
        if not selected or not proof:
            raise BotError("evidence_changed", "无法核对比较双方的留存依据，请查看当日研究。")
        raw, pair = selected
        if pair.get("relative_label"):
            lines.append("原研究判断　" + pair["relative_label"])
        lines.extend(["盈利机制　" + pair["mechanism"], "相对判断　" + pair["judgment"],
                      "额外风险　" + pair["downside"], "比较失效条件　" + pair["invalidate"]])
        for index in raw["evidence"]:
            action = report["actions"][index]
            seen.add(action["key"])
            lines.append("比较资料　" + action["receipt"]["subject"])
            lines.extend(_observation(action["key"], action["receipt"]))
        refs.extend(pair["citations"])
    for citation in refs:
        key = citation["key"]
        if key not in seen:
            action = report["actions"][citation["index"]]
            lines.append(f"引用资料　{citation['subject']} · {citation['as_of']}")
            lines.extend(_observation(key, action["receipt"]))
            seen.add(key)
    if not proof:
        lines.append("这条记录没有直接引文。")
    else:
        for key, receipt in source_receipts(note, report["day"], report["actions"]).items():
            if key not in seen:
                if note.get("members") and not receipt["subject"].startswith("CSI:"):
                    lines.append("样本资料　" + receipt["subject"])
                lines.extend(_observation(key, receipt))
    text = "\n".join(lines)
    label = f"{note['subject']} · {report['day']} 待复核判断"
    sources = []
    # One versioned assignment may span many filings. Keep every byte and bind every part to it.
    offset = 0
    while offset < len(text):
        end = min(offset + TEXT_SOURCE_LIMIT, len(text))
        if end < len(text):
            boundary = text.rfind("\n", offset, end) + 1
            if boundary > offset:
                end = boundary
        suffix = f" · 第 {len(sources)+1} 部分" if len(text) > TEXT_SOURCE_LIMIT else ""
        name = label + suffix if len(label + suffix) <= 200 else f"{report['day']} 待复核判断{suffix}"
        sources.append(SourceInput(name=name, collection="discovery_reference", logical_id=ref["study_id"],
                                   content=text[offset:end]))
        offset = end
    ids = service._store_sources(db, bot_id, service._prepare_sources(sources), announce=False)
    return dict(**ref, source_ids=ids)


def _start(service, db, bot, request, decision):
    """The only instruction is the owner's objective. External evidence gets a separate source."""
    bot_id = bot["id"]
    key = "research-work:" + uuid4().hex
    text = request.objective.strip()
    instruction = SourceInput(name="用户消息", content=text, collection="conversation", logical_id=key)
    ids = service._store_sources(db, bot_id, service._prepare_sources([instruction]), announce=False)
    event_id = service._event(db, bot_id, "user_message", key, dict(
        content=text, source_ids=ids, work_id=None, discovery_origin=request.study_id), state="consumed")
    work_id = service._new_work(db, bot_id, decision["subject"] + " · 研究复核", text, event_id=event_id)
    service._event(db, bot_id, "work_plan", "plan:" + event_id, dict(
        work_id=work_id, plan=text, hop_count=1, root_event_id=event_id, parent_event_id=event_id, read_only=True,
    ), state="consumed")
    service._publish(db, bot, "input:" + event_id, "user", text, source_ids=ids, work_id=work_id)
    return work_id, 1


def _key(work_id, revision, study_id):
    return f"discovery-input:{work_id}:{revision}:{study_id}"


def assign(service, bot_id, request: Assignment):
    payload = dict(op="discovery_work", bot_id=bot_id, request=request.model_dump())
    with service.connect(write=True) as db:
        bot = service._bot(db, bot_id)
        if prior := service._command(db, request.request_id, payload):
            return prior
        _, state = discovery_review._load(service, db, bot_id)
        version, settings = discovery_settings._settings(db, bot_id)
        if (bot["revision"] != request.bot_revision or version != request.settings_revision
                or not discovery_review._active(bot, state)):
            raise BotError("inactive", "研究权限或版本已变化，请刷新后核对。")
        record = next(((identity, report, n) for identity, report in discovery_review._native_studies(bot_id, state)
                       for n in report["decisions"] if delivery_key(identity, n) == request.study_id), None)
        if not record:
            raise BotError("not_found", "找不到这条研究判断。", 404)
        identity, report, note = record
        control = state.get("followup_controls", {}).get(owner_key(note), {})
        current = next(n for _, r in discovery_review._native_studies(bot_id, state)
                       for n in r["decisions"] if owner_key(n) == owner_key(note))
        if (current != note or note["action"] == "close" or control.get("state", "active") != "active"
                or request.expected_revision != control.get("revision", 0) or not _shared(service, bot, settings, report)):
            raise BotError("stale_scope", "判断已更新、已接管或授权范围已变化，请核对最新记录。")
        if request.work_id:
            work = service._owned(db, "bot_work_items", bot_id, request.work_id)
            service._revision(work, request.expected_work_revision)
            if not _eligible(db, work):
                raise BotError("not_read_only", "只能附到这位 Bot 尚未结束的只读研究。")
            work_id, revision = work["id"], work["revision"]
            if db.execute("SELECT 1 FROM bot_events WHERE bot_id=? AND dedupe_key=?",
                          (bot_id, _key(work_id, revision, request.study_id))).fetchone():
                raise BotError("attached", "这条判断已附到该工作。")
        else:
            work_id, revision = _start(service, db, bot, request, note)
        reference = _source(service, db, bot_id, identity, report, note)
        # Running work must not receive a new input half-way through a turn.
        service._event(db, bot_id, "discovery_input", _key(work_id, revision, request.study_id), dict(
            **reference, work_id=work_id, work_revision=revision, follow_updates=request.follow_updates,
            track=owner_key(note), control_revision=request.expected_revision, bot_revision=bot["revision"],
            settings_revision=version, global_revision=state.get("control_revision", 0),
        ), state="deferred" if request.work_id else "consumed")
        result = dict(work_id=work_id, revision=revision, study_id=request.study_id, created=not request.work_id)
        service._remember(db, request.request_id, payload, result)
    service.flush_outbox()
    return result


def require_read(db, claim):
    """A proposed result does not show that the worker saw the approved attachment."""
    sources = {s for row in claim["discovery_inputs"] for s in row["source_ids"]}
    seen = db.execute(
        "SELECT e.source_id FROM bot_evidence_reads e JOIN bot_runs r ON r.run_id=e.run_id "
        "WHERE r.bot_id=? AND r.work_id=? AND r.work_revision=?",
        (claim["bot"]["id"], claim["work"]["id"], claim["work"]["revision"]),
    )
    missing = sources.difference(row[0] for row in seen)
    if missing:
        raise BotError("missing_reference", "请先读取本工作尚未核对的判断资料 " + "、".join(sorted(missing)), 422)


def attach_at_claim(service, db, bot, work):
    """Only an already approved execution can receive another judgment. Never schedule a new run."""
    bot_id = bot["id"]
    rows = db.execute(
        "SELECT id,state,payload FROM bot_events WHERE bot_id=? AND kind='discovery_input' "
        "AND json_extract(payload,'$.work_id')=? AND json_extract(payload,'$.work_revision')=? ORDER BY seq",
        (bot_id, work["id"], work["revision"])).fetchall()
    if not rows:
        return []
    attached = []
    for row in rows:
        if row["state"] == "deferred":
            db.execute("UPDATE bot_events SET state='consumed' WHERE id=?", (row["id"],))
        attached.append(json.loads(row["payload"]))
    subscriptions = {r["track"]: r for r in attached if r.get("follow_updates")}
    if not subscriptions:
        return attached
    version, settings = discovery_settings._settings(db, bot_id)
    try:
        _, state = discovery_review._load(service, db, bot_id)
    except BotError:
        return attached
    if not discovery_review._active(bot, state):
        return attached
    for identity, report in reversed(list(discovery_review._native_studies(bot_id, state))):
        for note in report["decisions"]:
            track = owner_key(note)
            origin = subscriptions.get(track)
            if not origin or note["day"] <= origin["day"]:
                continue
            control = state.get("followup_controls", {}).get(track, {})
            if (origin["bot_revision"] != bot["revision"] or origin["settings_revision"] != version
                    or origin["control_revision"] != control.get("revision", 0)
                    or origin["global_revision"] != state.get("control_revision", 0)
                    or control.get("state", "active") != "active" or note.get("parent") != origin["day"]
                    or not _shared(service, bot, settings, report)
                    or (evidence(note, report) or {}).get("status") != "observed"):
                subscriptions.pop(track)
                continue
            key = _key(work["id"], work["revision"], delivery_key(identity, note))
            if db.execute("SELECT 1 FROM bot_events WHERE bot_id=? AND dedupe_key=?", (bot_id, key)).fetchone():
                subscriptions.pop(track)
                continue
            try:
                source = _source(service, db, bot_id, identity, report, note)
            except BotError as exc:
                if exc.code != "evidence_changed":
                    raise
                subscriptions.pop(track)
                continue
            record = dict(origin, **source)
            service._event(db, bot_id, "discovery_input", key, record, state="consumed")
            attached.append(record)
            subscriptions[track] = record
    return attached
