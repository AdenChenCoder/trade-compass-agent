"""No real notifications. Exercise the installed session and local notification stores."""
from datetime import datetime
import json
from types import SimpleNamespace

import pytest

import test_discovery_sections as fx
from trade_compass_agent.bots import discovery_delivery as delivery, discovery_review as review
from trade_compass_agent.bots.runtime import BotExecutor
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.config import AppConfig, LLMConfig
from trade_compass_agent.llm.providers import ChatCompletion
from trade_compass_agent.ops.notifications import JsonNotificationStore


def clock(monkeypatch, day):
    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.combine(day, datetime.min.time(), tzinfo=tz)
    monkeypatch.setattr(delivery, "datetime", Fixed)
    monkeypatch.setattr(review, "datetime", Fixed)


def execute(lane, answer, enabled=True):
    service = lane.service
    config = AppConfig(data_dir=service.data_dir, memory_dir=service.memory_dir,
                       llm=LLMConfig(provider="codex", model="test"))
    def complete(messages, *, tools):
        return ChatCompletion(provider="codex", model="test", content=answer.model_dump_json())
    runtime = fx.BotDiscovery(service, lane.bot_id, lane.plan, factory=lambda _: SimpleNamespace(complete=complete))
    runtime.continuous = lane.continuous
    runtime.local_updates = enabled
    runtime.brief_at = lane.brief_at
    runtime.review_lessons = lane.review_lessons
    runtime.method_memory = lane.method_memory
    claim = service.claim("work", config=config, discovery=runtime)
    BotExecutor(config, service).execute(claim)
    assert lane.snapshot()["events"][-1]["action"] == "reviewed"
    return claim["packet"]


def prepare(root, monkeypatch, *, enabled=True, delayed=False, opportunity=False, briefing=None, cutoff=None, sessions=20, closed=False):
    clock(monkeypatch, fx.DAYS[1])
    original = fx.lane_at
    def dated(*args):
        lane = original(*args, observation_sessions=sessions)
        for p in (lane.service.data_dir/"discovery"/lane.bot_id).glob("*.json"):
            data = json.loads(p.read_text())["data"]
            data["captured"] = data["day"] + "T20:00:00+08:00" if not delayed else "2026-03-09T21:00:00+08:00"
            p.write_text(json.dumps(dict(data=data, digest=fx.sc._hash(data))))
        return lane
    monkeypatch.setattr(fx, "lane_at", dated)
    if opportunity:
        monkeypatch.setattr(fx, "QUOTE", "应收票据已提前全额收回")
    lane, _ = fx.setup_index(root, monkeypatch)
    monkeypatch.setattr(BotService, "_notify_external_im_reminder", lambda *a, **kw: pytest.fail("external"))
    lane.brief_at = briefing
    key = f"{fx.DAYS[1]}/{fx.CODE}"
    if opportunity:
        monkeypatch.setattr(fx.sc.marginal, "estimates", lambda *a: dict(
            partial=False, fiscal_year=2027, sample=[["1", "2026-01-03", "AP123", 2]]))
        fx.step(lane, fx.sc.GapStudy(**fx.marginal_study(
            action="fetch", evidence=[key], tool="analyst_eps",
            needs={"analyst_eps": dict(field="next_year_eps", decision="比较市场预期")}).model_dump()))
        assert fx.sc.online.fulfill(lane)
        key += "/online/analyst_eps"
        estimate = key
    for tool in ("pdf/"+fx.ARTICLE, "pdf/"+fx.ARTICLE+"/2"):
        fx.step(lane, fx.request(tool, [key]))
        assert fx.sc.online.fulfill(lane)
        key = f"{fx.DAYS[1]}/{fx.CODE}/online/{tool}"
    fields = fx.marginal_study(evidence=[key], abstain="现金兑现未知", quote=fx.QUOTE, method="risk",
                               signal="risk", attention="review", action="next_observation",
                               watch=dict(kind="close", operator="gte", threshold=11, on_hit="再算估值",
                                          until=str(fx.DAYS[2]), on_expiry="review")).model_dump()
    if closed:
        fields.update(action="close", watch=None)
        lane.continuous = True
    if opportunity:
        fields.update(method="event", signal="opportunity", growth_pct=12, evidence=[estimate, key])
    verdict = "underpriced" if opportunity else "risk"
    answer = fx.sc.GapStudy(**fields, expectation=dict(
        verdict=verdict, implied="回款", variant="提前收回" if opportunity else "逾期",
        catalyst="年报", invalidate="到款"))
    if cutoff:
        body = answer.model_dump(mode="json") | dict(reminder=dict(until=cutoff, delay_cost="到期前需核查付款进度"))
        answer = SimpleNamespace(model_dump_json=lambda: json.dumps(body))
    execute(lane, answer, enabled)
    return lane


