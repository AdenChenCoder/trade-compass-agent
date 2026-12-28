from datetime import datetime
from uuid import uuid4

import pytest

from trade_compass_agent.bots import store
from trade_compass_agent.bots.cascades import SHANGHAI
from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.models import Action, ControlInput, MessageInput
from trade_compass_agent.bots.runtime import BotExecutor
from trade_compass_agent.bots.store import BotError, BotService


GOLD_REQUEST = "持续关注黄金走势，寻找合适的买点"


def plan(quote):
    return {
        "kind": "start_work", "title": "持续研究黄金",
        "objective": "以可核对的境内黄金 ETF 日线观察趋势与买点条件。",
        "tracking": {"quote": quote, "review_time": "15:30"},
    }


@pytest.mark.parametrize("request_text", [GOLD_REQUEST, "黄金这块接下来帮我盯着，有适合切入的情况再告诉我"])
def test_general_tracking_planner_uses_entire_user_request_and_rejects_unquoted_authority(request_text, monkeypatch):
    event = {"kind": "user_message", "payload": {"content": request_text}}
    monkeypatch.setattr(BotExecutor, "_review_user_request", staticmethod(
        lambda config, text, guide, cancelled: plan(text),
    ))
    assert BotExecutor._close_request(None, event, None) is None
    picked = BotExecutor._tracking_request(None, event, None)
    assert picked.tracking.quote == request_text
    assert BotExecutor._tracking_action("今天黄金怎么样", plan(request_text)) is None
    assert BotExecutor._tracking_request(None, {**event, "payload": {**event["payload"], "taint": "external"}}, None) is None


