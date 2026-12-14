"""Exercise the background summary through the scheduled job and Bot transcript."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from uuid import uuid4

import pytest

from bot_contract_helpers import report_reply
from test_bot_premarket_delivery import _clock, _read, _reports, _run, _setup
from trade_compass_agent.bots.models import Action, CreateBot, MessageInput, SourceInput, StudyDocument
from trade_compass_agent.bots.publication import study_document
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.llm.providers import ChatMessage
from trade_compass_agent.runtime.bot_report_contract import verification_result
from trade_compass_agent.runtime.bot_report_publication import persist_publication, publish_report


HYPOTHESIS = "需要核对董事会会议是否通过现金分红议案。"
TITLE = "核对 [董事会分红议案]"
SOURCE_REASON = "会议公告记载议案获通过，下一步可核对实施公告。"


def _new_work(service, bot_id, title):
    service.send(bot_id, MessageInput(request_id=uuid4().hex, content=HYPOTHESIS,
                 sources=[SourceInput(name="需验证的笔记", content=HYPOTHESIS)]))
    coord = service.claim("coordinate")
    assert coord["bot"]["id"] == bot_id
    source_id = coord["event"]["payload"]["source_ids"][-1]
    service.finish(coord, Action(kind="start_work", title=title, objective=HYPOTHESIS))
    return service.snapshot(bot_id)["work"][0]["id"], source_id


def _continue_work(service, bot_id, work_id):
    work = next(item for item in service.snapshot(bot_id)["work"] if item["id"] == work_id)
    reply = service.send(bot_id, MessageInput(
        request_id=uuid4().hex, work_id=work_id, expected_work_revision=work["revision"],
        content="继续核对同一场会议的原公告。",
        sources=[SourceInput(name="董事会会议公告", content="董事会会议审议通过现金分红议案。")],
    ))
    return reply["source_ids"][-1]


def _review_reply(system, user):
    reply = report_reply([ChatMessage(role="system", content=system), ChatMessage(role="user", content=user)])
    assert reply is not None
    return reply.content


def _publish(service, bot_id, work, source, assessment, *, reason, conditions, extra_source=None, model=_review_reply,
             action_kind="finish_work", assumptions=()):
    claim = service.claim("work", work_id=work)
    assert claim
    study = StudyDocument(title=TITLE, assumptions=list(assumptions), claims=[dict(
        id=uuid4().hex, source_id=source, quote=HYPOTHESIS, statement=HYPOTHESIS,
        testability="source_check", assessment=assessment, conditions=conditions, reason=reason,
    )])
    evidence = [("bot_read_source", json.dumps(service.read_source(bot_id, sid), ensure_ascii=False))
                for sid in (source, extra_source) if sid]
    publication = publish_report(
        task="从会议资料核对议案，缺少原件时保留证据缺口。",
        draft=study.model_dump_json(), tool_results=evidence, run_scope=claim["session_id"],
        run_id=claim["run_id"], call=model, prepared_document=study_document(study, evidence, claim["session_id"]),
    )
    assert publication.verification["status"] == "complete", publication.verification
    reference = persist_publication(service.data_dir, publication)
    service.finish(claim, Action(kind=action_kind, text=publication.text, study=study, material_change=False),
                   verification={**publication.verification, **reference, "study_presentation": "reviewed_report"})
    return next(row for row in service.snapshot(bot_id)["artifacts"] if row["run_id"] == claim["run_id"])


@pytest.mark.parametrize("scenario", ["changed", "same", "different_scope", "different_assumptions", "lost_previous", "missing_current", "late"])
def test_brief_uses_owned_published_versions_and_compares_the_same_claim(tmp_path, monkeypatch, scenario):
    _reports(monkeypatch)
    config, service, bot_id, scheduler, job = _setup(tmp_path)
    monkeypatch.setattr("trade_compass_agent.bots.store.now",
                        lambda: _clock(17, date=1).astimezone(timezone.utc).isoformat())
    work, source = _new_work(service, bot_id, TITLE)
    old = _publish(service, bot_id, work, source, "insufficient", reason="缺少会议公告原件。",
                   conditions=["核对同一场会议", "采用发行人公告"], action_kind="publish_finding")
    followup = _continue_work(service, bot_id, work)
    second = _publish(service, bot_id, work, source, "insufficient" if scenario == "same" else "supported",
                      extra_source=followup, reason="现有公告不足以确认适用范围。" if scenario == "same" else SOURCE_REASON,
                      assumptions=["本轮同时检查另一批文件。"] if scenario == "different_assumptions" else [],
                      conditions=["采用发行人公告", "核对另一场会议" if scenario == "different_scope" else "核对同一场会议"])
    assert second["revision"] == 2 and old["id"] != second["id"]
    if scenario in {"lost_previous", "missing_current"}:
        unreadable = old if scenario == "lost_previous" else second
        artifact = service.read_artifact(bot_id, unreadable["id"])
        (config.data_dir / artifact["path"]).write_text("replaced")

    notifications = config.data_dir / "notifications.jsonl"
    before = notifications.read_bytes()
    run = _run(scheduler, job)
    assert run.status == "completed"
    if scenario == "late":
        monkeypatch.setattr("trade_compass_agent.bots.premarket.market_now", lambda: _clock(9, 30))
    reopened = BotService(config.data_dir, config.memory_dir)
    reopened.flush_outbox()
    briefing, = _read(reopened, bot_id)
    content = briefing["content"]
    if scenario == "late":
        assert "盘前简报补验" in content and "后台核验" not in content
        assert old["id"] not in content and second["id"] not in content
        return
    assert "后台核验（2026-12-01）" in content
    assert "开盘前核对自己的计划" in content
    if scenario == "missing_current":
        assert "成果暂时无法读取" in content
        assert "核验完成 0 项，另有 1 项待核实" in content
        assert f"#bot-artifact-{second['id']}" not in content
    else:
        assert f"#bot-artifact-{second['id']}" in content
        assert "核验完成 1 项" in content
        assert reopened.read_artifact(bot_id, second["id"])["content"]["study"]["claims"][0]["assessment"] == (
            "insufficient" if scenario == "same" else "supported"
        )
    assert ("→ 有支持证据" in content) == (scenario == "changed")
    assert (f"#bot-artifact-{old['id']}" in content) == (scenario == "changed")
    assert ("部分观点无法在两版间逐一对应" in content) == (scenario == "different_scope")
    assert ("两版研究前提不同" in content) == (scenario == "different_assumptions")
    assert ("上版成果待核实" in content) == (scenario == "lost_previous")
    assert (SOURCE_REASON in content) == (scenario == "changed")
    assert notifications.read_bytes() == before
    reopened.flush_outbox()
    assert _read(reopened, bot_id) == [briefing]


def test_summary_covers_the_previous_trading_day_and_weekend_with_own_terminal_receipts(tmp_path, monkeypatch):
    monday = datetime(2026, 11, 30, 8, 50, tzinfo=_clock().tzinfo)
    _reports(monkeypatch, clock=lambda: monday)
    config, service, bot_id, scheduler, job = _setup(tmp_path)
    other_bot = service.create(CreateBot(request_id=uuid4().hex, name="专员", instructions="核对资料"))["id"]

    def background(owner, title, day, hour, *, state="complete"):
        stamp = datetime(2026, 11, day, hour, tzinfo=monday.tzinfo).astimezone(timezone.utc).isoformat()
        monkeypatch.setattr("trade_compass_agent.bots.store.now", lambda: stamp)
        work, _ = _new_work(service, owner, title)
        claim = service.claim("work", work_id=work)
        verification = verification_result([]) if state == "complete" else None
        service.finish(claim, Action(kind="finish_work", text="资料处理已记录。"), verification=verification)

    background(bot_id, "周四核验", 26, 16)
    background(bot_id, "周五核验", 27, 16)
    background(other_bot, "专员核验", 29, 17)
    background(bot_id, "周日核验", 29, 19)
    background(bot_id, "只完成执行", 29, 20, state="unknown")
    background(bot_id, "周一凌晨核验", 30, 0)
    notifications = config.data_dir / "notifications.jsonl"
    before = notifications.read_bytes()
    _run(scheduler, job)
    service.flush_outbox()
    briefing, = _read(service, bot_id)
    content = briefing["content"]
    assert "后台核验（2026-11-27 至 2026-11-29）" in content
    assert "核验完成 2 项" in content
    assert "周五核验 · 核验完成" in content and "周日核验 · 核验完成" in content
    assert all(title not in content for title in ("周四核验", "专员核验", "只完成执行", "周一凌晨核验"))
    assert notifications.read_bytes() == before


def test_a_later_failed_check_does_not_borrow_prior_success(tmp_path, monkeypatch):
    _reports(monkeypatch)
    config, service, bot_id, scheduler, job = _setup(tmp_path)
    started = [_clock(15, date=1)]
    monkeypatch.setattr("trade_compass_agent.bots.store.now", lambda: started[0].astimezone(timezone.utc).isoformat())
    work, source = _new_work(service, bot_id, TITLE)
    baseline = _publish(service, bot_id, work, source, "insufficient", reason="缺少公告原件。",
                        conditions=["核对同一场会议"], action_kind="publish_finding")
    started[0] = _clock(17, date=1)
    service.fail(service.claim("work", work_id=work), "研究执行中断", timed_out=True)
    _run(scheduler, job)
    service.flush_outbox()
    briefing, = _read(service, bot_id)
    assert "核验完成 0 项，另有 1 项待核实" in briefing["content"]
    assert "本轮核验未完成" in briefing["content"]
    assert baseline["id"] not in briefing["content"]
    assert service.read_artifact(bot_id, baseline["id"])["revision"] == 1