@pytest.mark.parametrize("mode", ["ok", "disabled", "backfill", "expired", "paused", "resumed", "revoked", "quiet", "lost", "alert_lost"])
def test_visible_once_or_withheld(tmp_path, monkeypatch, mode):
    lane = prepare(tmp_path, monkeypatch, enabled=mode != "disabled", delayed=mode == "backfill")
    svc, bot = lane.service, lane.bot_id
    assert not svc.snapshot(bot)["messages"]
    if mode == "expired":
        clock(monkeypatch, fx.DAYS[2])
    if mode == "revoked":
        lane.revoke()
    if mode in ("paused", "resumed"):
        review.control_research(svc, bot, review.ResearchControl(action="pause", request_id="pause-now", expected_revision=0))
    if mode == "resumed":
        review.control_research(svc, bot, review.ResearchControl(action="resume", request_id="resume-now", expected_revision=1))
    if mode in ("lost", "alert_lost"):
        target, method = (svc, "_materialize_publication") if mode == "lost" else (JsonNotificationStore, "append")
        original = getattr(target, method)
        def fail(*a, **kw):
            original(*a, **kw)
            raise OSError("lost receipt")
        with monkeypatch.context() as m:
            m.setattr(target, method, fail)
            with pytest.raises(OSError):
                delivery.drain(svc, bot, notify=True)
    svc = BotService(svc.data_dir, svc.memory_dir)
    for _ in range(2):
        delivery.drain(svc, bot, notify=mode != "quiet")
    study, = review.inbox(svc, bot)["items"]
    msgs = svc.snapshot(bot)["messages"]
    notifications = JsonNotificationStore(svc.data_dir/"notifications.jsonl").events(20)
    if mode in ("disabled", "expired", "backfill", "paused", "resumed", "revoked"):
        assert not msgs and not notifications
        assert ("delivery" not in study if mode == "disabled" else study["delivery"]["status"] == "withheld")
    else:
        msg, = msgs
        assert msg["metadata"]["discovery_study"] == study["id"]
        assert "风险复核" in msg["content"] and "再算估值" in msg["content"]
        assert len(notifications) == int(mode != "quiet")
        assert study["delivery"]["status"] == ("local" if mode == "quiet" else "delivered")


