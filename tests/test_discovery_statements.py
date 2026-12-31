"""Different reporting dates in one observation must not turn into a shared comparison period."""
from collections import Counter
from datetime import date, datetime
from types import SimpleNamespace
import json

import pytest
import requests

from test_discovery_inventory import replay
from test_discovery_settings import BotSupervisor, at, change, cycle, daily, mock_research, setup, worker
from test_discovery_worker import public_feed
from trade_compass_agent.bots import discovery_review
from trade_compass_agent.evaluation import discovery_shadow as shadow
from trade_compass_agent.evaluation import discovery_method_audit as audit, discovery_followup as followup

Q1 = date(2026, 3, 31)
Q2 = date(2026, 6, 30)
A, B = "000001.SZ", "000002.SZ"
FIRST = date(2026, 8, 25)


def facts(code, end, **changes):
    announced = "2026-08-25" if end == Q2 else "2026-04-29"
    return dict(dict(SECUCODE=code, REPORTDATE=str(end), NOTICE_DATE=announced, UPDATE_DATE=announced,
                     EITIME=announced + " 19:00:00", YSTZ=-10, SJLTZ=0, PARENT_NETPROFIT=-108,
                     TOTAL_OPERATE_INCOME=500, BASIC_EPS=-0.02, MGJYXJJE=0), **changes)


def prepare(monkeypatch, today, *, issue=None):
    calls = Counter()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            d = today[0]
            return datetime(d.year, d.month, d.day, 20, tzinfo=tz)
    monkeypatch.setattr(shadow, "datetime", Clock)
    monkeypatch.setattr("trade_compass_agent.evaluation.discovery_suspensions._listing", lambda day: [])

    def table(source, end, **kw):
        if source == shadow.MARKET:
            return public_feed(end, Q1)["market"]
        calls[today[0], end] += 1
        if end == Q1:
            return {c: facts(c, end) for c in (A, B)}
        assert end == Q2
        if callable(issue):
            return issue()
        a = facts(A, end, EITIME="2026-08-25 20:00:01", PARENT_NETPROFIT=2.5)
        return {A: a, B: facts(B, end), "000003.SZ": facts("000003.SZ", end, NOTICE_DATE="2026-09-01"),
                "000004.SZ": facts("000004.SZ", end, UPDATE_DATE="2026-09-01"),
                "000005.SZ": facts("000005.SZ", end, EITIME=None)}

    def announcements(*args, **kw):
        d = kw["last"]
        return dict(total_hits=1, list=[dict(art_code="AN"+d.strftime("%Y%m%d")+"0"*10,
                    codes=[dict(stock_code="000000")], title="测试", notice_date=str(d),
                    eiTime=str(d)+" 13:09:12:000")])
    monkeypatch.setattr(shadow, "_report", table)
    monkeypatch.setattr(shadow, "announcement_page", announcements)
    return calls


