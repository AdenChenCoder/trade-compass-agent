"""An old sample may guide today's investigation but cannot itself establish a finding."""
from copy import deepcopy
from types import SimpleNamespace
import json

import pytest

from test_discovery_inventory import feed
from test_discovery_notice_window import doc
from test_discovery_settings import BotSupervisor, at, change, cycle, daily, mock_research, setup, worker
from trade_compass_agent.evaluation import discovery_native, discovery_notice_window, discovery_sources, discovery_sampling


@pytest.mark.parametrize("issue", ["normal", "gap", "absent", "quiet", "restored"])
def test_daily_agent_sees_verified_sample_changes_before_choosing_a_subject(tmp_path, monkeypatch, issue):
    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    daily.configure(svc, cfg, args.bot_id, change())
    key = f"{args.start}/sample"
    menus = []

    def investigate(execute):
        def use(name, **kwargs):
            return json.loads(execute(SimpleNamespace(name=name, arguments=json.dumps(kwargs))))
        if not menus:
            note = dict(subject="000005.SZ", action="watch", finding="已有判断", invalidate="撤回",
                        method="核对交付条件", revisit="2026-02-10")
            assert use("record_review", note=json.dumps(note))["status"] == "staged"
            assert use("research_data", key="000003.SZ/quality")["status"] == "unavailable"
            menus.append({})
        else:
            menus.append(use("list_workspace", day=str(args.start))["samples"][key])

    def capture(day, period, **kw):
        from datetime import datetime
        snap = feed(6)(day, period, **kw)
        for k, row in snap["market"].items():
            row["BOARD_NAME"] = "分组"+k
        if not (before := kw.get("notice_baseline")):
            return snap
        cut = datetime(day.year, day.month, day.day, 20, tzinfo=worker.shadow.ZONE)
        rows, table = {}, {}
        if day == args.end and issue != "quiet":
            for i, code in enumerate(["000001", "000001", "000003", "000005"]):
                record = doc(i, 7, "2026-01-07 16:34:00")
                record["codes"][0]["stock_code"] = code
                rows[record["art_code"]] = record
            rows["late"] = doc(99, 7, "2026-01-07 21:30:00")
            rows["late"]["codes"][0]["stock_code"] = "000000"
            for code in ("000002.SZ", "000003.SZ", "000005.SZ"):
                table[code] = dict(SECUCODE=code, REPORTDATE=str(period), NOTICE_DATE=str(day),
                                   UPDATE_DATE=str(day), EITIME=str(day)+" 18:00:00", YSTZ=5, SJLTZ=3)
            if issue == "gap":
                rows["missing"] = doc(5, 7, None)
            if issue == "absent":
                snap["market"].pop("000001.SZ")
        snap.update(discovery_notice_window.select(day, before, rows, cut))
        snap.update(finance=table, statement_sources={str(period): dict(status="observed", count=len(table))},
                    supplementary={})
        if day == args.end and issue == "gap":
            snap["statement_sources"]["2025-12-31"] = dict(status="execution_failed", cause="Timeout")
        if issue == "restored":
            if day == args.start:
                snap["statement_sources"]["2025-06-30"] = dict(status="execution_failed", cause="Timeout")
            else:
                snap["statement_sources"]["2025-06-30"] = dict(status="observed", count=1)
                old = dict(SECUCODE="000000.SZ", REPORTDATE="2025-06-30", NOTICE_DATE="2025-08-28",
                           UPDATE_DATE="2025-08-28", EITIME="2025-08-28 15:00:00", YSTZ=1, SJLTZ=1)
                snap["supplementary"]["2025-06-30"] = {"000000.SZ": old}
        return snap

    calls = mock_research(monkeypatch, investigate)
    monkeypatch.setattr(worker.shadow, "capture", capture)
    monkeypatch.setattr(discovery_sources, "fetch", lambda key, data, day, records: dict(
        subject="000003.SZ", tool="quality", status="unavailable", as_of=day))
    for day in (args.start, args.end, args.end):
        at(monkeypatch, day)
        sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            cycle(sup)
        finally:
            sup.stop()
    first, second = worker.history(svc, args.bot_id)["native_reports"]
    assert len(calls) == len(menus) == 2 and "sample_updates" not in first
    assert menus[1]["population"] == menus[1]["sampled"] == 5
    updates = menus[1]["updates"]
    assert updates == second["sample_updates"]
    assert updates["as_of"] == str(args.end) and updates["from"] == str(args.start)
    assert updates["status"] == ("partial" if issue in ("gap", "absent", "restored") else "observed")
    if issue in ("gap", "restored"):
        assert "statement_query_failed" in updates["gaps"]
    if issue == "gap":
        assert "missing_notice_time" in updates["gaps"]
    if issue == "absent":
        assert "missing_issuers" in updates["gaps"]
    assert updates["access"]["no_request"] == dict(sampled=4, matched=4-int(issue == "absent"),
        notices=int(issue not in ("quiet", "absent")), financials=int(issue != "quiet"))
    assert updates["access"]["unavailable"] == dict(sampled=1, matched=1,
        notices=int(issue != "quiet"), financials=int(issue != "quiet"))
    assert "000003" not in json.dumps(updates)
    assert '"updates"' in calls[1][0].content
    assert not second["consulted_days"] and all(a["tool"] != "read_history" for a in second["actions"])
    assert not svc.snapshot(args.bot_id)["messages"]
    root = next(tmp_path.rglob(f"{args.start}.json")).parent
    from trade_compass_agent.evaluation.discovery_method_audit import original_market
    data = original_market(root, second)
    assert discovery_sampling.updates(root, first, second, data) == updates
    for field, value in (("inputs", ["other", "scope"]), ("day", "2026-01-09"), ("before", "2026-01-05")):
        res = discovery_sampling.updates(root, first, dict(second, **{field: value}), data)
        assert res["status"] == "unavailable" and "access" not in res
    invalid = deepcopy(first)
    invalid["sample"]["strata"][0]["codes"].pop()
    assert discovery_sampling.updates(root, invalid, second, data)["status"] == "unavailable"
    (root / f"{first['before']}.json").write_text("{}")
    assert discovery_sampling.updates(root, first, second, data)["status"] == "unavailable"
    assert not discovery_native._history({"events": [dict(action="native_report", result=dict(first, benchmark_scope="private"))]},
                                         dict(day=second["day"], sources_enabled=True))