@pytest.mark.parametrize("correct", [True, False, "opportunity", "undetermined", "same_basis", "silent_round", "learn", "lost_correction", "take_model", "take_tool", "transfer", "correction_only", "maintenance", "maintenance_take", "maintenance_repeat"])
def test_verified_wake_only_corrects_a_published_parent_on_explicit_request(tmp_path, monkeypatch, correct):
    automatic = correct in ("maintenance", "maintenance_take", "maintenance_repeat")
    lane = prepare(tmp_path, monkeypatch, sessions=2 if correct == "learn" else 20, closed=automatic,
                   opportunity=correct == "opportunity")
    if correct == "maintenance_repeat":
        correct = "same_basis"
    if correct == "maintenance_take":
        correct = "take_model"
    svc, bot = lane.service, lane.bot_id
    delivery.drain(svc, bot, notify=True)
    fx.step(lane, fx.sc.PriorityChoice(selection=None, preference="stop", outside_board="B", decision_test="现金差异",
                                      alternative_question="持续性", reason="依据不足"))
    fx.step(lane, fx.sc.marginal.Reopen(reason="暂无其他证据", decision="stop"))
    if correct == "silent_round":
        from test_discovery_frontier import STOP, peer_final
        clock(monkeypatch, fx.DAYS[2])
        fx.advance(lane, 2)
        fields = peer_final(fx.CODE).model_dump()
        fields.update(evidence=[f"{fx.DAYS[2]}/{fx.CODE}"], action="next_observation",
                      watch=dict(kind="close", operator="gte", threshold=12, on_hit="核实回款",
                                 until=str(fx.DAYS[3]), on_expiry="review"))
        execute(lane, fx.sc.GapStudy(**fields))
        delivery.drain(svc, bot, notify=True)
        fx.step(lane, STOP)
        svc = BotService(svc.data_dir, svc.memory_dir)
        lane = fx.BotDiscovery(svc, bot, lane.plan)
    day = fx.DAYS[3 if correct == "silent_round" else 2]
    clock(monkeypatch, day)
    p = svc.data_dir/"discovery"/bot/f"{day}.json"
    data = json.loads(p.read_text())["data"]
    article = "AN" + "2"*18
    data["notices"][article] = dict(title="回款公告", notice_date=str(day), codes=[dict(stock_code=fx.CODE[:6])], eiTime=str(day))
    p.write_text(json.dumps(dict(data=data, digest=fx.sc._hash(data))))
    fx.advance(lane, fx.DAYS.index(day))
    tool = "pdf/"+article
    quote = fx.QUOTE if correct == "same_basis" else "全部到期票据款项均已收回"
    if correct == "opportunity":
        quote = "更正前次披露，到期票据尚未收回"
    monkeypatch.setattr(fx.announcements, "read_announcement_pdf", lambda *a, **kw: b"new")
    monkeypatch.setattr(fx.pdf_evidence, "extract_pdf", lambda *a, **kw: dict(
        page_count=1, pages=[dict(page=1, text=fx.HEADER+"\n"+quote)], limitations=[], sha256=fx.sha256(b"new").hexdigest()))
    base = f"{day}/{fx.CODE}"
    def takeover():
        item, = review.inbox(svc, bot)["items"]
        req = review.ResearchControl(action="takeover", study_id=item["id"],
                                     expected_revision=item["takeover_revision"], request_id="during-execution")
        assert review.control_research(svc, bot, req)["state"] == "taken_over"
    if correct == "take_tool":
        fetch = fx.sc.online.fetch
        def intercept(*a, **kw):
            takeover()
            return fetch(*a, **kw)
        monkeypatch.setattr(fx.sc.online, "fetch", intercept)
    fx.step(lane, fx.request(tool, [base]))
    assert fx.sc.online.fulfill(lane)
    if correct in ("take_tool", "take_model"):
        if correct == "take_model":
            with svc.connect(write=True) as db:
                book = lane._book(db)
                token, _ = book.claim()
                assert book.start(token)
            takeover()
            with svc.connect(write=True) as db:
                assert lane._book(db).finish(token, fx.request(tool, [base]))
        fresh = BotService(svc.data_dir, svc.memory_dir)
        delivery.drain(fresh, bot, notify=True)
        row, = review.inbox(fresh, bot)["items"]
        assert row["condition"]["state"] == "taken_over"
        assert len(fresh.snapshot(bot)["messages"]) == 1
        state = lane.snapshot()
        assert not state.get("public_request") and not state["lease"] and not state["tool_usage"]["reserved"]
        assert state["events"][-1]["action"] == "discarded_after_takeover"
        return
    fields = fx.marginal_study(evidence=[base+"/online/"+tool], abstain="不预测", quote=quote, method="risk",
                               signal="none", attention="silent").model_dump()
    answer = fx.sc.GapStudy(**fields, expectation=dict(
        verdict="uncertain" if correct == "undetermined" else "priced", implied="已回款",
        variant="原风险解除，盈利影响仍未知", catalyst="年报", invalidate="回款撤销"))
    body = answer.model_dump()
    if correct == "transfer":
        lane.method_memory = "transfer"
        body["transfer"] = dict(mechanism="cash_conversion", scope="industry", test="filing", valid_until="2026-02-01")
    if correct in ("learn", "transfer"):
        lane.review_lessons = True
        body["hypothesis_check"] = dict(finding="refuted", reason="到期票据款已收回", next_method="earnings",
                                        limitation="不能外推整体现金流")
    if correct == "correction_only":
        from pydantic import ValidationError
        body["attention"] = "review"
        with pytest.raises(ValidationError, match="review requires a signal"):
            fx.sc.GapStudy.model_validate(body)
    if correct:
        body["correction"] = "原逾期风险已因收回票款而消除，其他回款仍待核实。"
    if correct == "opportunity":
        body["correction"] = "公司更正了回款公告，提前兑现的依据失效。"
        body["expectation"].update(verdict="uncertain", implied="回款", variant="到账时间仍未知", invalidate="确认到账")
    packet = execute(lane, SimpleNamespace(model_dump_json=lambda: json.dumps(body, default=str)))
    if correct == "lost_correction":
        original = svc._materialize_publication
        def fail_after_write(*args):
            original(*args)
            raise OSError("lost correction receipt")
        with monkeypatch.context() as m:
            m.setattr(svc, "_materialize_publication", fail_after_write)
            with pytest.raises(OSError):
                delivery.drain(svc, bot, notify=True)
        clock(monkeypatch, fx.DAYS[3])
        svc = BotService(svc.data_dir, svc.memory_dir)
    delivery.drain(svc, bot, notify=True)
    child, *middle, parent = review.inbox(svc, bot)["items"]
    if correct == "correction_only":
        assert not child["review"] and child["signal"] == "none"
        assert child["delivery"]["kind"] == "correction"
    if correct == "opportunity":
        from test_discovery_portfolio import write_ledger
        from trade_compass_agent.bots.discovery import portfolio_history

        write_ledger(svc.data_dir, fx.CODE[:6])
        local = portfolio_history(BotService(svc.data_dir, svc.memory_dir), bot, "scope1")
        judgment = local["judgment_history"][fx.CODE]
        assert judgment["study_id"] == child["id"]
        assert judgment["tracking"]["delivery"]["parent"] == parent["id"]
        assert judgment["tracking"]["previous"]["id"] == parent["id"]
        assert parent["delivery"]["kind"] == "opportunity"
        assert child["delivery"]["kind"] == "correction"
        svc = BotService(svc.data_dir, svc.memory_dir)
        delivery.drain(svc, bot, notify=True)
    if correct == "transfer":
        from trade_compass_agent.evaluation.discovery_lessons import transfer_cases
        assert packet["extract_transfer"]
        scope = dict(day="2026-01-08", current_board=parent["board"])
        rows = [parent, child]
        assert transfer_cases(rows, scope)[0]["state"] == "tentative"
        assert not transfer_cases(rows, dict(scope, day="2026-02-02"))
        assert not transfer_cases(rows, dict(scope, current_board="other"))
        broad = dict(child["transfer"], scope="cross_industry")
        accounting = dict(child, transfer=dict(broad, test="cash_flow"))
        assert not transfer_cases([parent, accounting], dict(scope, current_board="other"))
        assert not transfer_cases([parent, accounting], dict(day=scope["day"]))
        assert transfer_cases([parent, accounting], scope)[0]["test"] == "cash_flow"
        assert transfer_cases([parent, dict(child, transfer=broad)], dict(day=scope["day"]))[0]["test"] == "filing"
        alt = dict(child, id="other", previous={"id": "origin"},
                   hypothesis_check=dict(child["hypothesis_check"], finding="supported"))
        rows.extend([alt, dict(parent, id="origin", condition={"next_id": "other"})])
        assert transfer_cases(rows, scope)[0]["state"] == "conflict"
    if correct == "lost_correction":
        assert child["delivery"]["parent"] == parent["id"]
        assert child["delivery"]["status"] == "local"
        assert len(JsonNotificationStore(svc.data_dir/"notifications.jsonl").events(20)) == 1
    if correct == "silent_round":
        between, = middle
        assert between["delivery"]["status"] == "withheld"
        assert child["previous"]["id"] == between["id"]
        assert child["delivery"]["parent"] == parent["id"]
    else:
        assert parent["condition"]["next_id"] == child["id"]
    if correct == "learn":
        from test_discovery_frontier import STOP
        from trade_compass_agent.evaluation.discovery_lessons import summarize
        assert packet["hypothesis_to_check"] == parent["expectation"]
        assert packet["published_basis"][0]["quote"] == fx.QUOTE
        assert child["hypothesis_check"]["original_method"] == "risk"
        assert not summarize([child, parent], str(day))
        from trade_compass_agent.evaluation.discovery_lessons import recall
        for mode in ("cases", "reflect"):
            packet = dict(day=str(fx.DAYS[3]), subject="600000.SH")
            recall([child, parent], packet, mode)
            case, = packet["method_cases"]
            assert not case["same_subject"] and case["review_sources"] == ["公告正文"]
            assert case["finding"] == "refuted" and case["observations"] == 1
            assert fx.CODE not in str(case) and quote not in str(case)
            assert ("suggested_method" in case) == (mode == "reflect")
            assert case.get("suggested_method") == ("earnings" if mode == "reflect" else None)
        for rejected in (dict(child, day=str(fx.DAYS[3])), dict(child, evidence=[]),
                         dict(child, subject="600000.SH"), dict(child, market={"conflict": True}),
                         dict(child, hypothesis_check=dict(finding="unverified"))):
            packet = dict(day=str(fx.DAYS[3]), subject=fx.CODE)
            recall([rejected, parent], packet, "reflect")
            assert "method_cases" not in packet
        fx.step(lane, STOP)
        fx.advance(lane, 3)
        rows = review.inbox(svc, bot)["items"]
        assert rows[-1]["outcome"]["excess_pp"] == pytest.approx(5.96)
        scored, = summarize(rows, "2026-01-09")
        assert scored["finding"] == "refuted" and scored["outperformed"] == scored["matured"] == 1
        config = AppConfig(data_dir=svc.data_dir, memory_dir=svc.memory_dir,
                           llm=LLMConfig(provider="codex", model="test"))
        fresh = fx.BotDiscovery(svc, bot, lane.plan)
        fresh.review_lessons = True
        with svc.connect(write=True) as db:
            claim = fresh.reserve(db, svc._bot(db, bot), "inspection", config)
            lesson, = claim["packet"]["research_lessons"]
            assert lesson == dict(method="risk", finding="refuted", proposed_probe="earnings",
                                  sessions=2, observations=1, matured=0, outperformed=0)
            assert fx.CODE not in str(lesson) and child["hypothesis_check"]["reason"] not in str(lesson)
            db.rollback()
        with svc.connect(write=True) as db:
            fresh.review_lessons = False
            assert "research_lessons" not in fresh.reserve(db, svc._bot(db, bot), "control", config)["packet"]
            db.rollback()
    msgs = svc.snapshot(bot)["messages"]
    expected = bool(correct) and correct != "same_basis"
    assert len(msgs) == 1 + int(expected)
    if expected:
        assert msgs[-1]["metadata"]["previous_study"] == parent["id"]
        assert "研究更正" in msgs[-1]["content"] and body["correction"] in msgs[-1]["content"]
    else:
        assert child["delivery"]["status"] == "withheld"