def test_mixed_periods_propagate_without_losing_common_baseline_or_triggering_on_calendar_only(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, FIRST)
    daily.configure(svc, cfg, args.bot_id, change())
    today, snapshots = [FIRST], []
    capture = shadow.capture

    def act(execute):
        def ask(tool, **args):
            return json.loads(execute(SimpleNamespace(name=tool, arguments=json.dumps(args))))
        snapshots.append(ask("read_snapshot", key="行业")["rows"])
        if len(snapshots) <= 2:
            for code in (A, B):
                review = dict(subject=code, action="watch", finding="留意后续变化", method="核对财务披露",
                              invalidate="盈利向下修正", revisit="2026-09-30")
                if len(snapshots) == 2:
                    review.update(parent=str(FIRST))
                assert ask("record_review", note=json.dumps(review))["status"] == "staged"
    calls = mock_research(monkeypatch, act)
    monkeypatch.setattr(shadow, "capture", capture)
    queried = prepare(monkeypatch, today)
    for n in (25, 25, 26, 27, 27):
        today[0] = date(2026, 8, n)
        at(monkeypatch, today[0])
        sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            cycle(sup)
        finally:
            sup.stop()
    first, second, third = snapshots
    assert first[A]["financials"]["REPORTDATE"] == first[B]["financials"]["REPORTDATE"] == str(Q1)
    assert set(first[A]["statements"]) == {str(Q1)}
    assert set(first[B]["statements"]) == {str(Q1), str(Q2)}
    assert first[B]["statements"][str(Q2)]["PARENT_NETPROFIT"] == -108
    assert first[B]["statements"][str(Q2)]["SJLTZ"] == 0
    assert not any(first[c]["statements"] for c in first if c not in {A, B})
    assert second[A]["statements"][str(Q2)]["PARENT_NETPROFIT"] == 2.5
    assert second[B]["statements"] == third[B]["statements"]
    assert third[B]["financials"]["REPORTDATE"] == str(Q2)
    assert audit.coverage(first)["statements"] == {str(Q1): 2, str(Q2): 1}
    assert all("statements" in messages[0].content for messages in calls)
    assert queried[date(2026, 8, 27), Q2] == 1
    for d in (FIRST, date(2026, 8, 26)):
        assert queried[d, Q2] == 1
    reports = worker.history(svc, args.bot_id)["native_reports"]
    assert reports[1]["triggered"] == [A] and not reports[2]["triggered"]
    assert reports[1]["due_reviews"][0]["changes"][A]["financials"]["current"]["REPORTDATE"] == str(Q2)
    root = cfg.data_dir/"discovery"/args.bot_id
    for snapshot, report in zip(snapshots, reports, strict=True):
        assert replay(root, report) == snapshot
    reviews = discovery_review.inbox(svc, args.bot_id)["native_reviews"]
    assert reviews[-1]["statement_sources"][str(Q2)]["status"] == "observed"


def test_common_period_waits_for_the_first_issuer_in_the_research_inventory(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, FIRST)
    daily.configure(svc, cfg, args.bot_id, change())
    capture = shadow.capture
    snapshots, today = [], [FIRST]

    def act(execute):
        request = SimpleNamespace(name="read_snapshot", arguments=json.dumps({"key": "行业"}))
        snapshots.append(json.loads(execute(request))["rows"])

    mock_research(monkeypatch, act)
    monkeypatch.setattr(shadow, "capture", capture)

    def reports():
        outside, unlisted, no_board = "000001.NQ", "999999.SZ", "000003.SZ"
        return {outside: facts(outside, Q2), unlisted: facts(unlisted, Q2), no_board: facts(no_board, Q2),
                A: facts(A, Q2, EITIME="2026-08-27 20:00:01")}

    queried = prepare(monkeypatch, today, issue=reports)
    table, quotes = shadow._report, Counter()

    def quote_once(source, end, **opts):
        rows = table(source, end, **opts)
        if source == shadow.MARKET:
            quotes[end] += 1
            rows["000003.SZ"]["BOARD_NAME"] = None
        return rows

    monkeypatch.setattr(shadow, "_report", quote_once)
    for n in (25, 27, 28, 28):
        today[0] = date(2026, 8, n)
        at(monkeypatch, today[0])
        sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            cycle(sup)
        finally:
            sup.stop()

    first, skipped, rolled = snapshots
    assert first[A]["financials"]["REPORTDATE"] == skipped[A]["financials"]["REPORTDATE"] == str(Q1)
    assert skipped[B]["financials"]["REPORTDATE"] == str(Q1)
    assert rolled[A]["financials"]["REPORTDATE"] == str(Q2) and not rolled[B]["financials"]
    assert str(Q1) in rolled[B]["statements"]
    assert all("000003.SZ" not in snap for snap in snapshots)
    reports = worker.history(svc, args.bot_id)["native_reports"]
    assert [r["statement_sources"][str(Q2)]["count"] for r in reports] == [0, 0, 1]
    assert all(queries == 1 for queries in quotes.values())
    for n in (27, 28):
        assert queried[date(2026, 8, n), Q2] == 1
    root = cfg.data_dir / "discovery" / args.bot_id
    for observed, report in zip(snapshots, reports, strict=True):
        assert replay(root, report) == observed


