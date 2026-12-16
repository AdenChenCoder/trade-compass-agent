"""Exercise specialist consent, checked evidence and the main conversation."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from bot_contract_helpers import report_reply
from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.models import (
    Action, ControlInput, CreateBot, MessageInput, ResolveAttentionInput, SourceInput,
)
from trade_compass_agent.bots.runtime import BotExecutor
from trade_compass_agent.bots.store import BotError, BotService, digest, encode
from trade_compass_agent.config import AppConfig, LLMConfig, NotificationConfig
from trade_compass_agent.llm.providers import ChatCompletion
from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog
from trade_compass_agent.web import bots_api
from trade_compass_agent.web.app import create_app

QUESTION = "请把这次核对委派给上市公司复核席，只根据附件说明派息方案的审批状态。"
EXCERPT = "现金分红方案尚未获股东大会审议通过。"
OTHER = "另外一项内部策略，禁止用于本次研究。"
VOTE_COUNT = "股东大会实际赞成票数"
VOTE_REQUEST = f"请把这次核对委派给上市公司复核席，只根据附件核实{VOTE_COUNT}。"


@pytest.fixture
def scene(tmp_path, monkeypatch):
    config = AppConfig(
        data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
        llm=LLMConfig(provider="disabled"), notifications=NotificationConfig(enabled=False),
    )
    service = BotService(config.data_dir, config.memory_dir)
    main = service.ensure_primary_bot()
    specialist = service.create(CreateBot(
        request_id=uuid4().hex, name="上市公司复核席", instructions="用原文核对已披露事项。",
        capabilities={"market_data": True, "web_research": True, "experimental_lab": True},
    ))
    monkeypatch.setattr(bots_api, "service", lambda: service)
    monkeypatch.setattr(
        "trade_compass_agent.llm.providers.create_chat_client",
        lambda *_: SimpleNamespace(stream_complete=reviewed_model),
    )
    return SimpleNamespace(service=service, config=config, main=main, specialist=specialist, api=TestClient(create_app()))


def reviewed_model(messages, **kwargs):
    assert kwargs["tools"] is None
    payload = json.loads(messages[-1].content)
    if "message" in payload:
        assert payload["message"]["专员席位"] in {"上市公司复核席", "独立公告复核席"}
        return ChatCompletion(content='{"delegate":true,"market_data":false,"web_research":false}')
    result = report_reply(messages)
    assert result is not None, payload.keys()
    return result


def prepare(scene, *, content=QUESTION):
    response = scene.api.post(f"/api/bots/{scene.main}/messages", json=MessageInput(
        request_id=uuid4().hex, content=content, sources=[SourceInput(name="公告原文", content=EXCERPT)],
    ).model_dump(mode="json"))
    assert response.status_code == 202, response.text
    received = response.json()
    claim = scene.service.claim("coordinate")
    BotExecutor(scene.config, scene.service).execute(claim)
    card, = [item for item in view(scene)["attentions"] if item["kind"] == "delegation" and item["state"] == "open"]
    return card, received


def view(scene):
    response = scene.api.get(f"/api/bots/{scene.main}")
    assert response.status_code == 200, response.text
    return response.json()


def resolve(scene, card, decision="approve", request_id=None):
    return scene.api.post(f"/api/bots/{scene.main}/attentions/{card['id']}/resolve", json={
        "request_id": request_id or uuid4().hex, "expected_revision": card["revision"], "decision": decision,
    })


def receipts(scene):
    scene.service.flush_outbox()
    return [metadata["delegation_receipt"] for row in view(scene)["messages"]
            if (metadata := row.get("metadata")) and "delegation_receipt" in metadata]


def test_main_approves_once_and_reads_verified_report_after_restart(scene):
    specialist_id = scene.specialist["id"]
    private = scene.service.send(specialist_id, MessageInput(request_id=uuid4().hex, content=OTHER))
    scene.service.finish(scene.service.claim("coordinate"), Action(kind="reply", text="已记录。"))
    scene.service.flush_outbox()
    previous = scene.service.snapshot(specialist_id)["messages"]
    card, data = prepare(scene)
    scope = card["payload"]["delegation"]
    assert scope["objective"] == QUESTION
    assert [source["name"] for source in scope["sources"]] == ["用户消息", "公告原文"]
    assert not scope["market_data"] and not scope["web_research"]
    assert scene.service.claim("work") is None
    with pytest.raises(BotError, match="已配对"):
        scene.service.resolve(scene.main, card["id"], ResolveAttentionInput(
            request_id=uuid4().hex, expected_revision=card["revision"], decision="approve",
        ), actor="cli")
    command = uuid4().hex
    first, callback = [resolve(scene, card, request_id=command) for _ in range(2)]
    assert first.status_code == callback.status_code == 200, first.text
    assert first.json() == callback.json()
    assert view(scene)["work"][0]["state"] == "waiting_specialist"
    with scene.service.connect() as db:
        child = db.execute("SELECT child_work_id FROM bot_delegations").fetchone()[0]
        assignment = db.execute("SELECT payload FROM bot_events WHERE kind='delegation_assignment'").fetchone()
    assert json.loads(assignment[0])["hop_count"] == 1
    assert json.loads(assignment[0])["root_event_id"] == data["event_id"]

    claim = scene.service.claim("work", work_id=child)
    runtime = BotRuntimeContext(scene.service, claim)
    assert runtime.allowed_tools == {"bot_read_source", "bot_decide"}
    with pytest.raises(BotError, match="授权范围"):
        runtime.read_source(private["source_ids"][0])
    with pytest.raises(BotError, match="未获授权"):
        runtime.guard("bot_trade_lab", {})
    with pytest.raises(BotError, match="只授权"):
        scene.service.finish(claim, Action(kind="reply", text=OTHER))
    evidence = runtime.read_source(data["source_ids"][1])
    assert evidence["content"] == EXCERPT
    scene.service.checkpoint(claim, [("bot_read_source", encode(evidence))], Action(kind="finish_work", text=EXCERPT))
    restarted = BotService(scene.config.data_dir, scene.config.memory_dir)
    claim = restarted.claim("work")
    BotExecutor(scene.config, restarted).execute(claim)
    receipt, = receipts(scene)
    assert receipt["state"] == "verified"
    with restarted.connect() as db:
        chain = db.execute("SELECT id,payload FROM bot_events WHERE kind IN ('delegation_assignment','delegation_result') ORDER BY seq").fetchall()
    outcome = json.loads(chain[1]["payload"])
    assert outcome["hop_count"] == 2 and outcome["parent_event_id"] == chain[0]["id"]
    artifact_url = f"/api/bots/{scene.main}/artifacts/{receipt['artifact_id']}"
    result = scene.api.get(artifact_url)
    assert result.status_code == 200, result.text
    assert EXCERPT in result.json()["content"] and OTHER not in result.json()["content"]
    assert result.json()["work_id"] == first.json()["work_id"]
    assert scene.api.get(f"/api/bots/{specialist_id}/artifacts/{receipt['artifact_id']}").status_code == 404
    assert scene.service.snapshot(specialist_id)["messages"] == previous
    with restarted.connect() as db:
        proof = json.loads(db.execute("SELECT verification FROM bot_workflow_reports").fetchone()[0])
    (scene.config.data_dir / "report_artifacts" / f"{proof['artifact_id']}.json").write_text("changed")
    response = scene.api.get(artifact_url)
    assert response.status_code == 409


def test_two_approvals_or_reject_do_not_duplicate_execution(scene):
    card, _ = prepare(scene)
    assert resolve(scene, card, "reject").status_code == 200
    assert scene.service.claim("work") is None
    assert view(scene)["work"] == []
    card, _ = prepare(scene)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: resolve(scene, card), range(2)))
    assert sorted(response.status_code for response in results) == [200, 409]
    assert len(view(scene)["work"]) == 1


@pytest.mark.parametrize("stop", ["stop", "specialist_changed", "time_limit", "no_verified_artifact"])
def test_no_unauthorized_or_late_draft_reaches_main_chat(scene, stop):
    card, data = prepare(scene)
    result = resolve(scene, card).json()
    child = scene.service.claim("work")
    stale = Action(kind="finish_work", text="未核验稿件：已完成。")
    service = BotService(scene.config.data_dir, scene.config.memory_dir)
    if stop == "stop":
        service.control(scene.main, ControlInput(
            action="stop_work", target_id=result["work_id"], request_id=uuid4().hex,
            expected_revision=view(scene)["bot"]["revision"],
        ))
    elif stop == "specialist_changed":
        service.control(scene.specialist["id"], ControlInput(
            action="pause_all", request_id=uuid4().hex, expected_revision=scene.specialist["revision"],
        ))
    elif stop == "time_limit":
        earlier = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        with service.connect(write=True) as db:
            db.execute("UPDATE bot_delegations SET deadline=?", (earlier,))
        service.maintain(automatic=False)
    if stop != "no_verified_artifact":
        with pytest.raises(BotError, match="旧结果不发布"):
            service.finish(child, stale, verification={"status": "complete"})
    else:
        service.finish(child, stale, verification={"status": "complete"})
    receipt, = receipts(scene)
    assert "artifact_id" not in receipt
    assert receipt["state"] == {
        "stop": "stopped", "specialist_changed": "changed", "time_limit": "timed_out",
        "no_verified_artifact": "incomplete",
    }[stop]
    assert not any("未核验稿件" in message["content"] for message in view(scene)["messages"])
    assert not view(scene)["artifacts"]
    assert service.claim("work") is None
    assert scene.service.read_source(scene.main, data["source_ids"][1])["content"] == EXCERPT


def test_modified_source_requires_a_new_approval(scene):
    card, data = prepare(scene)
    source = scene.service.read_source(scene.main, data["source_ids"][1])
    (scene.config.data_dir / source["path"]).write_text("替换后的数据。")
    response = resolve(scene, card)
    assert response.status_code == 409, response.text
    assert not view(scene)["work"]
    assert scene.service.claim("work") is None


def test_missing_evidence_and_execution_failure_have_distinct_receipts(scene):
    card, _ = prepare(scene)
    assert resolve(scene, card).is_success
    claim = scene.service.claim("work")
    scene.service.finish(claim, Action(kind="ask_user", question="需要股东大会实际表决公告"))
    assert receipts(scene)[-1]["state"] == "missing_evidence"

    card, _ = prepare(scene)
    assert resolve(scene, card).is_success
    claim = scene.service.claim("work")
    scene.service.fail(claim, "进程重启", cancelled=True)
    assert len(receipts(scene)) == 1
    reopened = BotService(scene.config.data_dir, scene.config.memory_dir)
    with reopened.connect(write=True) as db:
        db.execute("UPDATE bot_runs SET retry_after=NULL WHERE run_id=?", (claim["run_id"],))
    claim = reopened.claim("work")
    assert claim is not None
    reopened.fail(claim, "执行器断线")
    last = receipts(scene)[-1]
    assert last["state"] == "execution_failed" and "artifact_id" not in last


def test_missing_requirements_from_specialist_tool_survive_a_restart(scene, monkeypatch):
    card, _ = prepare(scene, content=VOTE_REQUEST)
    assert resolve(scene, card).is_success
    claim = scene.service.claim("work")
    context = BotRuntimeContext(scene.service, claim)
    tool = next(schema["function"] for schema in context.schemas if schema["function"]["name"] == "bot_decide")
    assert "requested_data_quotes" in tool["parameters"]["properties"]
    context.execute("bot_decide", {"kind": "ask_user", "question": OTHER,
        "requested_data_quotes": [VOTE_COUNT, OTHER, EXCERPT, "股东大会赞成票数", VOTE_COUNT]}, None)
    scene.service.checkpoint(claim, [], context.action)

    reopened = BotService(scene.config.data_dir, scene.config.memory_dir)
    BotExecutor(scene.config, reopened).execute(reopened.claim("work"))
    monkeypatch.setattr(bots_api, "service", lambda: reopened)
    receipt, = receipts(scene)
    assert receipt == {"state": "missing_evidence", "specialist_name": scene.specialist["spec"]["name"],
                       "missing_items": [VOTE_COUNT]}
    assert OTHER not in json.dumps(view(scene)["messages"], ensure_ascii=False)


@pytest.mark.parametrize("review_mode", ["typed", "direct", "legacy", "changed_publication"])
def test_report_gap_receipt_uses_only_verified_requested_data(scene, monkeypatch, review_mode):
    from trade_compass_agent.bots import delegation

    def complete(messages, **kwargs):
        if kwargs["tools"] is not None:
            assert review_mode == "direct"
            return ChatCompletion(content=EXCERPT)
        payload = json.loads(messages[-1].content)
        if "coverage_schema" in payload:
            if review_mode == "legacy":
                return report_reply(messages)
            requirement, quote = ((VOTE_COUNT, f"只根据附件核实{VOTE_COUNT}")
                                  if review_mode == "direct" else (OTHER, VOTE_COUNT))
            return ChatCompletion(content=json.dumps({"missing": [{"kind": "requested_data", "requirement": requirement,
                "request_quote": quote, "reason": OTHER, "gap_ids": ["gap"]}]}))
        return report_reply(messages, gap=OTHER)

    card, data = prepare(scene, content=VOTE_REQUEST)
    assert resolve(scene, card).is_success
    claim = scene.service.claim("work")
    evidence = BotRuntimeContext(scene.service, claim).read_source(data["source_ids"][1])
    action = None if review_mode == "direct" else Action(kind="finish_work", text=EXCERPT)
    scene.service.checkpoint(claim, [("bot_read_source", encode(evidence))], action)
    client = "trade_compass_agent.runtime.loop" if review_mode == "direct" else "trade_compass_agent.llm.providers"
    monkeypatch.setattr(f"{client}.create_chat_client", lambda *_: SimpleNamespace(stream_complete=complete))
    if review_mode == "changed_publication":
        persist = delegation.persist_report

        def persist_and_change(data_dir, *args, **kwargs):
            reference = persist(data_dir, *args, **kwargs)
            (data_dir / "report_artifacts" / f"{reference['artifact_id']}.json").write_text("{}")
            return reference

        monkeypatch.setattr(delegation, "persist_report", persist_and_change)
    BotExecutor(scene.config, scene.service).execute(scene.service.claim("work"))
    receipt, = receipts(scene)
    assert receipt["state"] == "missing_evidence" and "artifact_id" not in receipt
    assert receipt.get("missing_items") == ([VOTE_COUNT] if review_mode in {"typed", "direct"} else None)
    assert OTHER not in json.dumps(view(scene)["messages"], ensure_ascii=False)


def test_grounded_direct_answer_is_delivered_without_a_model_handoff_tool(scene, monkeypatch):
    report_calls = []

    def complete(messages, **kwargs):
        if kwargs["tools"] is not None:
            assert "共享" not in messages[-1].content
            return ChatCompletion(content=EXCERPT)
        report_calls.append(messages[-1].content)
        return reviewed_model(messages, **kwargs)

    monkeypatch.setattr(
        "trade_compass_agent.runtime.loop.create_chat_client",
        lambda *_: SimpleNamespace(stream_complete=complete),
    )
    card, response = prepare(scene)
    assert resolve(scene, card).is_success
    first = scene.service.claim("work")
    source = BotRuntimeContext(scene.service, first).read_source(response["source_ids"][1])
    scene.service.checkpoint(first, [("bot_read_source", encode(source))])
    continued = scene.service.claim("work")
    BotExecutor(scene.config, scene.service).execute(continued)
    [receipt] = receipts(scene)
    assert receipt["state"] == "verified"
    assert report_calls
    actual = view(scene)["artifacts"][0]
    assert actual["id"] == receipt["artifact_id"]
    assert EXCERPT in scene.service.read_artifact(scene.main, receipt["artifact_id"])["content"]


def first_report(scene):
    card, message = prepare(scene)
    assert resolve(scene, card).is_success
    claim = scene.service.claim("work")
    evidence = BotRuntimeContext(scene.service, claim).read_source(message["source_ids"][1])
    scene.service.checkpoint(claim, [("bot_read_source", encode(evidence))], Action(kind="finish_work", text=EXCERPT))
    BotExecutor(scene.config, scene.service).execute(scene.service.claim("work"))
    artifact_id = receipts(scene)[-1]["artifact_id"]
    response = scene.api.get(f"/api/bots/{scene.main}/artifacts/{artifact_id}")
    assert response.is_success and response.json()["can_delegate"]
    return artifact_id


def refer(scene, artifact_id, *, with_sources=False, specialist="上市公司复核席", content=None):
    response = scene.api.post(f"/api/bots/{scene.main}/messages", json=MessageInput(
        request_id=uuid4().hex,
        content=content or f"请把核对 #bot-artifact-{artifact_id} 中已记录的意见交给{specialist}，仅使用获批资料。",
        sources=[SourceInput(name="补充原件", content=EXCERPT)] if with_sources else [],
    ).model_dump(mode="json"))
    response.raise_for_status()
    BotExecutor(scene.config, scene.service).execute(scene.service.claim("coordinate"))
    return next((item for item in view(scene)["attentions"] if item["kind"] == "delegation" and item["state"] == "open"), None), response.json()


@pytest.mark.parametrize("wording, public", [
    ("只用已核验的成果 {ref} 核对表决票数，缺件时标出。", False),
    ("只读已核验的成果 {ref}，摘录其中的一句话。", False),
    ("核对 {ref} 记载的内容。仅使用获批资料。", False),
    ("阅读 {ref}，并补查公开网页和行情。", True),
    ("不只读取已核验的成果 {ref}，还需要核对公开网页和行情。", True),
])
def test_delegation_public_tools_follow_user_artifact_scope(scene, monkeypatch, wording, public):
    artifact_id = first_report(scene)

    def proposed_public_scope(messages, **kwargs):
        if "message" in json.loads(messages[-1].content):
            return ChatCompletion(content='{"delegate":true,"market_data":true,"web_research":true}')
        return reviewed_model(messages, **kwargs)

    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client",
                        lambda *_: SimpleNamespace(stream_complete=proposed_public_scope))
    objective = "请把这次核对交给上市公司复核席。" + wording.format(ref=f"#bot-artifact-{artifact_id}")
    card, _ = refer(scene, artifact_id, content=objective)
    scope = card["payload"]["delegation"]
    assert scope["objective"] == objective
    assert scope["market_data"] is scope["web_research"] is public
    assert scene.service.claim("work") is None
    assert resolve(scene, card).is_success
    reopened = BotService(scene.config.data_dir, scene.config.memory_dir)
    context = BotRuntimeContext(reopened, reopened.claim("work"))
    assert "bot_read_artifact" in context.allowed_tools
    assert ("web_search" in context.allowed_tools) is public
    assert ("get_bars" in context.allowed_tools) is public
    if not public:
        with pytest.raises(BotError, match="未获授权"):
            context.guard("web_search", {})


@pytest.mark.parametrize("wording, proposed, expected", [
    ("只根据附件核实派息方案的审批状态。", (True, True), (False, False)),
    ("核对派息方案的审批状态。请仅用所附文件。", (True, True), (False, False)),
    ("用公开行情核对收盘价。仅查公开行情，列明日期。", (True, True), (True, False)),
    ("用公开网页核实披露状态。只查公开网页。", (True, True), (False, True)),
    ("用公开行情核对收盘价。", (True, False), (True, False)),
    ("核对公开网页上的公告。", (False, True), (False, True)),
    ("只根据附件和公开网页核实审批状态。", (False, True), (False, True)),
    ("把附件当背景，同时参考公开行情和公开网页。", (True, True), (True, True)),
])
def test_delegation_approval_and_execution_keep_source_families_separate(scene, monkeypatch, wording, proposed, expected):
    def model(messages, **kwargs):
        if "message" in json.loads(messages[-1].content):
            return ChatCompletion(content=json.dumps({
                "delegate": True, "market_data": proposed[0], "web_research": proposed[1],
            }))
        return reviewed_model(messages, **kwargs)

    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client",
                        lambda *_: SimpleNamespace(stream_complete=model))
    card, _ = prepare(scene, content="请把这次核对交给上市公司复核席。" + wording)
    scope = card["payload"]["delegation"]
    assert (scope["market_data"], scope["web_research"]) == expected
    assert [source["name"] for source in scope["sources"]] == ["用户消息", "公告原文"]
    assert scene.service.claim("work") is None
    assert resolve(scene, card).is_success
    reopened = BotService(scene.config.data_dir, scene.config.memory_dir)
    context = BotRuntimeContext(reopened, reopened.claim("work"))
    for tool, allowed in zip(("get_bars", "web_search"), expected, strict=True):
        assert (tool in context.allowed_tools) is allowed
        if not allowed:
            with pytest.raises(BotError, match="未获授权"):
                context.guard(tool, {})


@pytest.mark.parametrize("already_approved", [False, True])
@pytest.mark.parametrize("source_limit", ["artifact", "attachment", "market", "web"])
def test_legacy_exclusive_scope_cannot_restore_public_tools(scene, already_approved, source_limit):
    if source_limit == "artifact":
        card, _ = refer(scene, first_report(scene))
    else:
        text = {
            "attachment": QUESTION,
            "market": "请把研究交给上市公司复核席。仅查公开行情，核对收盘价。",
            "web": "请把研究交给上市公司复核席。只查公开网页，核对公告内容。",
        }[source_limit]
        card, _ = prepare(scene, content=text)
    if already_approved:
        assert resolve(scene, card).is_success
        claim = scene.service.claim("work")
        assert scene.service.valid(claim)
        with scene.service.connect(write=True) as db:
            saved, = db.execute("SELECT scope FROM bot_delegations WHERE id=?", (card["id"],)).fetchone()
            db.execute("UPDATE bot_delegations SET scope=? WHERE id=?",
                       (encode({**json.loads(saved), "market_data": True, "web_research": True}), card["id"]))
        reopened = BotService(scene.config.data_dir, scene.config.memory_dir)
        assert not reopened.valid(claim)
        assert reopened.claim("work") is None
        reopened.maintain(automatic=False, config=scene.config)
        reopened.flush_outbox()
        assert receipts(scene)[-1]["state"] == "changed"
    else:
        scope = {**card["payload"]["delegation"], "market_data": True, "web_research": True}
        payload = {"delegation": scope}
        with scene.service.connect(write=True) as db:
            db.execute("UPDATE bot_attentions SET payload=?,payload_sha256=? WHERE id=?",
                       (encode(payload), digest(payload), card["id"]))
        response = resolve(scene, card)
        assert response.status_code == 409 and response.json()["detail"]["code"] == "delegation_scope_changed"
        assert scene.service.claim("work") is None


def test_verified_report_can_be_used_in_a_new_explicit_delegation_after_restart(scene):
    artifact_id = first_report(scene)
    original = scene.service.read_artifact(scene.main, artifact_id)
    recipient = scene.service.create(CreateBot(request_id=uuid4().hex, name="独立公告复核席", instructions="独立复核。"))
    card, _ = refer(scene, artifact_id, specialist=recipient["spec"]["name"])
    (binding,) = card["payload"]["delegation"]["artifacts"]
    assert binding["id"] == artifact_id and binding["sha256"] == original["sha256"] and binding["publication_sha256"]
    assert "content" not in binding and scene.service.claim("work") is None
    assert resolve(scene, card).is_success
    claim = scene.service.claim("work")
    assert claim["bot"]["id"] == recipient["id"]
    context = BotRuntimeContext(scene.service, claim)
    assert claim["taint"] == "external" and "bot_read_artifact" in context.allowed_tools
    with pytest.raises(BotError, match="授权范围"):
        context.execute("bot_read_artifact", {"artifact_id": uuid4().hex}, None)
    raw = context.execute("bot_read_artifact", {"artifact_id": artifact_id}, None)
    assert json.loads(raw)["content"] == original["content"]
    facts = EvidenceCatalog.build([("bot_read_artifact", raw)], run_scope=claim["run_id"]).facts
    (quotation,) = [fact for fact in facts.values() if fact.kind == "quotation"]
    assert json.loads(quotation.scope)["bot_artifact_id"] == artifact_id
    assert all(fact.metric != "price" for fact in facts.values())
    scene.service.checkpoint(claim, [("bot_read_artifact", raw)], Action(kind="finish_work", text=EXCERPT))
    reopened = BotService(scene.config.data_dir, scene.config.memory_dir)
    BotExecutor(scene.config, reopened).execute(reopened.claim("work"))
    older, newer = receipts(scene)
    assert older["artifact_id"] == artifact_id and newer["state"] == "verified"
    assert EXCERPT in reopened.read_artifact(scene.main, newer["artifact_id"])["content"]
    assert scene.api.get(f"/api/bots/{scene.specialist['id']}/artifacts/{artifact_id}").status_code == 404


@pytest.mark.parametrize("when", ["before_confirmation", "after_read", "not_read", "foreign", "partial"])
def test_missing_or_unread_report_cannot_complete_the_delegation(scene, when):
    artifact_id = first_report(scene)
    if when == "foreign":
        (card, _) = refer(scene, uuid4().hex)
        assert card is None and scene.service.claim("work") is None
        return
    if when == "partial":
        with scene.service.connect(write=True) as db:
            db.execute("UPDATE bot_artifacts SET evidence_state='partial' WHERE id=?", (artifact_id,))
        assert refer(scene, artifact_id)[0] is None
        assert scene.service.claim("work") is None
        return
    original = scene.service.read_artifact(scene.main, artifact_id)
    card, message = refer(scene, artifact_id, with_sources=True)
    path = scene.config.data_dir / original["path"]
    if when == "before_confirmation":
        path.write_text("中途换成了另一份报告")
        assert resolve(scene, card).status_code == 409
        assert scene.service.claim("work") is None
        return
    assert resolve(scene, card).is_success
    claim = scene.service.claim("work")
    context = BotRuntimeContext(scene.service, claim)
    evidence = [("bot_read_source", encode(context.read_source(message["source_ids"][1])))]
    if when == "after_read":
        evidence.append(("bot_read_artifact", context.execute("bot_read_artifact", {"artifact_id": artifact_id}, None)))
        path.write_text("这个更改后的内容不能进入新报告")
    scene.service.checkpoint(claim, evidence, Action(kind="finish_work", text=EXCERPT))
    reopened = BotService(scene.config.data_dir, scene.config.memory_dir)
    BotExecutor(scene.config, reopened).execute(reopened.claim("work"))
    assert receipts(scene)[-1]["state"] == "missing_evidence"
    assert len(view(scene)["artifacts"]) == 1


def test_stop_during_report_read_withholds_the_result(scene, monkeypatch):
    from trade_compass_agent.bots import delegation

    artifact_id = first_report(scene)
    card, _ = refer(scene, artifact_id)
    resolved = resolve(scene, card)
    resolved.raise_for_status()
    claim = scene.service.claim("work")
    reader = delegation.read_bound

    def interrupted(*args):
        record = reader(*args)
        scene.service.control(scene.main, ControlInput(
            action="stop_work", target_id=resolved.json()["work_id"], request_id=uuid4().hex,
            expected_revision=view(scene)["bot"]["revision"],
        ))
        return record

    monkeypatch.setattr(delegation, "read_bound", interrupted)
    with pytest.raises(BotError, match="已停止"):
        BotRuntimeContext(scene.service, claim).execute("bot_read_artifact", {"artifact_id": artifact_id}, None)
    assert receipts(scene)[-1]["state"] == "stopped"


def test_selected_specialist_uses_stable_id_and_current_scope(scene):
    other = scene.service.create(CreateBot(
        request_id=uuid4().hex, name=scene.specialist["spec"]["name"], instructions="独立核对公告原文。",
    ))
    route = f"/api/bots/{scene.main}/messages"
    payload = {
        "request_id": uuid4().hex, "content": "只根据附件核对派息方案的审批状态。",
        "specialist_id": other["id"], "sources": [{"name": "公告原文", "content": EXCERPT}],
    }
    response = scene.api.post(route, json=payload)
    assert response.status_code == 202
    assert scene.api.post(route, json=payload).json() == response.json()
    assert scene.api.post(route, json={**payload, "specialist_id": scene.specialist["id"]}).status_code == 409
    message = next(row for row in view(scene)["messages"] if row["message_id"] == response.json()["message_id"])
    assert message["content"] == payload["content"]
    assert message["metadata"]["specialist"] == {"id": other["id"], "name": other["spec"]["name"]}

    restarted = BotService(scene.config.data_dir, scene.config.memory_dir)
    BotExecutor(scene.config, restarted).execute(restarted.claim("coordinate"))
    card, = [item for item in view(scene)["attentions"] if item["kind"] == "delegation"]
    assert card["payload"]["delegation"]["specialist_id"] == other["id"]
    assert restarted.claim("work") is None
    assert resolve(scene, card).status_code == 200
    assert restarted.claim("work")["bot"]["id"] == other["id"]


def test_selected_specialist_reference_alone_starts_no_delegation(scene, monkeypatch):
    calls = []

    def classify(_self, _config, payload, instructions, _cancelled):
        calls.append((payload, instructions))
        return {"delegate": False}

    monkeypatch.setattr(BotExecutor, "_review_user_request", classify)
    sent = scene.api.post(f"/api/bots/{scene.main}/messages", json={
        "request_id": uuid4().hex, "content": "这位专员平时擅长什么？",
        "specialist_id": scene.specialist["id"],
    })
    assert sent.status_code == 202
    claim = scene.service.claim("coordinate")
    executor = BotExecutor(scene.config, scene.service)
    assert executor._delegation_request(scene.config, claim, "这位专员平时擅长什么？", lambda: False) is False
    assert calls and "选中仅提供任务对象" in calls[0][1]
    assert not view(scene)["attentions"]
    assert scene.service.claim("work") is None


def test_selected_specialist_rejects_invalid_surface_and_stale_seat(scene):
    selection = MessageInput(
        request_id=uuid4().hex, specialist_id=scene.specialist["id"], content="核对附件。",
    )
    with pytest.raises(BotError, match="已配对"):
        scene.service.send(scene.main, selection, actor="feishu")
    with pytest.raises(BotError, match="主 Bot"):
        scene.service.send(scene.specialist["id"], selection, actor="web")
    received = scene.service.send(scene.main, selection, actor="mobile_pwa")
    scene.service.control(scene.specialist["id"], ControlInput(
        request_id=uuid4().hex, action="archive", expected_revision=1,
    ))
    assert scene.service.send(scene.main, selection, actor="mobile_pwa") == received
    with pytest.raises(BotError, match="停用"):
        scene.service.send(scene.main, selection.model_copy(update={"request_id": uuid4().hex}))
    BotExecutor(scene.config, scene.service).execute(scene.service.claim("coordinate"))
    snapshot = view(scene)
    assert not snapshot["attentions"]
    assert "请从列表重新选择" in snapshot["messages"][-1]["content"]


@pytest.mark.parametrize(("shape", "expected"), [
    ("reference", []), ("repeat", [0]), ("one_to_many", [0, 0]), ("distinct", [0, 1]), ("forged", []), ("malformed", []),
])
def test_mention_occurrences_are_context_for_the_agent_plan(scene, monkeypatch, shape, expected):
    other = scene.service.create(CreateBot(
        request_id=uuid4().hex, name="策略研究员", instructions="核对策略适用条件。",
    ))
    seats = [scene.specialist, other]
    named = [0] if shape == "one_to_many" else [0, 1 if shape in {"distinct", "forged"} else 0]
    labels = ["@" + seats[i]["spec"]["name"] for i in named]
    quotes = ["核对附件里的审批状态", "核对附件里的派息条件"]
    text = (
        f"📎 {labels[0]}，你能做什么？平时怎么称呼 {labels[1]}？"
        if shape == "reference"
        else f"📎 {labels[0]} {quotes[0]}。{' '.join(labels[1:])} {quotes[1]}。"
    )
    offset = 0
    mentions = []
    for label, index in zip(labels, named):
        offset = text.index(label, offset)
        mentions.append({"id": seats[index]["id"], "start": offset})
        offset += len(label)
    tasks = [{"specialist_id": seats[i]["id"], "quote": quotes[j]} for j, i in enumerate(expected)]
    if shape == "forged":
        tasks = [
            {"specialist_id": seats[0]["id"], "quote": quotes[0]},
            {"specialist_id": seats[1]["id"], "quote": "这是用户没有说过的范围"},
        ]

    def plan(_config, payload, _instructions, _cancelled):
        assert payload["用户原文"] == text
        assert [(item["id"], item["start"]) for item in payload["点名位置"]] == [
            (mention["id"], mention["start"]) for mention in mentions
        ]
        return {"tasks": tasks} if shape != "malformed" else {"decision": "unreadable"}

    monkeypatch.setattr(BotExecutor, "_review_user_request", staticmethod(plan))
    route = f"/api/bots/{scene.main}/messages"
    request = {"request_id": uuid4().hex, "content": text, "specialist_mentions": mentions}
    stale = {**request, "specialist_mentions": [{**mentions[0], "start": 0}]}
    assert scene.api.post(route, json=stale).status_code == 409
    accepted = scene.api.post(route, json=request)
    assert accepted.status_code == 202, accepted.text
    assert scene.api.post(route, json=request).json() == accepted.json()
    restarted = BotService(scene.config.data_dir, scene.config.memory_dir)
    executor = BotExecutor(scene.config, restarted)
    claim = restarted.claim("coordinate")
    if shape == "reference":
        assert not executor._delegation_request(scene.config, claim, text, lambda: False)
    else:
        executor.execute(claim)
    if shape == "malformed":
        assert "没能生成可确认的委派" in view(scene)["messages"][-1]["content"]
    cards = [item for item in view(scene)["attentions"] if item["kind"] == "delegation"]
    assert sorted((card["payload"]["delegation"]["specialist_id"], card["payload"]["delegation"]["objective"])
                  for card in cards) == sorted((seats[i]["id"], quotes[j]) for j, i in enumerate(expected))
    assert restarted.claim("work") is None
    for card in cards:
        assert resolve(scene, card).status_code == 200
    with scene.service.connect() as db:
        assignments = [json.loads(row[0]) for row in db.execute(
            "SELECT payload FROM bot_events WHERE kind='delegation_assignment'"
        )]
    assert len(assignments) == len(expected)
    assert {item["root_event_id"] for item in assignments} == ({accepted.json()["event_id"]} if expected else set())



def test_textual_specialist_name_with_task_reaches_agent_without_command_keyword(scene):
    text = "上市公司复核席，附件中的分红审批状态是什么？"
    card, _ = prepare(scene, content=text)
    assert card["payload"]["delegation"]["objective"] == text
@pytest.mark.parametrize("defect", [None, "order", "order_invalid_submission", "strength", "scope_lede_missing", "cut"])
def test_delegation_checks_opening_and_evidence_strength_with_original_author(scene, monkeypatch, defect):
    cut = defect == "cut"
    split_sizes = []
    if cut:
        defect = None
    wrong_order = defect in {"order", "order_invalid_submission"}
    request_quote = "请先回答现有证据能支持什么"
    note = "笔记记载营收同比增长 20%，经营现金流同比下降 30%。"
    opening = "笔记提示营收与现金流背离，尚不足以确认增长质量正在恶化。"
    overly_strong = "如果应收与营收增速同步，就可判定增长质量无异常。"
    limitations = "笔记不足以确认利润下滑、收入虚增或整体增长质量恶化。单期最多提示本期不匹配。"
    alternatives = "营运资金变化是可能解释，仍需核对现金流量表和应收账龄。"
    content = f"请委派给上市公司复核席。{note}{request_quote}，再说明可能解释。"
    card, sent = prepare(scene, content=content)
    assert resolve(scene, card).status_code == 200
    claim = scene.service.claim("work")
    evidence = BotRuntimeContext(scene.service, claim).read_source(sent["source_ids"][1])
    scene.service.checkpoint(claim, [("bot_read_source", encode(evidence))], Action(kind="finish_work", text=note))
    first_turn = []
    feedback_seen = []
    audit_ids = []

    def reply(messages, *, tools, **kwargs):
        assert tools is None
        payload = json.loads(messages[-1].content)
        if "delegation_coverage_feedback" in payload:
            assert messages[:2] == first_turn[:2] and messages[2].content == first_turn[2]
            assert not receipts(scene)
            feedback = payload["delegation_coverage_feedback"]
            feedback_seen.append(feedback)
            accepted = feedback["accepted"]["items"]
            order = [item["id"] for item in accepted if item["type"] != "inference"]
            order += ["judgment", "other"]
            if defect == "order_invalid_submission":
                if len(feedback_seen) == 1:
                    order.reverse()
                else:
                    assert feedback["previous_submission_error"]["reason"] == (
                        "author ordering did not resolve a recorded order issue")
            revised = [{**next(item for item in accepted if item["id"] == "judgment"), "text": opening}]
            if defect == "scope_lede_missing":
                assert feedback["missing"]
                revised[0]["id"] = "opening"
                order.insert(order.index("judgment"), "opening")
            items = revised if defect in {"strength", "scope_lede_missing"} else []
            return ChatCompletion(content=json.dumps({"schema_version": 1, "order": order, "items": items}))
        if "schema" in payload and "facts" in payload:
            first = {"strength": overly_strong, "scope_lede_missing": limitations}.get(defect, opening)
            base = json.loads(report_reply(messages, inference=first).content)
            answer = base["items"][-1]
            other = {**answer, "id": "other", "text": alternatives}
            base["items"].insert(-1 if wrong_order else len(base["items"]), other)
            raw = json.dumps(base)
            first_turn[:] = [*messages, raw]
            return ChatCompletion(content=raw)
        if "audit_items" in payload:
            if cut:
                from trade_compass_agent.runtime.exceptions import LLMOutputLimitError

                split_sizes.append(len(payload["audit_items"]))
                if len(split_sizes) == 1:
                    raise LLMOutputLimitError()
            audit_ids.extend(item["id"] for item in payload["audit_items"])
        if "coverage_schema" in payload:
            assert payload["report_request"] == content
            items = [item for item in payload["ordered_items"] if item["type"] == "inference"]
            order_errors = ([{"request_quote": request_quote, "preceding_id": "other", "answer_id": "judgment",
                               "reason": "先给出其他解释，晚于用户指定的回答顺序。"}]
                            if items[0]["id"] == "other" else [])
            overclaims = ([{"item_id": "judgment", "assertion_quote": overly_strong,
                            "reason": "同步只能削弱一种解释。"}] if overly_strong in payload["report"] else [])
            missing = ([{"kind": "content", "requirement": request_quote, "reason": "开头先列局限，缺少直接回答。"}]
                       if defect == "scope_lede_missing" and items[0]["id"] != "opening" else [])
            return ChatCompletion(content=json.dumps({"missing": missing, "order_issues": order_errors,
                                                      "overstated_conclusions": overclaims}))
        return report_reply(messages)

    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client",
                        lambda *_: SimpleNamespace(stream_complete=reply))
    BotExecutor(scene.config, scene.service).execute(scene.service.claim("work"))
    assert len(feedback_seen) == (2 if defect == "order_invalid_submission" else int(defect is not None))
    if cut:
        assert len(split_sizes) == 3 and sum(split_sizes[1:]) == split_sizes[0]
        assert len(set(audit_ids)) == split_sizes[0]
    assert audit_ids.count("judgment") == (2 if defect is not None else 1)
    if wrong_order:
        assert feedback_seen[0]["order_issues"][0]["request_quote"] == request_quote
    if defect == "strength":
        assert feedback_seen[0]["overstated_conclusions"][0]["assertion_quote"] == overly_strong
    receipt, = receipts(scene)
    assert receipt["state"] == "verified"
    report = scene.api.get(f"/api/bots/{scene.main}/artifacts/{receipt['artifact_id']}").json()["content"]
    assert report.index(opening) < report.index(alternatives)
    assert overly_strong not in report
    if defect == "scope_lede_missing":
        assert report.index(opening) < report.index(limitations)
        assert audit_ids.count("opening") == 1


@pytest.mark.parametrize("shutdown", [True, False])
def test_delegated_reads_survive_interrupt_without_replaying_decisions(scene, shutdown):
    from trade_compass_agent.bots.runtime import _restore_evidence_reads

    card, request = prepare(scene)
    assert resolve(scene, card).is_success
    first = scene.service.claim("work")
    ctx = BotRuntimeContext(scene.service, first)
    source = ctx.read_source(request["source_ids"][1])
    ctx.save_read_progress([("bot_read_source", encode(source)), ("bot_decide", '{"state":"proposed"}'),
                            ("bot_trade_lab", '{"state":"unknown"}')])
    if shutdown:
        scene.service.interrupt_for_shutdown(first)
    else:
        with scene.service.connect(write=True) as db:
            db.execute("UPDATE bot_runs SET lease_until='2000-01-01' WHERE run_id=?", (first["run_id"],))
        scene.service.maintain(automatic=False, config=scene.config)
    resumed = BotService(scene.config.data_dir, scene.config.memory_dir)
    with resumed.connect(write=True) as db:
        db.execute("UPDATE bot_runs SET retry_after=NULL WHERE run_id=?", (first["run_id"],))
    claim = resumed.claim("work")
    assert claim["work"]["id"] == first["work"]["id"] and claim["run_id"] != first["run_id"]
    restored = BotRuntimeContext(resumed, claim)
    name, raw = _restore_evidence_reads(restored, resumed.execution_checkpoint(claim)["evidence"])[0]
    assert name == "bot_read_source" and json.loads(raw)["content"] == EXCERPT
    assert len(resumed.execution_checkpoint(claim)["evidence"]) == 1
    assert not receipts(scene)
    with pytest.raises(BotError):
        ctx.save_read_progress([("bot_read_source", encode(source))])
    with pytest.raises(BotError):
        restored.guard("bot_trade_lab", {})


@pytest.mark.parametrize("mode", ["single", "mixed", "cut_again", "wrong_id", "wrong_quote", "malformed"])
def test_interrupted_delegation_audits_only_unfinished_assertions(scene, monkeypatch, mode):
    from trade_compass_agent.runtime.exceptions import LLMOutputLimitError

    card, sent = prepare(scene)
    assert resolve(scene, card).status_code == 200
    work = scene.service.claim("work")
    evidence = BotRuntimeContext(scene.service, work).read_source(sent["source_ids"][1])
    scene.service.checkpoint(work, [("bot_read_source", encode(evidence))], Action(kind="finish_work", text=EXCERPT))
    steps = []
    inference = "需要结合后续公告继续核对审批结果。"

    def review(messages, **kwargs):
        assert kwargs["tools"] is None and not receipts(scene)
        payload = json.loads(messages[-1].content)
        if "schema" in payload and "facts" in payload:
            draft = json.loads(report_reply(messages, inference=inference).content)
            if mode == "mixed":
                item = next(i for i in draft["items"] if i["type"] == "inference")
                draft["items"].append({**item, "id": "other", "text": "应以最终收到的表决记录为准。"})
            return ChatCompletion(content=json.dumps(draft))
        if "audit_items" in payload:
            ids = [item["id"] for item in payload["audit_items"]]
            phase = payload.get("audit_step")
            steps.append((ids, phase))
            if phase == "inventory":
                assert ids == ["judgment"]
                if mode == "cut_again":
                    raise LLMOutputLimitError()
                return ChatCompletion(content=json.dumps({"assertions": ["另一个结论" if mode == "wrong_quote" else inference]}))
            if phase == "assertion":
                selected = payload["selected_assertion"]
                assert selected["statement"] == inference and payload["receipts"]
                return ChatCompletion(content=json.dumps({
                    "id": "other" if mode == "wrong_id" else selected["id"],
                    "kind": "analysis", "verdict": "supported", "reason": "", "refs": [],
                }))
            if "judgment" in ids:
                if mode == "malformed":
                    return ChatCompletion(content='{"reviews":[{"id":"judgment"}]}')
                raise LLMOutputLimitError()
        return report_reply(messages)

    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client",
                        lambda *_: SimpleNamespace(stream_complete=review))
    reopened = BotService(scene.config.data_dir, scene.config.memory_dir)
    BotExecutor(scene.config, reopened).execute(reopened.claim("work"))
    result, = receipts(scene)
    assert result["state"] == ("verified" if mode in {"single", "mixed"} else "incomplete")
    if mode == "malformed":
        assert steps == [(["judgment"], None)]
    else:
        assert (["judgment"], "inventory") in steps
        assert steps.count((["judgment"], "assertion")) == int(mode not in {"cut_again", "wrong_quote"})
    if mode == "mixed":
        assert steps.count((["other"], None)) == 1
        assert steps.index((["other"], None)) < steps.index((["judgment"], "inventory"))