def test_conditional_opportunity_has_two_scenarios_and_a_registered_followup(tmp_path, monkeypatch):
    lane = prepare(tmp_path, monkeypatch, opportunity=True)
    delivery.drain(lane.service, lane.bot_id, notify=True)
    item, = review.inbox(lane.service, lane.bot_id)["items"]
    assert item["delivery"]["kind"] == "opportunity"
    msg, = lane.service.snapshot(lane.bot_id)["messages"]
    assert "机会复核" in msg["content"] and "-10.4%" in msg["content"] and "+12.0%" in msg["content"]
    assert str(fx.DAYS[2]) in msg["content"]


def test_lost_receipt_then_expiry_reconciles_without_realerting(tmp_path, monkeypatch):
    lane = prepare(tmp_path, monkeypatch)
    svc, bot = lane.service, lane.bot_id
    original = svc._materialize_publication
    def interrupt(*a, **kw):
        original(*a, **kw)
        raise OSError("power loss")
    monkeypatch.setattr(svc, "_materialize_publication", interrupt)
    with pytest.raises(OSError):
        delivery.drain(svc, bot, notify=True)
    clock(monkeypatch, fx.DAYS[2])
    delivery.drain(svc, bot, notify=True)
    item, = review.inbox(svc, bot)["items"]
    assert item["delivery"]["status"] == "local" and item["delivery"]["reason"] == "expired"
    assert len(svc.snapshot(bot)["messages"]) == 1
    assert not JsonNotificationStore(svc.data_dir/"notifications.jsonl").events(20)