def test_rollover_quote_failure_waits_without_advancing_or_replaying(tmp_path, monkeypatch):
    from threading import Event

    from trade_compass_agent.bots.discovery_resident import Resident

    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, FIRST)
    daily.configure(svc, cfg, args.bot_id, change())
    capture, today = shadow.capture, [FIRST]
    calls = mock_research(monkeypatch)
    monkeypatch.setattr(shadow, "capture", capture)
    prepare(monkeypatch, today)
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        cycle(sup)
    finally:
        sup.stop()
    today[0] = date(2026, 8, 27)
    at(monkeypatch, today[0])
    table, attempts = shadow._report, []

    def unavailable_once(source, end, **opts):
        if source == shadow.MARKET and end == today[0]:
            attempts.append(end)
            if len(attempts) == 1:
                raise requests.Timeout("temporary quote failure")
        return table(source, end, **opts)

    monkeypatch.setattr(shadow, "_report", unavailable_once)

    def check():
        resident = Resident(svc, cfg, None, Event(), managed=(args.bot_id, 1))
        response = resident.prepare()
        return response, resident.lane.snapshot()

    failed, frozen = check()
    assert failed["stage"] == "cooldown" and failed["cause"] == "Timeout"
    assert frozen["index"] == 0 and not list(tmp_path.rglob(f"{today[0]}.json"))
    assert check()[0]["retry_at"] == failed["retry_at"] and attempts == today
    monkeypatch.setattr("trade_compass_agent.bots.discovery_resident.time.time", lambda: failed["retry_at"] + 1)
    resumed, current = check()
    assert resumed["stage"] == "pending" and current["index"] == 1 and len(calls) == 1
    assert attempts == today * 2
    assert daily.view(svc, cfg, args.bot_id)["gaps"] == [
        dict(start="2026-08-26", through="2026-08-26", resumed="2026-08-27")]


@pytest.mark.parametrize("kind,status", [("failure", "execution_failed"), ("empty", "unavailable")])
def test_additional_statement_failure_is_not_a_negative_signal_or_a_reason_to_hide_the_common_period(
        tmp_path, monkeypatch, kind, status):
    def issue():
        if kind == "failure":
            raise requests.Timeout("secret provider details")
        raise shadow.EmptyReport("empty")
    prepare(monkeypatch, [FIRST], issue=issue)
    before = shadow.freeze(tmp_path, date(2026, 8, 24), Q1)
    result = shadow.freeze(tmp_path, FIRST, Q1, notice_baseline=before)
    assert result["statement_sources"][str(Q2)]["status"] == status
    assert "secret" not in str(result)
    assert result["finance"][A]["REPORTDATE"] == str(Q1)
    assert shadow.freeze(tmp_path, FIRST, Q1, notice_baseline=before) == result


def test_late_release_or_revision_can_wake_but_older_versions_do_not_reset_the_latest_baseline():
    note = dict(subject=A, action="watch", day="2026-08-26")
    def row(first, second):
        return {A: dict(notices=[], financials=first, statements={x["REPORTDATE"]: x for x in (first, second) if x})}
    a, b = facts(A, Q1), facts(A, Q2)
    initial = followup.review_inputs([note], row(a, b), {})
    history = {note["day"]: dict(review_inputs=initial)}
    unchanged = followup.review_inputs([note], row(a, None), history)
    assert unchanged[A]["financials"]["REPORTDATE"] == str(Q2)
    assert not followup.disclosure_changes(note, row(a, None), history)
    changes = followup.disclosure_changes(note, row(a, dict(b, PARENT_NETPROFIT=-222)), history)
    assert changes[A]["financials"]["current"]["PARENT_NETPROFIT"] == -222
    old = followup.disclosure_changes(note, row(dict(a, UPDATE_DATE="2026-08-27"), b), history)
    assert old[A]["financials"]["current"]["REPORTDATE"] == str(Q1)


