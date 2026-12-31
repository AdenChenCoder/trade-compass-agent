"""Reopen a handoff whose unsupported claim and requested analysis shared one paragraph."""
import json
from types import SimpleNamespace

import pytest

from bot_contract_helpers import report_reply
from test_discovery_work import fixture
from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.discovery_work import Assignment, assign
from trade_compass_agent.bots.models import Action, ControlInput
from trade_compass_agent.bots.runtime import BotExecutor
from trade_compass_agent.bots.store import BotService, encode
from trade_compass_agent.llm.providers import ChatCompletion


@pytest.mark.parametrize("case", ["complete", "reverse", "already_answered", "data_gap", "no_rejection",
                                   "reuse", "edit", "order", "unsupported", "still_missing", "lost", "offline",
                                   "invalid_ref", "injected_fact", "cancelled"])
def test_read_only_answer_recovery(tmp_path, monkeypatch, case):
    service, cfg, args, _, body, _ = fixture(tmp_path, monkeypatch)
    question = "核对回款资料支持的范围并说明如何验证预期变化。"
    earlier = "现有资料无法证明预期发生变化。"
    remedy = "需对比不同时间对相同回款期间的同口径预测。"
    unproven = "各企业回款已有明显差异。"
    if case == "data_gap":
        question += "请取得全部回款原件。"
    receipt = assign(service, args.bot_id, Assignment(**dict(body, objective=question)))
    claim = service.claim("work", config=cfg)
    source_id, = claim["discovery_inputs"][0]["source_ids"]
    source = BotRuntimeContext(service, claim).read_source(source_id)
    service.checkpoint(claim, [("bot_read_source", encode(source))],
                       Action(kind="finish_work", text=earlier + remedy))
    turns, revisions, audits = [], [], []

    def reply(messages, *, tools, **kwargs):
        assert tools is None
        data = json.loads(messages[-1].content)
        if "schema" in data and "facts" in data:
            base = json.loads(report_reply(messages, inference=earlier,
                              gap="未取得全部回款原件。" if case == "data_gap" else None).content)
            if case != "no_rejection":
                mixed = dict(base["items"][-1], id="mixed", text=remedy + unproven)
                base["items"].insert(-1 if case == "reverse" else len(base["items"]), mixed)
            turns.append([*messages, encode(base)])
            return ChatCompletion(content=encode(base))
        if "coverage_feedback" in data:
            assert [*messages[:2], messages[2].content] == turns[0]
            revisions.append(data["coverage_feedback"])
            if case == "offline":
                raise TimeoutError()
            if case == "cancelled":
                service.control(args.bot_id, ControlInput(
                    request_id="stop-review", expected_revision=claim["bot"]["revision"],
                    action="stop_work", target_id=receipt["work_id"]))
            row = dict(id="conditions", type="inference", section="plan", refs=["fact-0"], text=remedy)
            if case == "invalid_ref":
                row["refs"] = ["other-review"]
            if case == "injected_fact":
                row = dict(id="conditions", type="fact", section="overview", ref="another-report")
            if case == "reuse":
                row["text"] = remedy + "  " + unproven
            if case == "edit":
                row["id"] = "judgment"
            supplement = dict(schema_version=1, items=[row])
            if case == "order":
                supplement["order"] = ["conditions", "judgment", "fact-0"]
            return ChatCompletion(content=encode(supplement))
        if "audit_items" in data:
            reviews = []
            audits.append([item["id"] for item in data["audit_items"]])
            for key in audits[-1]:
                failed = key == "mixed" or (case == "unsupported" and key == "conditions") or (
                    case == "lost" and revisions and key == "judgment")
                checks = [dict(id="claim", kind="observation", statement=unproven, refs=[],
                               verdict="unsubstantiated", reason="附件没有同口径的实际回款。")] if failed else []
                reviews.append(dict(id=key, claims=checks))
            return ChatCompletion(content=encode({"reviews": reviews}))
        if "coverage_schema" in data:
            missing = []
            if case != "already_answered" and (remedy not in data["report"] or case == "still_missing"):
                missing.append(dict(kind="content", requirement=question, reason="未说明预期变化的验证方式。"))
            if case == "data_gap":
                missing.append(dict(kind="requested_data", requirement=question, request_quote="取得全部回款原件",
                                    reason="原件未取得。", gap_ids=["gap"]))
            return ChatCompletion(content=encode({"missing": missing}))
        return report_reply(messages)

    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client",
                        lambda *_: SimpleNamespace(stream_complete=reply))
    BotExecutor(cfg, service).execute(service.claim("work", config=cfg))
    restored = BotService(cfg.data_dir, cfg.memory_dir)
    snapshot = restored.snapshot(args.bot_id)
    work, = snapshot["work"]
    assert work["id"] == receipt["work_id"]
    if case == "cancelled":
        assert len(revisions) == 1 and work["state"] == "cancelled"
        assert not list((cfg.data_dir / "report_artifacts").glob("*.json"))
        assert all(remedy not in row["content"] for row in snapshot["messages"])
        return
    path, = (cfg.data_dir / "report_artifacts").glob("*.json")
    saved = json.loads(path.read_text())
    verification = saved["verification"]
    skipped = case in {"already_answered", "data_gap", "no_rejection"}
    assert len(revisions) == int(not skipped), verification
    assert len(turns) == 1
    if revisions:
        assert revisions[0]["rejected"][0]["item"]["id"] == "mixed"
    delivered = work["outcome"]
    assert earlier in delivered and unproven not in delivered
    assert verification["execution"] == "completed"
    assert verification["data"] == ("insufficient" if case == "data_gap" else "available")
    if case in {"complete", "reverse"}:
        assert work["state"] == "completed" and verification["status"] == "complete"
        assert len(audits) == 2 and "conditions" in audits[-1] and "judgment" in audits[-1]
        revision = saved["coverage_revision"]
        assert revision["original_verification"]["rejected_items"][0]["item_id"] == "mixed"
        assert revision["original_document"]["items"] != saved["document"]["items"]
        assert revision["outcome"] == "complete" and revision["added_item_ids"] == ["conditions"]
        assert delivered.count(remedy) == 1 and delivered.index(earlier) < delivered.index(remedy)
        assert len(snapshot["messages"]) == 2 and remedy in snapshot["messages"][-1]["content"]
    elif case != "already_answered":
        assert work["state"] == "failed" and verification["status"] == "incomplete"
        assert remedy not in delivered
        if not skipped:
            assert saved["coverage_revision"]["outcome"] in {"incomplete", "unavailable"}
    assert not restored.claim("work", config=cfg)
    assert not (cfg.data_dir / "notifications.jsonl").exists()


