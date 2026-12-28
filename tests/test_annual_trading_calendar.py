"""Annual SSE notices through the read, scheduling and restart boundaries."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import json
from threading import Event
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from trade_compass_agent.bots.runtime import BotSupervisor
from trade_compass_agent.config import AppConfig
from trade_compass_agent.data import sse_calendar as sse
from trade_compass_agent.ops import calendar_sync as sync, tick_scheduler, trading_calendar as cal

PATH = "/disclosure/announcement/general/c/c_20261223_10841920.shtml"
TITLE = "关于上海证券交易所2027年部分节假日休市安排的通知"
INDEX = f'<a href="{PATH}" title="{TITLE}">2027</a>'.encode()
START = datetime(2026, 12, 23, 18, tzinfo=sync._SHANGHAI)
HOLIDAY = date(2027, 1, 1)
CLOSED = [(1, 1), (2, 5), *((2, d) for d in range(8, 13)), (4, 5), (5, 3), (5, 4),
          (5, 5), (6, 9), (9, 15), (10, 1), *((10, d) for d in range(4, 8))]


def notice():
    # Build an abbreviated fixture from dates, independent of the packaged calendar.
    periods = [
        ("元旦", 101, 103, 104), ("春节", 205, 213, 215), ("清明节", 403, 405, 406),
        ("劳动节", 501, 505, 506), ("端午节", 609, 609, 610), ("中秋节", 915, 915, 916),
        ("国庆节", 1001, 1007, 1008),
    ]

    def fmt(v):
        month, day = divmod(v, 100)
        weekday = "一二三四五六日"[date(2027, month, day).weekday()]
        return f"{month}月{day}日（星期{weekday}）"

    lines = ["现将 2027 年部分节假日休市安排通知如下。", "一、休市安排："]
    for index, (name, first, last, resume) in enumerate(periods):
        interval = fmt(first) + ("至" + fmt(last) if last != first else "")
        lines.append(f"（{'一二三四五六七'[index]}）{name}：{interval}休市，{fmt(resume)}起照常开市。")
    lines[-1] += "另外，9月26日（星期日）、10月9日（星期六）为周末休市。"
    lines.extend(["二、清算事宜", "上海证券交易所", "2026年12月23日"])
    return f"<title>{TITLE} | 上海证券交易所</title><i> 2026-12-23 </i>" + "".join(f"<p>{p}</p>" for p in lines)


def test_published_days_match_offline_sessions_and_reopens(monkeypatch):
    doc = sse.parse_notice(notice().encode(), PATH, 2027)
    closed = {date(2027, *pair) for pair in CLOSED}
    assert sse.holidays(2027, doc["periods"]) == closed
    monkeypatch.setattr(sse, "_read", lambda url: pytest.fail("a calendar reader went online"))
    for i in range(365):
        day = HOLIDAY + timedelta(days=i)
        assert cal.is_trading_day(day) == (day.weekday() < 5 and day not in closed)
    for _, start, _, reopen in doc["periods"]:
        prior = cal.prev_trading_day(date.fromisoformat(start))
        assert cal.next_trading_day(prior) == date.fromisoformat(reopen)
    assert not cal.is_trading_day(date(2027, 10, 9))


@pytest.mark.parametrize(("part", "replacement"), [
    ("2027年部分节假日", "2026年部分节假日"), ("2026-12-23", "2026-12-22"),
    ("星期五", "星期三"), ("端午节", "劳动节"), ("9月15日", "9月31日"),
    ("2月15日（星期一）", "2月16日（星期二）"), ("10月9日（星期六）", "10月8日（星期五）"),
    ("二、清算事宜", "其他安排"), ("（四）", "（五）"), ("（七）国庆节", "（七）元旦"),
    ("起照常开市", "另行通知"), ("上海证券交易所</p>", "尚未发布</p>"),
])
def test_reject_mismatched_or_incomplete_notice(part, replacement):
    assert part in notice()
    with pytest.raises(ValueError):
        sse.parse_notice(notice().replace(part, replacement).encode(), PATH, 2027)


def test_merged_festivals_and_previous_weekend_do_not_rewrite_another_year():
    periods = [
        ["元旦", "2022-12-31", "2023-01-02", "2023-01-03"],
        ["春节", "2023-01-21", "2023-01-27", "2023-01-30"],
        ["清明节", "2023-04-05", "2023-04-05", "2023-04-06"],
        ["劳动节", "2023-04-29", "2023-05-03", "2023-05-04"],
        ["端午节", "2023-06-22", "2023-06-24", "2023-06-26"],
        ["中秋节、国庆节", "2023-09-29", "2023-10-06", "2023-10-09"],
    ]
    closed = sse.holidays(2023, periods)
    assert len(closed) == 18 and min(closed) == date(2023, 1, 2) and max(closed) == date(2023, 10, 6)
    periods[0][1] = "2022-12-30"
    with pytest.raises(ValueError):
        sse.holidays(2023, periods)


def test_annual_only_and_cannot_redirect_a_reader(monkeypatch):
    assert sse.notice_path(INDEX + INDEX, 2027) == PATH
    assert sse.notice_path(INDEX.replace("部分节假日".encode(), "元旦".encode()), 2027) is None
    assert sse.notice_path(INDEX, 2028) is None
    for html in (INDEX + INDEX.replace(b"10841920", b"11111111"), INDEX.replace(b'href="/', b'href="//test.invalid/'),
                 INDEX.replace(b"20261223", b"20231223"), INDEX):
        reader = Mock(return_value=html)
        monkeypatch.setattr(sse, "_read", reader)
        with pytest.raises(ValueError):
            sse.fetch(2027, date(2026, 12, 22))
        reader.assert_called_once_with(sse.INDEX)


@pytest.fixture
def upcoming(monkeypatch):
    # Simulate the next unbundled year. There must be no network dependency, even on first use.
    monkeypatch.delitem(cal._PUBLISHED_HOLIDAYS, 2027)
    clock = [START]

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return clock[0].astimezone(tz)

    monkeypatch.setattr(sync, "datetime", Clock)
    monkeypatch.setattr(cal, "datetime", Clock)
    monkeypatch.setattr(cal, "_check_exchange_calendars", Mock(side_effect=ValueError))
    pages = {sse.INDEX: INDEX, sse.HOST + PATH: notice().encode()}
    reader = Mock(side_effect=pages.__getitem__)
    monkeypatch.setattr(sse, "_read", reader)
    return clock, reader


def owner(root):
    return cal.CalendarSync(root, lambda: False)


def test_calendar_readers_update_live_across_year_without_leaking_to_another_root(tmp_path, upcoming):
    clock, reader = upcoming
    data, other = tmp_path/"first", tmp_path/"second"
    clock[0] = START.replace(month=11)
    maintenance = owner(data)
    maintenance.poll()
    assert not data.exists()
    clock[0] = START
    with cal.calendar_root(data):
        assert tick_scheduler._is_trading_day_cached(HOLIDAY)
        assert cal.next_trading_day(date(2026, 12, 31)) == HOLIDAY
        assert cal.status(data)["warnings"] and not reader.called
        maintenance.poll()
        assert not tick_scheduler._is_trading_day_cached(HOLIDAY)
        assert cal.next_trading_day(date(2026, 12, 31)) == date(2027, 1, 4)
        with cal.calendar_root(other):
            assert cal.is_trading_day(HOLIDAY) and not other.exists()
        assert not cal.is_trading_day(HOLIDAY)
    clock[0] = START.replace(year=2027, month=1, day=1)
    maintenance.poll()
    sync._load.cache_clear()
    owner(data).poll()
    assert cal.status(data) == {"coverage": {"2027": "sse"}, "warnings": []}
    assert reader.call_count == 2
    path = data/"trading-calendar/2027.json"
    corrupted = json.loads(path.read_text())
    corrupted["notice"]["periods"].pop()
    path.write_text(json.dumps(corrupted))
    assert cal.status(data)["warnings"]
    corrupted["digest"] = sync._digest(corrupted["notice"])
    path.write_text(json.dumps(corrupted))
    assert cal.status(data)["warnings"]
    owner(data).poll()
    assert reader.call_count == 4 and not cal.status(data)["warnings"]


@pytest.mark.parametrize("failure", ["not_published", "truncated", "offline"])
def test_keep_weekdays_warn_and_retry_after_restart(tmp_path, upcoming, failure):
    clock, reader = upcoming
    good = reader.side_effect
    reader.side_effect = (TimeoutError("private") if failure == "offline" else
                          lambda url: b"" if failure == "not_published" else good(url)[:140])
    owner(tmp_path).poll()
    path = tmp_path/"trading-calendar/2027.json"
    assert not path.exists()
    retry = json.loads(path.with_name("2027.retry.json").read_text())
    assert "private" not in str(retry)
    used = reader.call_count
    warning, = cal.status(tmp_path)["warnings"]
    assert "2027" in warning and "周一至周五" in warning and "误执行" in warning
    reader.side_effect = good
    clock[0] += timedelta(hours=5)
    owner(tmp_path).poll()
    assert reader.call_count == used
    clock[0] += timedelta(hours=1)
    owner(tmp_path).poll()
    assert reader.call_count == used + 2 and path.is_file() and not cal.status(tmp_path)["warnings"]


def test_concurrent_owners_publish_once_and_cancelled_read_cannot_commit(tmp_path, upcoming, monkeypatch):
    _, reader = upcoming
    entered, release, finished, stop = (Event() for _ in range(4))
    fetch = sse.fetch

    def delayed(*args):
        entered.set()
        assert release.wait(4)
        try:
            return fetch(*args)
        finally:
            finished.set()

    monkeypatch.setattr(sse, "fetch", delayed)
    with ThreadPoolExecutor(2) as workers:
        one = workers.submit(cal.CalendarSync(tmp_path, stop.is_set).poll)
        assert entered.wait(2)
        stop.set()
        one.result(timeout=2)
        release.set()
        assert finished.wait(2)
        assert not list(tmp_path.rglob("*.json"))
        entered.clear()
        release.clear()
        a = workers.submit(owner(tmp_path).poll)
        assert entered.wait(2)
        b = workers.submit(owner(tmp_path).poll)
        release.set()
        a.result(timeout=3)
        b.result(timeout=3)
    assert reader.call_count == 4 and not cal.status(tmp_path)["warnings"]


def test_status_and_cli_warn_without_refresh_or_changing_configuration(tmp_path, upcoming, monkeypatch, capsys):
    from trade_compass_agent import cli
    from trade_compass_agent.web import api

    _, reader = upcoming
    cfg = AppConfig(data_dir=tmp_path/"data", memory_dir=tmp_path/"memory")
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    monkeypatch.setattr(api, "load_app_config", lambda: cfg)
    monkeypatch.setattr(tick_scheduler, "get_active_scheduler", lambda: None)
    url = "/api/scheduler/status"
    status = client.get(url).json()
    assert not status["running"]
    warning, = status["calendar"]["warnings"]
    assert not cfg.data_dir.exists()
    scheduler = tick_scheduler.TickScheduler(cfg)
    monkeypatch.setattr(cli, "TickScheduler", lambda **kwargs: scheduler)
    cli.run_scheduler_list()
    assert warning in capsys.readouterr().out and not reader.called
    monkeypatch.setattr(tick_scheduler, "get_active_scheduler", lambda: scheduler)
    owner(cfg.data_dir).poll()
    assert client.get(url).json()["calendar"]["warnings"] == []
    cli.run_scheduler_list()
    assert warning not in capsys.readouterr().out and reader.call_count == 2


@pytest.mark.parametrize("lane", ["scheduler", "bot", "disabled"])
def test_background_loops_maintain_calendar_before_due_work(tmp_path, upcoming, lane, monkeypatch):
    _, reader = upcoming
    cfg = AppConfig(data_dir=tmp_path/"data", memory_dir=tmp_path/"memory")
    if lane == "scheduler":
        scheduler = tick_scheduler.TickScheduler(cfg)
        stop, tick, run = scheduler._stop, "_tick", scheduler._run_loop
    else:
        scheduler = BotSupervisor(cfg, automatic=False, research_automatic=lane == "bot")
        stop, tick, run = scheduler.stop_event, "tick", scheduler._loop
    called = []

    def once():
        stop.set()
        called.append(cal.status(cfg.data_dir)["coverage"]["2027"])

    monkeypatch.setattr(scheduler, tick, once)
    try:
        run()
    finally:
        if lane != "scheduler":
            scheduler.stop()
    assert called == (["weekdays"] if lane == "disabled" else ["sse"])
    assert reader.call_count == (0 if lane == "disabled" else 2)


def test_custom_slots_use_new_calendar_daily_jobs_keep_running(tmp_path, upcoming, monkeypatch):
    cfg = AppConfig(data_dir=tmp_path/"data", memory_dir=tmp_path/"memory")
    clock, reader = upcoming
    scheduler = tick_scheduler.TickScheduler(cfg)
    ordinary = scheduler.prompt_store.create(name="每日", prompt="记录", schedule="cron 15 9 * * *")
    explicit = scheduler.prompt_store.create(name="仅交易日", prompt="查看", schedule="cron 15 9 * * *", trading_day_only=True)
    named = scheduler.prompt_store.create(name="交易日日程", prompt="回看", schedule="trading_day 09:15")
    fired = []
    now = [datetime(2027, 1, 1, 9, 15)]

    class SlotClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0].replace(tzinfo=tz)

    def tick(instance):
        monkeypatch.setattr(instance, "list_jobs", lambda: [])
        monkeypatch.setattr(instance.watch_plan_monitor, "tick", lambda _: None)
        monkeypatch.setattr(instance, "_tick_research", lambda: None)
        monkeypatch.setattr(instance.prompt_executor, "execute", lambda job, trigger: fired.append(job.id))
        instance._tick()
        assert instance._join_workers()

    monkeypatch.setattr(tick_scheduler, "datetime", SlotClock)
    clock[0] = now[0].replace(tzinfo=sync._SHANGHAI)
    with cal.calendar_root(cfg.data_dir):
        assert tick_scheduler._is_trading_day_cached(HOLIDAY)
    owner(cfg.data_dir).poll()
    tick(scheduler)
    tick(tick_scheduler.TickScheduler(cfg))
    assert fired == [ordinary.id]
    now[0] = now[0].replace(day=4)
    tick(scheduler)
    tick(tick_scheduler.TickScheduler(cfg))
    assert sorted(fired[1:]) == sorted([ordinary.id, explicit.id, named.id])
    assert reader.call_count == 2


def test_verified_library_and_builtin_years_never_silently_use_weekdays(tmp_path, upcoming, monkeypatch):
    _, reader = upcoming
    monkeypatch.setattr(cal, "_check_exchange_calendars", lambda day: day != HOLIDAY)
    assert cal.status(tmp_path)["coverage"] == {"2026": "builtin", "2027": "exchange_calendars"}
    assert not cal.status(tmp_path)["warnings"]
    with cal.calendar_root(tmp_path):
        assert not cal.is_trading_day(HOLIDAY)
        assert cal.is_trading_day(date(2027, 1, 4))
    assert not reader.called and not list(tmp_path.iterdir())


def test_bot_observer_pool_respects_explicit_calendar_root(tmp_path, upcoming, monkeypatch):
    known = AppConfig(data_dir=tmp_path/"first", memory_dir=tmp_path/"memory")
    other = AppConfig(data_dir=tmp_path/"second", memory_dir=tmp_path/"other-memory")
    monkeypatch.setattr("trade_compass_agent.config.load_app_config", lambda: other)
    owner(known.data_dir).poll()

    def probe(service, *, config):
        assert service.data_dir == config.data_dir
        return cal.is_trading_day(HOLIDAY)

    for config, inferred in [(known, False), (other, True)]:
        supervisor = BotSupervisor(config, automatic=False)
        try:
            observed = supervisor.observation_pool.submit(supervisor._observe, probe)
            assert observed.result(timeout=2) is inferred
        finally:
            supervisor.stop()


def test_unavailable_final_days_do_not_count_as_a_verified_year(tmp_path, upcoming, monkeypatch):
    def partial(d):
        if d.month == 12:
            raise ValueError
        return False

    monkeypatch.setattr(cal, "_check_exchange_calendars", partial)
    assert cal.status(tmp_path)["coverage"]["2027"] == "weekdays"
    with cal.calendar_root(tmp_path):
        assert not cal.is_trading_day(HOLIDAY)
        assert cal.is_trading_day(date(2027, 12, 31))
