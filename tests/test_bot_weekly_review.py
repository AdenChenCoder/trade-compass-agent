"""Consumer checks for the scheduled weekly summary and its historical records."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import date, timedelta
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from test_bot_close_review import approve, ask, market, model_receipts, run as close_run, scene as close_scene
from test_bot_order_cards_and_conditional_orders import propose, resolve, scene as order_scene
from test_bot_premarket_activity import HYPOTHESIS, _continue_work, _new_work, _publish
from test_bot_premarket_delivery import _setup
from trade_compass_agent.bots import weekly_review
from trade_compass_agent.bots.models import Action, ControlInput, CreateBot, ResponsibilitySpec, primary_capabilities
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.mobile.api import create_mobile_app
from trade_compass_agent.mobile.identity import load_or_create_identity
from trade_compass_agent.mobile.pairing import DeviceStore
from trade_compass_agent.ops.builtin_job_delivery import BuiltinJobDeliveryStore
from trade_compass_agent.ops.job_definition import DeliveryConfig
from trade_compass_agent.ops.session_cleanup import sweep_scheduler_sessions
from trade_compass_agent.ops.tick_scheduler import TickScheduler
from trade_compass_agent.ops.trading_calendar import prev_trading_day
from trade_compass_agent.runtime.bot_report_publication import Publication, persist_publication
from trade_compass_agent.runtime.session import SessionMessageRecord
from trade_compass_agent.runtime.workflows.inspection import receipt_path, save_receipt


def weekly_run(config, *, trigger="scheduler"):
    scheduler = TickScheduler(config)
    job = replace(scheduler.registry.get("weekly"), agent_session=None, delivery=DeliveryConfig(channels=("web_log",)))
    return asyncio.run(scheduler.executor.execute(job, trigger=trigger, as_of=weekly_review.market_now().date()))


def freeze_weekly(monkeypatch, *, failure=False, degraded=False):
    monkeypatch.setattr(weekly_review, "market_now", lambda: market("2026-12-05", 10, 0))

    def run(workflow, inputs, **kwargs):
        assert workflow == "weekend_review" and kwargs["run_id"] == inputs["run_id"]
        assert inputs["as_of"] == "2026-12-05"
        if failure:
            raise ValueError("fixed strategy failure")
        return {"run_id": inputs["run_id"], "degraded": degraded, "data": {"analysis": "策略任务原文"}}

    monkeypatch.setattr("trade_compass_agent.runtime.workflows.engine.run_workflow_asset_by_id", run)


def reviews(service, bot):
    return [m for m in service.snapshot(bot)["messages"] if m.get("metadata", {}).get("weekly_run_id")]


def test_paired_device_reads_only_the_published_weekly_strategy(tmp_path, monkeypatch):
    config, service, bot, *_ = _setup(tmp_path)
    monkeypatch.setenv("TRADE_COMPASS_DATA_DIR", str(config.data_dir))
    monkeypatch.setenv("TRADE_COMPASS_MEMORY_DIR", str(config.memory_dir))
    at = market("2026-12-05", 10, 0)
    monkeypatch.setattr(weekly_review, "market_now", lambda: at)
    step = "agent_strategy_review"

    def run(_workflow, inputs, **kwargs):
        run_id, day = kwargs["run_id"], inputs["as_of"]
        incomplete = day == "2026-12-12"
        body = f"## 已发布正文 {day}" + ("\n\n期末行情待核对。" if incomplete else "")
        result = {"schema_version": 1, "status": "incomplete" if incomplete else "complete"}
        proof = Publication(body, result, {"schema_version": 1, "run_id": run_id,
                                         "verification": result, "published_document": {"items": []}})
        verification = {**result, **persist_publication(config.data_dir, proof)}
        session_id = f"scheduler-weekly-{run_id}-{day}"
        service.sessions.append_once(session_id, SessionMessageRecord(
            "assistant", body, verification=verification, message_id=uuid4().hex,
        ))
        data = {"analysis": body, "verification": verification, "session_id": session_id}
        save_receipt(config.data_dir / "workflow_runs" / run_id, step, json.dumps({"data": data}))
        return {"run_id": run_id, "data": data, "degraded": incomplete,
                "verification": {"steps": {step: verification}}}

    monkeypatch.setattr("trade_compass_agent.runtime.workflows.engine.run_workflow_asset_by_id", run)
    previous = weekly_run(config)
    service.flush_outbox()
    unpublished = weekly_run(config, trigger="api")
    at += timedelta(days=7)
    latest = weekly_run(config)
    service.flush_outbox()
    other = service.create(CreateBot(name="专员", instructions="只读研究", request_id=uuid4().hex))
    assert len(reviews(service, bot)) == 2

    directory = config.data_dir / "mobile"
    identity = load_or_create_identity(directory)
    devices = DeviceStore(directory)
    secret = token_urlsafe(32)
    claim = devices.claim(devices.create_invitation()["invitation"], "核对周报", secret)
    headers = {"Authorization": f"Bearer {secret}"}
    path = f"/mobile/v1/bots/{bot}/weekly-reviews"
    mobile = TestClient(create_mobile_app(config, devices, identity), base_url="https://computer")
    assert mobile.get(f"{path}/{previous.id}").status_code == 401
    assert mobile.get(f"{path}/{previous.id}", headers=headers).status_code == 403
    devices.approve(claim["device_id"], claim["verification_code"])
    mobile = TestClient(create_mobile_app(config, DeviceStore(directory), identity), base_url="https://computer")
    old = mobile.get(f"{path}/{previous.id}", headers=headers)
    assert old.json() == {"status": "completed", "report": "## 已发布正文 2026-12-05"}
    assert old.headers["cache-control"] == "no-store"
    assert mobile.get(f"{path}/{latest.id}", headers=headers).json() == {
        "status": "degraded", "report": "## 已发布正文 2026-12-12\n\n期末行情待核对。",
    }
    assert mobile.get(f"/mobile/v1/bots/{other['id']}/weekly-reviews/{previous.id}", headers=headers).status_code == 404
    assert mobile.get(f"{path}/{unpublished.id}", headers=headers).status_code == 404

    old_session_id = f"scheduler-weekly-{previous.id}-2026-12-05"
    assert service.sessions.load(old_session_id) is not None
    assert sweep_scheduler_sessions(config.data_dir, now=date(2026, 12, 14), force=True) == 2
    assert service.sessions.load(old_session_id) is None
    assert mobile.get(f"{path}/{previous.id}", headers=headers).json() == old.json()

    path_to_receipt = receipt_path(config.data_dir / "workflow_runs" / previous.id, step)
    saved = path_to_receipt.read_text()
    path_to_receipt.write_text(saved.replace("2026-12-05", "2026-12-06", 1))
    assert mobile.get(f"{path}/{previous.id}", headers=headers).status_code == 409
    path_to_receipt.unlink()
    assert mobile.get(f"{path}/{previous.id}", headers=headers).status_code == 409
    path_to_receipt.write_text(saved)
    assert mobile.get(f"{path}/{previous.id}", headers=headers).json() == old.json()
    proof_id = json.loads(json.loads(saved)["output"])["data"]["verification"]["artifact_id"]
    proof = config.data_dir / "report_artifacts" / f"{proof_id}.json"
    intact = proof.read_bytes()
    proof.write_bytes(intact + b" ")
    assert mobile.get(f"{path}/{previous.id}", headers=headers).status_code == 409
    proof.write_bytes(intact)
    assert mobile.get(f"{path}/{previous.id}", headers=headers).json() == old.json()
    devices.revoke(claim["device_id"])
    assert mobile.get(f"{path}/{previous.id}", headers=headers).status_code == 401


def seed_rich_week(tmp_path, monkeypatch):
    scene = close_scene.__wrapped__(tmp_path, monkeypatch)
    service, bot, config, at = scene
    approve(service, bot, ask(service, bot))
    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client", lambda *_: model_receipts())
    close_run(scene, day="2026-11-27", verdict="supported", price=32.)
    close_run(scene, day="2026-11-30", verdict="contradicted", price=29., source="sample")
    service, bot = close_run(scene, day="2026-12-01", verdict="contradicted", price=29.)
    close_ids = [item["id"] for item in service.snapshot(bot)["artifacts"]]
    at[0] = market("2026-12-02")
    study_id, source = _new_work(service, bot, HYPOTHESIS)
    first = _publish(service, bot, study_id, source, "insufficient", reason="缺少原公告。",
                     conditions=["同一场会议"], action_kind="publish_finding")
    followup = _continue_work(service, bot, study_id)
    second = _publish(service, bot, study_id, source, "supported", reason="发行人披露议案获得通过。",
                      conditions=["同一场会议"], extra_source=followup)
    service.finish(service.claim("coordinate"), Action(kind="reply", text="资料已归入原研究。"))
    order = order_scene.__wrapped__(tmp_path, monkeypatch)
    at[0] = market("2026-12-03", 10, 5)
    order[-1].value = at[0]
    card = propose(order)
    order[-1].price = 10.08
    assert resolve(order, card)["status"] == "executed"
    at[0] = market("2026-12-04", 10, 5)
    order[-1].value, order[-1].price = at[0], 10.0
    propose(order)
    expired, = [item for item in service.snapshot(bot)["attentions"]
                if item["kind"] == "order_card" and item["state"] == "open"]
    order[-1].price = 10.22
    assert resolve(order, expired)["status"] == "waiting_price"
    at[0] = market("2026-12-04", 12, 0)
    order[-1].value = at[0]
    service.maintain(config=order[1])
    return config, service, bot, close_ids, [first["id"], second["id"]], card["id"], expired["id"]


def test_weekly_report_joins_owned_versions_and_real_simulated_order_outcomes(tmp_path, monkeypatch):
    freeze_weekly(monkeypatch)
    config, service, bot, close_ids, study_ids, card, expired = seed_rich_week(tmp_path, monkeypatch)
    before = (config.data_dir / "paper_trades.jsonl").read_bytes()
    assert weekly_run(config, trigger="api").status == "completed"
    assert weekly_run(config, trigger="cli").status == "completed"
    service.flush_outbox()
    assert not reviews(service, bot)
    run = weekly_run(config)
    assert run.status == weekly_run(config).status == "completed"
    service = BotService(config.data_dir, config.memory_dir)
    service.flush_outbox()
    service.flush_outbox()
    message, = reviews(service, bot)
    content = message["content"]
    assert message["metadata"]["weekly_run_id"] == run.id
    assert "## 周末回顾" in content and "11-28 10:00 至 12-05 10:00（上海时间）" in content
    assert all(f"#bot-artifact-{identifier}" in content for identifier in close_ids + study_ids)
    assert "第 2 版" in content and "另有 2 条复查或研究结果待核实" in content
    assert f"#bot-attention-{card}" in content and f"#bot-attention-{expired}" in content
    assert "主模拟账本记有 1 笔成交" in content and "较卡片参考价 +0.08 元/股" in content
    assert "到期未成交 1 笔" in content and "缺少足够的连续核对记录" in content
    assert (config.data_dir / "paper_trades.jsonl").read_bytes() == before


@pytest.mark.parametrize("case", ["normal", "degraded", "failed", "old_week", "pause", "delivery_disabled", "new_primary", "no_portfolio"])
def test_weekly_publication_rechecks_authority_and_retains_run_status(tmp_path, monkeypatch, case):
    freeze_weekly(monkeypatch, failure=case == "failed", degraded=case == "degraded")
    config, service, bot, *_ = _setup(tmp_path)
    run = weekly_run(config)
    spec = service.get(bot)

    def control(bot_id, action):
        record = service.get(bot_id)
        service.control(bot_id, ControlInput(action=action, request_id=uuid4().hex, expected_revision=record["revision"]))

    if case == "old_week":
        monkeypatch.setattr(weekly_review, "market_now", lambda: market("2026-12-07", 9, 0))
    elif case == "pause":
        control(bot, "pause_autonomy")
    elif case == "delivery_disabled":
        BuiltinJobDeliveryStore(config.data_dir / "scheduler.db").set("weekly", ())
    elif case == "new_primary":
        other = service.create(CreateBot(name="另一个席位", instructions="独立研究席位", request_id=uuid4().hex,
                                         capabilities=primary_capabilities()))
        control(other["id"], "set_primary")
    elif case == "no_portfolio":
        spec["spec"]["capabilities"]["portfolio_readonly"] = False
        with service.connect(write=True) as db:
            db.execute("UPDATE bots SET spec=? WHERE id=?", (json.dumps(spec["spec"]), bot))
    service = BotService(config.data_dir, config.memory_dir)
    service.flush_outbox()
    if case in {"old_week", "pause", "delivery_disabled", "new_primary"}:
        assert reviews(service, bot) == []
        if case == "new_primary":
            assert reviews(service, other["id"]) == []
        return
    message, = reviews(service, bot)
    content = message["content"]
    assert f"/jobs/weekly/workspace?run={run.id}" in content
    assert ("周度策略分析未完成" in content) == (case == "failed")
    assert ("周度策略分析部分完成" in content) == (case == "degraded")
    assert ("主模拟账户读取权限未开启" in content) == (case == "no_portfolio")
    assert ("主模拟账本记有 0 笔" in content) == (case != "no_portfolio")
    assert not (config.data_dir / "notifications.jsonl").exists()
    if case == "failed":
        assert service.read_weekly_report(bot, run.id) == {"status": "failed", "report": None}


def test_twenty_trading_days_require_continuity_for_each_active_scope(tmp_path, monkeypatch):
    freeze_weekly(monkeypatch)
    config, service, bot, *_ = _setup(tmp_path)
    cutoff = weekly_review.market_now()
    day = cutoff.date()
    checked = []
    for _ in range(20):
        day = prev_trading_day(day)
        checked.append(day)
    monkeypatch.setattr("trade_compass_agent.bots.store.now", lambda: weekly_review._utc(market(str(day - timedelta(days=1)))))
    with service.connect(write=True) as db:
        for objective, missing in (("持续核对成交量命题", False), ("资料有缺口的命题", True)):
            rid = service._responsibility(db, bot, ResponsibilitySpec(objective=objective, trigger={"kind": "close_review"}))
            for day in checked:
                incomplete = day == checked[6] and missing
                launch = market(str(day))
                db.execute("INSERT INTO bot_close_checks(responsibility_id,responsibility_revision,day,state,started_at,version) "
                           "VALUES(?,1,?,?,?,?)", (rid, str(day), "incomplete" if incomplete else "unchanged",
                                                  weekly_review._utc(launch), None if incomplete else 3))
    run = weekly_run(config)
    service.flush_outbox()
    message, = reviews(service, bot)
    assert message["metadata"]["weekly_run_id"] == run.id
    assert "持续核对成交量命题 · 连续 20 个交易日结论一致" in message["content"]
    assert "资料有缺口的命题" not in message["content"] and "另有 1 项职责缺少足够的连续核对记录" in message["content"]
    assert len([r for r in service.snapshot(bot)["responsibilities"] if r["state"] == "active"]) == 2
