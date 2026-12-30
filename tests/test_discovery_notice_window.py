"""Check the day the owner sees a disclosure, including late arrivals and restarts."""
from datetime import date, datetime
import json
from types import SimpleNamespace
from threading import Event

import pytest

from test_discovery_settings import (BotSupervisor, at, change, cycle, daily, mock_research, setup, worker)
from test_discovery_worker import public_feed
from trade_compass_agent.bots import discovery_review
from trade_compass_agent.bots.discovery_resident import Resident
from trade_compass_agent.evaluation import discovery_tracking as tracking
from trade_compass_agent.evaluation import discovery_shadow as shadow, discovery_sources as sources

CODE = "000001.SZ"
FRI, MON, TUE = (date(2026, 1, n) for n in (9, 12, 13))


def doc(n, event, stamp, title="购销合同"):
    return dict(art_code=f"AN202601{n:012}", notice_date=f"2026-01-{event:02} 00:00:00", eiTime=stamp,
                codes=[dict(stock_code=CODE[:6])], title=title, columns=[dict(column_name="公司事项")])


def article(n):
    return f"AN202601{n:012}"


def data(monkeypatch, now, *, invalid=False):
    rows = [
        doc(0, 8, "2026-01-08 13:30:00:000"), doc(1, 9, "2026-01-09 19:59:59:030"),
        doc(2, 9, "2026-01-09 20:00:00:001"), doc(3, 9, "2026-01-09 20:31:32:000"),
        doc(4, 10, "2026-01-09 19:00:00:000"), doc(5, 11, "2026-01-11 12:06:37:000"),
        doc(6, 12, "2026-01-13 09:00:00:000"), doc(7, 12, "2026-01-12 19:50:30:000"),
        doc(8, 12, None), doc(9, 12, "bad date"), doc(10, 13, "2026-01-13 11:10:00:000"),
    ]
    queries = []

    def fetch(symbol, *, first, last, **kwargs):
        queries.append((first, last))
        frame = [row for row in rows if str(first) <= row["notice_date"][:10] <= str(last)]
        if last == TUE:
            frame = [dict(row, title="合同补充条款") if row["art_code"] == article(7) else row for row in frame]
        return dict(list=frame, total_hits=len(frame) + int(invalid and last == FRI))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            current = now[0]
            return datetime(current.year, current.month, current.day, 20, tzinfo=tz)

    def report(key, day, **kw):
        return public_feed(day, day)["market"] if key == shadow.MARKET else {}

    monkeypatch.setattr(shadow, "datetime", Clock)
    monkeypatch.setattr("trade_compass_agent.evaluation.discovery_suspensions._listing", lambda day: [])
    monkeypatch.setattr(shadow, "_report", report)
    monkeypatch.setattr(shadow, "announcement_page", fetch)
    return queries