@pytest.mark.parametrize("batch", [True, False])
@pytest.mark.parametrize("interruption", ["after_log", "after_append"])
def test_local_receipt_survives_rollover_and_interrupted_ack(tmp_path, monkeypatch, batch, interruption):
    from trade_compass_agent import concurrency
    from trade_compass_agent.domain import Notification

    monkeypatch.setattr(delivery, "minute", lambda: "20:30")
    lane = prepare(tmp_path, monkeypatch, briefing="21:00" if batch else None)
    monkeypatch.setattr(delivery, "minute", lambda: "21:03")
    service, bot = lane.service, lane.bot_id
    store = JsonNotificationStore(service.data_dir/"notifications.jsonl")
    original = JsonNotificationStore.append
    write = concurrency.atomic_write

    def crash_write(path, *args, **kw):
        write(path, *args, **kw)
        if path == store.path:
            raise OSError("lost log acknowledgement")

    def crash_append(*args, **kw):
        original(*args, **kw)
        raise OSError("lost SQLite acknowledgement")

    with monkeypatch.context() as patch:
        if interruption == "after_log":
            patch.setattr(concurrency, "atomic_write", crash_write)
        else:
            patch.setattr(JsonNotificationStore, "append", crash_append)
        with pytest.raises(OSError):
            delivery.drain(service, bot, notify=True)
    event, = store.events()
    assert event["event_id"].startswith("research-brief:" if batch else "bot-update:research-")
    # A different writer has a smaller retention setting.
    other = JsonNotificationStore(store.path, max_records=100)
    for i in range(other.max_records):
        other.append(Notification(channel="local", title="其他任务", message=str(i)), event_id=str(i))
    assert len(other.events()) == 100 and all(r["channel"] == "local" for r in other.events())
    restarted = BotService(service.data_dir, service.memory_dir)
    delivery.drain(restarted, bot, notify=True)
    assert all(r["channel"] == "local" for r in store.events())
    assert len(restarted.snapshot(bot)["messages"]) == 1
    saved, = review.inbox(restarted, bot)["items"]
    assert saved["delivery"]["status"] == "delivered"


@pytest.mark.parametrize("removed_from_inbox", [False, True])
def test_research_delivery_version_survives_rotation(tmp_path, removed_from_inbox):
    from trade_compass_agent.domain import Notification

    path = tmp_path / "notifications.jsonl"
    store = JsonNotificationStore(path, max_records=100)
    row = Notification(channel="bot:research", title="研究", message="原提醒", severity="info")
    event = "research-brief:" + "a"*64
    store.append(row, event_id=event, once=True)
    if removed_from_inbox:
        for _ in range(100):
            store.append(Notification(channel="web_log", title="消息", message="普通消息", severity="info"))
    before = path.read_bytes()
    reopened = JsonNotificationStore(path)
    reopened.append(row, event_id=event, once=True)
    with pytest.raises(ValueError, match="version"):
        reopened.append(Notification(channel="bot:research", title="研究", message="不同内容", severity="info"),
                        event_id=event, once=True)
    assert path.read_bytes() == before
    assert reopened.received_research("bot:other", {"a"*64}) == set()
    assert reopened.received_research("bot:research", {"a"*64}) == {"a"*64}