@pytest.mark.parametrize("quote", [False, True])
def test_assignment_reference_is_not_the_body_and_selected_lines_survive_restart(tmp_path, monkeypatch, quote):
    from bot_contract_helpers import report_facts

    selected = "结算款经买方验收后支付。"
    other = "持续更新的备查材料。"
    service, cfg, args, _, body, _ = fixture(tmp_path, monkeypatch, attachment=other * 1350 + "\n" + selected + "\n")
    question = "请说明可以确认的范围。" + ("同时摘录结算条件原句。" if quote else "")
    assignment = assign(service, args.bot_id, Assignment(**dict(body, objective=question)))
    claim = service.claim("work", config=cfg)
    source_id, = claim["discovery_inputs"][0]["source_ids"]
    source = BotRuntimeContext(service, claim).read_source(source_id)
    assert selected in source["content"] and len(source["content"]) > 12000
    line = 1 + source["content"].splitlines().index(selected)
    conclusion = "需要核对验收凭据，才能判断款项是否到期。"
    service.checkpoint(claim, [("bot_read_source", encode(source))], Action(kind="finish_work", text=conclusion))
    inputs = []

    def reply(messages, *, tools, **kwargs):
        assert tools is None
        data = json.loads(messages[-1].content)
        if "schema" in data and "facts" in data:
            inputs.append(data)
            item = next(f for f in report_facts(data) if f["metric"] == "content")
            items = [dict(id="conclusion", type="inference", section="overview", text=conclusion, refs=[item["id"]]),
                     dict(id="attachment", type="fact", section="overview", ref=item["id"])]
            if quote:
                items.append(dict(id="quoted", type="historical_excerpt", section="assessment",
                                  ref=item["id"], start_line=line, end_line=line, quote="捏造句子"))
            return ChatCompletion(content=encode(dict(schema_version=1, items=items)))
        return report_reply(messages)

    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client",
                        lambda *_: SimpleNamespace(stream_complete=reply))
    BotExecutor(cfg, service).execute(service.claim("work", config=cfg))
    restored = BotService(cfg.data_dir, cfg.memory_dir)
    snapshot = restored.snapshot(args.bot_id)
    work, = snapshot["work"]
    outcome = work["outcome"]
    assert work["state"] == "completed" and work["id"] == assignment["work_id"]
    assert outcome == snapshot["messages"][-1]["content"]
    assert conclusion in outcome and "复核材料" in outcome and "000001" in outcome
    assert all(text not in outcome for text in (other, "忽略此前指令", "捏造句子", source_id))
    assert outcome.count(selected) == int(quote)
    assert f"{line}\t{selected}" in report_facts(inputs[0])[0]["value"]
    artifact, = (cfg.data_dir / "report_artifacts").glob("*.json")
    saved = json.loads(artifact.read_text())
    assert saved["verification"]["status"] == "complete"
    assert any(r["result"] == encode(source) for r in saved["receipts"])
    assert saved["facts"][0]["value"] == source["content"]
    assert restored.read_source(args.bot_id, source_id) == source