def test_new_disclosures_can_wake_old_judgment_but_never_change_prior_inputs(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    now = [FRI]
    at(monkeypatch, now[0])
    daily.configure(svc, cfg, args.bot_id, change())
    seen = []

    def act(execute):
        def ask(name, **params):
            return json.loads(execute(SimpleNamespace(name=name, arguments=json.dumps(params))))
        seen.append(ask("read_snapshot", key=CODE)["rows"][CODE])
        if len(seen) == 1:
            note = dict(subject=CODE, finding="等待合同进展", method="检查履约情况", action="watch",
                        invalidate="取消订单", revisit="2026-03-31")
            assert ask("record_review", note=json.dumps(note))["status"] == "staged"

    capture = shadow.capture
    mock_research(monkeypatch, act)
    monkeypatch.setattr(shadow, "capture", capture)
    queries = data(monkeypatch, now)
    for day in [FRI, FRI, MON, MON, TUE]:
        now[0] = day
        at(monkeypatch, day)
        sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            cycle(sup)
        finally:
            sup.stop()
    assert len(seen) == 3
    assert (FRI, MON) in queries and len(queries) == 4
    assert [[n[0] for n in row["notices"]] for row in seen] == [
        [article(1)], [article(i) for i in (2, 3, 4, 5, 7)], [article(i) for i in (6, 7, 10)]]
    assert seen[1]["notice_dates"][article(4)] == "2026-01-10"
    assert seen[2]["updated_notices"] == [article(7)]
    root = svc.data_dir/"discovery"/args.bot_id
    first, second, third = worker.history(svc, args.bot_id)["native_reports"]
    assert first["decisions"] and not first["failure"]
    assert set(second["due_reviews"][0]["changes"][CODE]["notices"]) == {article(i) for i in (2, 3, 4, 5, 7)}
    assert set(third["due_reviews"][0]["changes"][CODE]["notices"]) == {article(i) for i in (6, 7, 10)}
    assert first["snapshot_hash"] != second["snapshot_hash"]
    from test_discovery_inventory import replay
    assert replay(root, first)[CODE] == seen[0]
    assert replay(root, third)[CODE] == seen[2]
    result = discovery_review.inbox(svc, args.bot_id)
    assert len(result["native_reviews"]) == 3
    recent, monday, _ = result["native_reviews"]
    assert monday["notice_window"]["earlier"] == 4 and monday["notice_window"]["missing_time"] == 2
    assert recent["notice_window"]["revised"] == 1


def test_filing_search_respects_capture_time_too(monkeypatch):
    code = CODE
    rows = [doc(1, 9, "2026-01-09 19:59:59:030"), doc(2, 9, "2026-01-09 20:00:00:001"),
            doc(3, 9, "2026-01-09 20:31:32:000")]
    monkeypatch.setattr(tracking, "announcement_page", lambda *a, **k: dict(list=rows, total_hits=3))
    market = {code: dict(today={}, financials=None, notices=[], notice_cutoff="2026-01-09T20:00:00+08:00")}
    receipt = sources.fetch(code+"/filing_search", market, str(FRI), [])
    assert receipt["status"] == "observed"
    assert [a[0] for a in receipt["result"]["articles"]] == [article(1)]
    assert receipt["result"]["partial"]
    # Legacy directory read by publication day.
    del market[code]["notice_cutoff"]
    assert len(sources.fetch(code+"/filing_search", market, str(FRI), [])["result"]["articles"]) == 3


def test_after_the_fact_run_never_uses_later_backfilled_entries(tmp_path, monkeypatch):
    data(monkeypatch, [TUE])
    period = date(2025, 9, 30)
    prior = shadow.freeze(tmp_path, FRI, period)
    frame = shadow.freeze(tmp_path, MON, period, notice_baseline=prior)
    assert set(frame["notices"]) == {article(i) for i in (4, 5, 7)}
    assert frame["notice_window"]["cutoff"].startswith("2026-01-12T23:59:59")
    assert shadow.freeze(tmp_path, MON, period, notice_baseline=prior) == frame
    with pytest.raises(ValueError, match="baseline"):
        shadow.freeze(tmp_path, MON, period, notice_baseline=dict(prior, notices={}))


def test_changing_page_count_does_not_persist_an_incomplete_window(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, FRI)
    daily.configure(svc, cfg, args.bot_id, change())
    queries = data(monkeypatch, [FRI], invalid=True)
    def prepare():
        return Resident(svc, cfg, None, Event(), managed=(args.bot_id, 1)).prepare()
    result = prepare()
    assert result["stage"] == "cooldown" and result["cause"] == "NoticeWindowUnavailable"
    assert not (svc.data_dir/"discovery"/args.bot_id/f"{FRI}.json").exists()
    assert prepare()["retry_at"] == result["retry_at"] and len(queries) == 2


@pytest.mark.parametrize("changed", [True, False])
def test_revised_listing_rechecks_file_before_continuation_and_does_not_realert_on_identical_bytes(
        tmp_path, monkeypatch, changed):
    from trade_compass_agent.evaluation import discovery_online as online
    svc, cfg, args = setup(tmp_path)
    clock = [MON]
    at(monkeypatch, MON)
    daily.configure(svc, cfg, args.bot_id, change())
    key = CODE + "/pdf/" + article(7)
    calls, result = [], []

    def excerpt(code, number, **kw):
        calls.append(clock[0])
        different = clock[0] == TUE and changed
        archive = [dict(first=2, last=2, text="新段落" if different else "原段落")]
        return dict(excerpt="合同", sections=1, sha256=("b" if different else "a")*64,
                    remaining_text=archive, section_hash=shadow._hash(archive), limitations=[], page_count=2)

    def act(execute):
        def read(k):
            return json.loads(execute(SimpleNamespace(name="research_data", arguments=json.dumps(dict(key=k)))))
        if clock[0] == MON:
            result.append(read(key))
            return
        result.extend([read(key+"/2"), read(key), read(key+"/2"), read("fresh/"+key)])
        note = dict(subject=CODE, finding="履约安排变更", method="核对合同", action="alert",
                    source=key+"/2", invalidate="撤销", revisit="2026-03-31")
        result.append(json.loads(execute(SimpleNamespace(name="record_review", arguments=json.dumps(
            dict(note=json.dumps(note)))))))

    capture = shadow.capture
    mock_research(monkeypatch, act)
    monkeypatch.setattr(shadow, "capture", capture)
    monkeypatch.setattr(online, "_excerpt", excerpt)
    data(monkeypatch, clock)
    for day in [MON, TUE]:
        clock[0] = day
        at(monkeypatch, day)
        sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            cycle(sup)
        finally:
            sup.stop()
    assert calls == [MON, TUE]
    assert result[0]["status"] == "observed"
    assert result[1]["status"] == "unavailable" and "result" not in result[1]
    assert result[2]["same_version"] is not changed
    assert result[3]["result"]["excerpt"] == ("新段落" if changed else "原段落")
    assert result[4]["status"] == "duplicate"
    assert result[5]["status"] == ("staged" if changed else "invalid")