def test_year_and_q1_share_one_observation_and_primary_failure_cannot_advance(tmp_path, monkeypatch):
    from trade_compass_agent.evaluation import discovery_statements as statements

    day = date(2026, 4, 30)
    annual, q3 = date(2025, 12, 31), date(2025, 9, 30)
    requests_seen = Counter()
    window = {"cutoff": "2026-04-30T20:00:00+08:00"}

    def report(source, end, **kw):
        requests_seen[end] += 1
        if end == q3:
            raise requests.Timeout("sensitive")
        return {A: facts(A, end), B: facts(B, end, EITIME="2026-04-30 20:00:01")}

    monkeypatch.setattr(shadow, "_report", report)
    cache = {}
    with pytest.raises(statements.StatementsUnavailable):
        statements.select(q3, {A: {}, B: {}}, window, cache)
    assert statements.routine(day) == q3
    frame = statements.select(Q1, {A: {}, B: {}}, window, cache)
    assert set(frame["supplementary"][str(annual)]) == set(frame["finance"]) == {A}
    assert frame["statement_sources"][str(q3)] == dict(status="execution_failed", cause="Timeout")
    assert requests_seen == Counter({q3: 1, Q1: 1, annual: 1})
    assert "sensitive" not in str(frame)


@pytest.mark.parametrize("override", [dict(REPORTDATE=str(Q1)), dict(SECUCODE=B), dict(EITIME="2026-08-25 20:00:01"),
                                      dict(UPDATE_DATE="2026-08-26"), dict(NOTICE_DATE="2026-08-26")])
def test_unbound_or_late_financial_data_never_reaches_the_program(override):
    from trade_compass_agent.evaluation import discovery_statements as statements

    frame = dict(notice_window={"cutoff": "2026-08-25T20:00:00+08:00"}, period=str(Q1),
                 finance={}, statement_sources={str(Q2): {}}, supplementary={str(Q2): {A: facts(A, Q2, **override)}})
    with pytest.raises(ValueError, match="财报"):
        statements.for_issuer(frame, A)


def test_upgrade_alone_does_not_wake_and_data_regression_cannot_hide_a_revision():
    note = dict(subject=A, day="2026-08-25", action="watch")
    old = facts(A, Q1)
    common = {k: old[k] for k in ("REPORTDATE", "NOTICE_DATE", "UPDATE_DATE", "YSTZ", "SJLTZ")}
    history = {note["day"]: dict(review_inputs={A: dict(notices=[], financials=common)})}

    def row(**kw):
        return {A: dict(financials=common, statements={str(Q1): dict(old, **kw)})}
    assert not followup.disclosure_changes(note, row(), history)
    assert followup.disclosure_changes(note, row(SJLTZ=10), history)
    rich = followup.review_inputs([note], row(), history)
    history[note["day"]]["review_inputs"] = rich
    assert not followup.disclosure_changes(note, row(EITIME="2026-05-01 00:00:01"), history)
    earlier = row(UPDATE_DATE="2026-04-26", SJLTZ=10)
    assert not followup.disclosure_changes(note, earlier, history)
    assert followup.review_inputs([note], earlier, history) == rich


def test_intraday_disclosure_cannot_replace_prior_close_in_valuation(monkeypatch):
    from trade_compass_agent.evaluation import discovery_sources as sources, discovery_online as online
    def earlier(subject, day, mode):
        assert mode == "issued_reports"
        return [facts(A, Q1)]
    monkeypatch.setattr(online, "_load", earlier)
    market = {A: dict(today={}, notices=[], financials=None, statements={str(Q2): facts(A, Q2)},
                      notice_cutoff="2026-08-25T20:00:00+08:00")}
    result = sources.fetch(A + "/financials", market, str(FIRST), [])
    assert result["status"] == "observed"
    assert [r["REPORTDATE"] for r in result["result"]["rows"]] == [str(Q1)]
    assert "观察日前" in sources.catalog()["financials"]


@pytest.mark.parametrize("bad", [False, "0", float("nan"), float("inf")])
def test_invalid_amount_is_not_sent_to_the_model_or_converted_to_zero(monkeypatch, bad):
    from trade_compass_agent.evaluation import discovery_statements as statements

    def report(source, end, **kw):
        return {A: facts(A, end, BASIC_EPS=bad if end == Q2 else None)}
    monkeypatch.setattr(shadow, "_report", report)
    frame = statements.select(Q1, {A: {}}, {"cutoff": "2026-08-25T20:00:00+08:00"}, {})
    assert frame["statement_sources"][str(Q2)]["status"] == "execution_failed"
    assert frame["finance"][A]["BASIC_EPS"] is None
    assert frame["finance"][A]["MGJYXJJE"] == 0