def test_tracking_runs_now_and_on_later_market_days_until_stopped(tmp_path, monkeypatch):
    clock = [datetime(2026, 12, 5, 20, 0, tzinfo=SHANGHAI)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz else clock[0].replace(tzinfo=None)

    monkeypatch.setattr(store, "datetime", Clock)
    service = BotService(tmp_path / "data", tmp_path / "memory")
    bot = service.ensure_primary_bot()
    origin = service.send(bot, MessageInput(request_id=uuid4().hex, content=GOLD_REQUEST))
    service.finish(service.claim("coordinate"), Action.model_validate(plan(GOLD_REQUEST)))
    first, = service.snapshot(bot)["work"]
    assert first["origin_event_id"] == origin["event_id"]
    assert first["objective"] == GOLD_REQUEST
    assert first["next_review_at"].startswith("2026-12-07T07:30")
    assert service.snapshot(bot)["attentions"] == []
    assert "首轮研究已排队" in service.snapshot(bot)["messages"][-1]["content"]

    initial = service.claim("work")
    context = BotRuntimeContext(service, initial)
    assert "get_bars" in context.allowed_tools
    assert {"bot_trade_lab", "bot_create_lab", "bot_use_tool"}.isdisjoint(context.allowed_tools)
    with pytest.raises(BotError, match="只读"):
        service.finish(initial, Action(kind="propose_rules", proposed_rules="未经同意写入"))
    service.finish(initial, Action(kind="finish_work", text="首轮行情已核对。"))
    assert service.snapshot(bot)["work"][0]["state"] == "waiting_source"

    reopened = BotService(service.data_dir, service.memory_dir)
    clock[0] = datetime(2026, 12, 7, 15, 29, tzinfo=SHANGHAI)
    reopened.maintain()
    assert reopened.claim("work") is None
    for day in (7, 8, 9, 10, 11, 14, 15):
        clock[0] = datetime(2026, 12, day, 15, 31, tzinfo=SHANGHAI)
        reopened.maintain()
        reopened.maintain()
        claim = reopened.claim("work")
        assert claim["work"]["id"] == first["id"]
        assert claim["work_plan"].startswith("以可核对")
        reopened.finish(claim, Action(kind="finish_work", text="没有新的信号。", material_change=False))
        assert reopened.claim("work") is None
    assert [m["content"] for m in reopened.snapshot(bot)["messages"]][-1] == "首轮行情已核对。"
    state = reopened.snapshot(bot)
    assert state["work"][0]["revision"] == 8

    reopened.control(bot, ControlInput(request_id=uuid4().hex, action="stop_work", target_id=first["id"],
                                      expected_revision=state["bot"]["revision"]))
    clock[0] = datetime(2026, 12, 16, 16, 0, tzinfo=SHANGHAI)
    reopened.maintain()
    assert reopened.claim("work") is None
    assert "next_review_at" not in reopened.snapshot(bot)["work"][0]

def test_scheduled_research_retains_review_focus_across_restart(tmp_path, monkeypatch):
    from trade_compass_agent.runtime.bot_report_contract import verification_result
    from trade_compass_agent.runtime.bot_report_publication import Publication, persist_publication

    clock = [datetime(2026, 12, 7, 16, 0, tzinfo=SHANGHAI)]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz else clock[0].replace(tzinfo=None)

    monkeypatch.setattr(store, "datetime", Clock)
    service = BotService(tmp_path / "data", tmp_path / "memory")
    bot = service.ensure_primary_bot()
    service.send(bot, MessageInput(request_id=uuid4().hex, content=GOLD_REQUEST))
    initial = plan(GOLD_REQUEST)
    initial["tracking"].update(interval_sessions=2, sessions=2)
    service.finish(service.claim("coordinate"), Action.model_validate(initial))
    work, = service.snapshot(bot)["work"]
    claim = service.claim("work")
    service.finish(claim, Action(kind="finish_work", text="首轮已完成。"))
    assert work["next_review_at"].startswith("2026-12-09T07:30")

    service = BotService(service.data_dir, service.memory_dir)
    clock[0] = datetime(2026, 12, 9, 15, 29, tzinfo=SHANGHAI)
    service.maintain(automatic=False, research_automatic=True)
    assert service.claim("work") is None
    clock[0] = datetime(2026, 12, 10, 10, 0, tzinfo=SHANGHAI)
    service.maintain(automatic=False)
    assert service.claim("work") is None
    service.maintain(automatic=False, research_automatic=True)
    claim = service.claim("work")
    assert claim["research_tracking"]["current_review"]["scheduled_for"] == work["next_review_at"]
    assert claim["work"]["id"] == work["id"]
    service.maintain(automatic=False, research_automatic=True)
    assert service.claim("work") is None

    report = "走势与成交活跃程度背离，暂时下调信号的可信度。"
    publication = Publication(report, verification_result([]), {
        "schema_version": 1, "run_id": claim["run_id"],
        "receipts": [{"tool": "get_bars", "result": '{"symbol":"518880","bars":[{"close":5}]}'}],
    })
    verification = {**publication.verification, **persist_publication(service.data_dir, publication)}
    focus = {"checks": "检查收盘回落时的成交量是否仍然放大。", "reason": "当轮日线显示量价背离。"}
    service.finish(claim, Action(kind="finish_work", text=report, next_review_focus=focus), verification=verification)
    assert service.snapshot(bot)["work"][0]["next_review_at"].startswith("2026-12-14T07:30")

    service = BotService(service.data_dir, service.memory_dir)
    clock[0] = datetime(2026, 12, 14, 15, 30, tzinfo=SHANGHAI)
    service.maintain(automatic=False, research_automatic=True)
    claim = service.claim("work")
    assert claim["work"]["id"] == work["id"]
    assert claim["research_tracking"]["latest_focus"] == focus
    service.finish(claim, Action(kind="finish_work", text="第二次复查已完成。"))
    latest, = service.snapshot(bot)["work"]
    assert latest["state"] == "completed" and "next_review_at" not in latest


@pytest.mark.parametrize("interval,day", [(1, 4), (2, 5)])
def test_review_time_and_session_count_survive_late_holiday_notice(tmp_path, monkeypatch, interval, day):
    from trade_compass_agent.ops import trading_calendar as calendar

    clock = [datetime(2026, 12, 31, 16, tzinfo=SHANGHAI)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz else clock[0].replace(tzinfo=None)

    monkeypatch.setattr(store, "datetime", Clock)
    published = calendar._PUBLISHED_HOLIDAYS[2027]
    monkeypatch.setitem(calendar._PUBLISHED_HOLIDAYS, 2027, set())
    svc = BotService(tmp_path/"data", tmp_path/"memory")
    bot = svc.ensure_primary_bot()
    svc.send(bot, MessageInput(request_id=uuid4().hex, content=GOLD_REQUEST))
    action = plan(GOLD_REQUEST)
    action["tracking"].update(interval_sessions=interval)
    svc.finish(svc.claim("coordinate"), Action.model_validate(action))
    svc.finish(svc.claim("work"), Action(kind="finish_work", text="完成首轮。"))
    monkeypatch.setitem(calendar._PUBLISHED_HOLIDAYS, 2027, published)
    svc = BotService(svc.data_dir, svc.memory_dir)
    for when in ((1, 16), (4, 9), (day, 15)):
        clock[0] = datetime(2027, 1, *when, tzinfo=SHANGHAI)
        svc.maintain()
        assert svc.claim("work") is None
    assert svc.snapshot(bot)["work"][0]["next_review_at"].startswith(f"2027-01-{day:02}T07:30")
    clock[0] = datetime(2027, 1, day, 15, 30, tzinfo=SHANGHAI)
    svc.maintain()
    svc.maintain()
    claim = svc.claim("work")
    assert claim and claim["research_tracking"]
    svc.finish(claim, Action(kind="finish_work", text="复查无变化。", material_change=False))
    assert svc.claim("work") is None