@pytest.mark.parametrize("restore", ["same_day", "expired", "revoked"])
@pytest.mark.parametrize("corrupt", [False, True])
def test_pending_research_waits_for_readable_history_and_rechecks_scope(tmp_path, monkeypatch, restore, corrupt):
    from trade_compass_agent.bots.store import MessageInput

    lane = prepare(tmp_path, monkeypatch)
    svc, bot = lane.service, lane.bot_id
    request = MessageInput(request_id="before-break", content="保留已有交流")
    ack = svc.send(bot, request)
    file = svc.sessions.path / (svc.get(bot)["main_session_id"] + ".jsonl")
    original = file.read_bytes()
    if corrupt:
        file.write_bytes(b"{")
    else:
        file.unlink()
    store = JsonNotificationStore(svc.data_dir / "notifications.jsonl")
    svc = BotService(svc.data_dir, svc.memory_dir)
    assert svc.send(bot, request) == ack
    assert svc.snapshot(bot, message_request_id=request.request_id)["message_receipt"] is None
    delivery.drain(svc, bot, notify=True)
    assert not store.events()
    item, = review.inbox(svc, bot)["items"]
    assert item["delivery"]["status"] == "pending"
    assert (file.read_bytes() == b"{") if corrupt else not file.exists()
    file.write_bytes(original)
    if restore == "expired":
        clock(monkeypatch, fx.DAYS[2])
    if restore == "revoked":
        lane.revoke()
    for _ in range(2):
        delivery.drain(BotService(svc.data_dir, svc.memory_dir), bot, notify=True)
    snapshot = svc.snapshot(bot, message_request_id=request.request_id)
    assert snapshot["message_receipt"]["request_id"] == request.request_id
    assert snapshot["messages"][0]["content"] == request.content
    assert file.read_bytes().startswith(original)
    assert len(store.events()) == (restore == "same_day")
    assert len(snapshot["messages"]) == 1 + (restore == "same_day")
    item, = review.inbox(svc, bot)["items"]
    assert item["delivery"]["status"] == ("delivered" if restore == "same_day" else "withheld")


def test_published_inbox_points_at_owner_study_and_respects_stop(tmp_path, monkeypatch):
    from trade_compass_agent.web.api import notifications_payload

    lane = prepare(tmp_path, monkeypatch)
    service, bot = lane.service, lane.bot_id
    config = AppConfig(data_dir=service.data_dir, memory_dir=service.memory_dir)
    delivery.drain(service, bot, notify=True)
    item, = review.inbox(service, bot)["items"]
    notice, = notifications_payload(config, 30)
    target, = notice.bot_research
    assert notice.bot_id == bot and target.report_id == item["id"] and target.id == item["id"]
    assert delivery.deadline(service, item["id"]) is not None
    review.control_research(service, bot, review.ResearchControl(
        action="pause", request_id="pause-before-device", expected_revision=0))
    assert delivery.deadline(service, item["id"]) is None
    assert notifications_payload(config, 30)[0].bot_research == notice.bot_research


def test_legacy_acknowledgements_remain_readable_without_inventing_a_digest(tmp_path, monkeypatch):
    from trade_compass_agent.web.api import notifications_payload
    lane = prepare(tmp_path, monkeypatch)
    svc, bot = lane.service, lane.bot_id
    delivery.drain(svc, bot, notify=True)
    before = svc.snapshot(bot)["messages"]
    with svc.connect(write=True) as db:
        db.execute("ALTER TABLE bot_research_delivery DROP COLUMN target")
    cold = BotService(svc.data_dir, svc.memory_dir)
    delivery.drain(cold, bot, notify=True)
    assert cold.snapshot(bot)["messages"] == before
    item, = review.inbox(cold, bot)["items"]
    assert item["delivery"]["status"] == "delivered"
    notice, = notifications_payload(AppConfig(data_dir=svc.data_dir, memory_dir=svc.memory_dir), 30)
    target, = notice.bot_research
    assert target.id == target.report_id == item["id"]
    with cold.connect() as db:
        assert "target" not in delivery.receipts(db, bot)[item["id"]]


def test_as_of_is_always_read_only_for_delivery(tmp_path):
    from test_discovery_worker import setup
    from trade_compass_agent.bots import discovery
    service, config, args = setup(tmp_path)
    args.local_updates = True
    with pytest.raises(ValueError, match="历史回放"):
        discovery.run(service, config, args)