def test_empty_or_missing_current_population_never_implies_a_negative_result(monkeypatch):
    report = dict(day="2026-01-06", before="2026-01-05", inputs=["start", "mid"], snapshot_hash="sample",
                  boards=["行业"], current_inventory=True, actions=[])
    current = dict(day="2026-01-07", before=report["day"], inputs=["mid", "next"],
                   notice_window=dict(start=report["day"]),
                   statement_sources={"2025-12-31": dict(status="observed")})
    rows = {}

    def original(root, previous, *, metadata):
        metadata.update(notice_window=dict(start=previous["before"]),
                        statement_sources={"2025-09-30": dict(status="observed")})
        return rows

    monkeypatch.setattr("trade_compass_agent.evaluation.discovery_method_audit.original_market", original)
    report["sample"] = discovery_sampling.freeze(report, rows, "random")
    assert discovery_sampling.updates(None, report, current, {})["status"] == "empty"
    rows["000001.SZ"] = dict(today=dict(BOARD_NAME="行业"), notices=[], statements={})
    report["sample"] = discovery_sampling.freeze(report, rows, "random")
    assert discovery_sampling.updates(None, report, current, {})["gap"] == "no_current_issuers"
    partial = discovery_sampling.updates(None, report, current, rows)
    assert partial["status"] == "partial" and "different_periods" in partial["gaps"]
    assert partial["access"]["no_request"]["notices"] == 0
    assert partial["access"]["no_request"]["financials"] is None