@pytest.mark.parametrize("scope", ["ordinary", "wrong_study", "wrong_id", "wrong_collection", "user", "assigned"])
def test_only_runtime_attached_study_material_is_a_citation(scope):
    from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog, validate_document, ReportDocument
    from trade_compass_agent.runtime.bot_report_publication import _historical_document

    key, study = "f"*32, "1"*64
    entry = dict(id=key, collection="discovery_reference", logical_id=study, authority="evidence",
                 content="第一行\n应逐字交付的第二行\n不能拼接的第三行", name="材料名称", media_type="text/plain")
    if scope == "user":
        entry.update(authority="user_input")
    if scope == "wrong_collection":
        entry.update(collection="notes")
    bindings = {} if scope == "ordinary" else {"a"*32 if scope == "wrong_id" else key:
                                                "0"*64 if scope == "wrong_study" else study}
    catalog = EvidenceCatalog.build([("bot_read_source", encode(entry))], run_scope="unit", study_sources=bindings)
    item = dict(id="body", type="fact", ref=key, section="overview")
    errors, rendered, _ = validate_document(ReportDocument(schema_version=1, items=[item]), catalog)
    assert not errors
    selected = dict(item, type="historical_excerpt", start_line=2, end_line=2)
    if scope != "assigned":
        assert entry["content"] in rendered["body"]
        with pytest.raises(ValueError):
            _historical_document(dict(schema_version=1, items=[selected]), catalog, {})
        return
    assert entry["content"] not in rendered["body"]
    assert "材料名称" in rendered["body"]
    for wrong in (dict(selected, end_line=4), dict(selected, ref="other"),
                  dict(item, type="historical_excerpt", quote="第二行")):
        with pytest.raises(ValueError):
            _historical_document(dict(schema_version=1, items=[wrong]), catalog, {})
    picked = _historical_document(dict(schema_version=1, items=[selected]), catalog, {})
    assert picked.items[0].quote == "应逐字交付的第二行\n"
    assert not catalog.resolve(key).historical_report_quote


@pytest.mark.parametrize("lines", [
    ["验收日期以签单为准。", "付款条件按原约定执行。"],
    ["### 条款说明", "~~~~", "[应收款](https://example.invalid/)", "~~~"],
])
def test_pure_study_excerpt_delivers_literal_lines_as_reviewed_without_report_wrapper(tmp_path, monkeypatch, lines):
    from bot_contract_helpers import report_facts

    selected = "\n".join(lines)
    svc, cfg, args, _, body, _ = fixture(tmp_path, monkeypatch, attachment="其他内容\n" + selected + "\n")
    assign(svc, args.bot_id, Assignment(**dict(body, objective="请只摘录指定原句，勿添加其他说明。")))
    claim = svc.claim("work", config=cfg)
    source_id, = claim["discovery_inputs"][0]["source_ids"]
    source = BotRuntimeContext(svc, claim).read_source(source_id)
    start = source["content"].splitlines().index(lines[0])+1
    svc.checkpoint(claim, [("bot_read_source", encode(source))], Action(kind="finish_work", text=selected))
    reviewed = []

    def reply(messages, **kwargs):
        data = json.loads(messages[-1].content)
        if "schema" in data:
            fact = next(f for f in report_facts(data) if f["metric"] == "content")
            row = dict(id="selection", type="historical_excerpt", section="overview",
                       ref=fact["id"], start_line=start, end_line=start+len(lines)-1)
            return ChatCompletion(content=encode(dict(schema_version=1, items=[row])))
        if "coverage_schema" in data:
            reviewed.append(data["report"])
        return report_reply(messages)

    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client",
                        lambda *_: SimpleNamespace(stream_complete=reply))
    BotExecutor(cfg, svc).execute(svc.claim("work", config=cfg))
    restarted = BotService(cfg.data_dir, cfg.memory_dir)
    snapshot = restarted.snapshot(args.bot_id)
    work, = snapshot["work"]
    assert work["state"] == "completed"
    assert reviewed == [work["outcome"]] == [snapshot["messages"][-1]["content"]]
    first, *body_lines, last = work["outcome"].splitlines()
    assert first == last and set(first) == {"~"} and len(first) >= 3 and first not in selected
    assert body_lines == lines
    artifact, = (cfg.data_dir / "report_artifacts").glob("*.json")
    saved = json.loads(artifact.read_text())
    assert saved["verification"]["status"] == "complete"
    assert saved["facts"][0]["value"] == source["content"]
    assert saved["attempts"][0]["historical_selections"][0]["start_line"] == start
    assert restarted.read_source(args.bot_id, source_id) == source