def test_takeover_only_closes_selected_watch_and_withdraws_pending_message(tmp_path, monkeypatch):
    from test_discovery_review import api
    lane = prepare(tmp_path, monkeypatch)
    svc, bot = lane.service, lane.bot_id
    client = api(monkeypatch, svc)
    path = f"/api/bots/{bot}/discovery"
    item, = client.get(path).json()["items"]
    before = lane.snapshot()
    req = dict(action="takeover", expected_revision=item["takeover_revision"], study_id=item["id"],
               request_id="owner-handles-condition")
    assert client.post(path+"/control", json=req).json()["state"] == "taken_over"
    fresh = BotService(svc.data_dir, svc.memory_dir)
    delivery.drain(fresh, bot, notify=True)
    after = lane.snapshot()
    for key, topic in after["topics"].items():
        if topic["subject"] != fx.CODE:
            assert topic == before["topics"][key]
        else:
            assert topic["status"] == "closed" and topic["reserve"] == 0
    assert before["used"] == after["used"]
    assert client.post(path+"/control", json=req).json()["state"] == "taken_over"
    assert client.post(path+"/control", json=dict(req, request_id="stale-takeover")).status_code == 409
    view = review.inbox(fresh, bot)
    record, = view["items"]
    assert view["active"] and record["condition"]["state"] == "taken_over"
    assert record["id"] == item["id"] and not record["follow_up"] and not fresh.snapshot(bot)["messages"]
    fx.step(lane, fx.sc.PriorityChoice(selection=None, preference="stop", outside_board="B", decision_test="现金差异",
                                      alternative_question="持续性", reason="依据不足"))
    fx.step(lane, fx.sc.marginal.Reopen(reason="暂无其他证据", decision="stop"))
    fx.advance(lane, 2)
    assert not lane.snapshot()["topics"]["new/"+fx.CODE]["pending"]


@pytest.mark.parametrize("mode", ["later", "urgent", "expired", "disabled", "missing", "lost", "takeover"])
def test_briefing_and_immediate_have_independent_receipts(tmp_path, monkeypatch, mode):
    minute = ["20:15"]
    monkeypatch.setattr(delivery, "minute", lambda: minute[0])
    monkeypatch.setattr(fx, "QUOTE", "应收票据到期仍未收回，核对期限为2026年1月6日20：30")
    lane = prepare(tmp_path, monkeypatch, briefing="21:00", cutoff="20:31" if mode == "missing" else
                   "20:30" if mode in ("urgent", "expired") else None)
    svc, bot = lane.service, lane.bot_id
    if mode == "expired":
        minute[0] = "20:30"
    delivery.drain(svc, bot, notify=True)
    notices = JsonNotificationStore(svc.data_dir/"notifications.jsonl")
    assert len(svc.snapshot(bot)["messages"]) == int(mode != "expired")
    assert len(notices.events(20)) == int(mode == "urgent")
    if mode == "takeover":
        row, = review.inbox(svc, bot)["items"]
        review.control_research(svc, bot, review.ResearchControl(
            action="takeover", expected_revision=0, request_id="take-before-brief", study_id=row["id"]))
    minute[0] = "21:00"
    if mode == "lost":
        fn = JsonNotificationStore.append
        def interrupted(*a, **kw):
            fn(*a, **kw)
            raise OSError("lost")
        with monkeypatch.context() as m:
            m.setattr(JsonNotificationStore, "append", interrupted)
            with pytest.raises(OSError):
                delivery.drain(svc, bot, notify=True)
    fresh = BotService(svc.data_dir, svc.memory_dir)
    for _ in range(2):
        delivery.drain(fresh, bot, notify=mode != "disabled")
    sent = notices.events(20)
    assert len(sent) == int(mode not in ("disabled", "expired", "takeover"))
    if sent:
        assert ("简报" in sent[0]["title"]) == (mode != "urgent")
    assert len(fresh.snapshot(bot)["messages"]) == int(mode != "expired")


def test_one_brief_for_two_independent_conclusions(tmp_path, monkeypatch):
    import test_discovery_drivers as drivers
    from trade_compass_agent.web.api import notifications_payload

    clock(monkeypatch, fx.DAYS[1])
    minute = ["20:00"]
    monkeypatch.setattr(delivery, "minute", lambda: minute[0])
    original = drivers.paired_frame
    def dated(data, pending):
        original(data, pending)
        data["captured"] = data["day"]+"T19:45:00+08:00"
    monkeypatch.setattr(drivers, "paired_frame", dated)
    lane = drivers.setup_lane(tmp_path, monkeypatch)
    lane.brief_at = "21:00"
    svc, bot = lane.service, lane.bot_id
    for i in (0, 2):
        drivers.fetch(lane, i)
        fields = drivers.finish(i, link=False).model_dump()
        fields.update(method="risk", signal="risk", attention="review", quote=drivers.TEXTS[i])
        fields["expectation"].update(verdict="risk", variant="价格敞口未对冲")
        execute(lane, fx.sc.OperatingStudy(**fields))
        delivery.drain(svc, bot, notify=True)
    assert len(svc.snapshot(bot)["messages"]) == 2
    notices = JsonNotificationStore(svc.data_dir/"notifications.jsonl")
    assert not notices.events(5)
    minute[0] = "21:01"
    delivery.drain(svc, bot, notify=True)
    delivery.drain(BotService(svc.data_dir, svc.memory_dir), bot, notify=True)
    brief, = notices.events(5)
    assert all(drivers.CODES[i] in brief["message"] for i in (0, 2))
    config = AppConfig(data_dir=svc.data_dir, memory_dir=svc.memory_dir)
    notice, = notifications_payload(config, 30)
    assert [t.subject for t in notice.bot_research] == [drivers.CODES[i] for i in (0, 2)]
    with svc.connect() as db:
        reverse = [t.id for t in reversed(notice.bot_research)]
        assert [t["subject"] for t in delivery.notification_targets(svc, db, bot, reverse)] == [
            drivers.CODES[i] for i in (0, 2)]
    assert {r["delivery"]["status"] for r in review.inbox(svc, bot)["items"]} == {"delivered"}


@pytest.mark.parametrize("portable", [True, False])
def test_restore_preserves_unacknowledged_brief(tmp_path, monkeypatch, portable):
    from trade_compass_agent import concurrency
    from trade_compass_agent.domain import Notification
    from trade_compass_agent.portability import create_portable_export, import_portable_export
    from trade_compass_agent.recovery import (
        BackupValidationError, RecoveryLayout, create_backup, restore_backup,
    )

    monkeypatch.setattr(delivery, "minute", lambda: "20:30")
    lane = prepare(tmp_path, monkeypatch, briefing="21:00")
    svc, bot = lane.service, lane.bot_id
    store = JsonNotificationStore(svc.data_dir / "notifications.jsonl")
    store.append(Notification(channel="local", title="其他任务", message="old"))
    layout = RecoveryLayout(config_path=tmp_path / "config.yaml", env_path=tmp_path / ".env",
                            mcp_path=tmp_path / "mcp.json", data_dir=svc.data_dir,
                            memory_dir=svc.memory_dir, backup_dir=tmp_path / "backups")
    layout.config_path.write_text("profile: local\n")
    save, restore = ((create_portable_export, import_portable_export) if portable
                     else (create_backup, restore_backup))
    delivery.drain(svc, bot, notify=True)
    old = save(layout=layout).path
    monkeypatch.setattr(delivery, "minute", lambda: "21:03")
    write = concurrency.atomic_write

    def interrupt(path, *args, **kwargs):
        write(path, *args, **kwargs)
        if path == store.path:
            raise OSError("lost log acknowledgement")

    with monkeypatch.context() as patch:
        patch.setattr(concurrency, "atomic_write", interrupt)
        with pytest.raises(OSError, match="lost log"):
            delivery.drain(svc, bot, notify=True)
    before = store.events()
    assert before[-1]["event_id"].startswith("research-brief:")
    assert restore(old, layout=layout).conflicts == ("data/notifications.jsonl",)
    with pytest.raises(BackupValidationError):
        restore(old, layout=layout, force=True)
    assert not store._receipts.exists()
    assert store.events() == before
    matched = save(layout=layout).path
    assert restore(matched, layout=layout, force=True).recovery_backup
    restarted = BotService(svc.data_dir, svc.memory_dir)
    delivery.drain(restarted, bot, notify=True)
    assert store.events() == before
    assert review.inbox(restarted, bot)["items"][0]["delivery"]["status"] == "delivered"


@pytest.mark.parametrize("limit,count", [(1000, 550), (100, 100), (500, 500)])
@pytest.mark.parametrize("briefing", [None, "21:00"])
def test_research_respects_shared_inbox_retention(tmp_path, monkeypatch, limit, count, briefing):
    monkeypatch.setattr(delivery, "minute", lambda: "20:30")
    lane = prepare(tmp_path, monkeypatch, briefing=briefing)
    svc = lane.service
    store = JsonNotificationStore(svc.data_dir / "notifications.jsonl", limit)
    store.path.write_text("".join(json.dumps(dict(channel="local", event_id=str(i), title="其他任务",
                                                  message="old", severity="info")) + "\n" for i in range(count)))
    monkeypatch.setattr(delivery, "minute", lambda: "21:03")
    delivery.drain(svc, lane.bot_id, notify=True, max_records=limit)
    rows = store.events(None)
    assert rows[-1]["channel"] == f"bot:{lane.bot_id}"
    assert [row["event_id"] for row in rows[:-1]] == [str(i) for i in range(max(0, count+1-limit), count)]
