"""A statistical screen is not a visibility boundary for the public research workspace."""
from threading import Event
from types import SimpleNamespace
import json

import pytest

from test_discovery_settings import (BotSupervisor, at, change, cycle, daily, mock_research, public_feed,
                                     setup, worker)
from trade_compass_agent.bots.discovery_resident import Resident
from trade_compass_agent.evaluation import discovery_market as market, discovery_method_audit as audit
from trade_compass_agent.evaluation import discovery_native as native


def feed(count, *, mixed=False):
    def capture(day, period, **kwargs):
        frame = public_feed(day, period, **kwargs)
        template = next(iter(frame["market"].values()))
        rows = frame["market"] = {}
        for i in range(count):
            code = f"{i:06}.SZ"
            if mixed and day.day == 5 and i == 1:
                continue
            board = f"分组{i // 4}" if count > 9 else "行业"
            if mixed and day.day == 5 and i == 2:
                board = "旧分类"
            rows[code] = dict(template, SECUCODE=code, BOARD_NAME=board,
                              CLOSE_PRICE=0 if mixed and i == 3 else 10)
        return frame
    return capture


def study(tmp_path, monkeypatch, fn):
    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    inspected = {}

    def read(tool):
        for i in range(4):
            response = tool(SimpleNamespace(name="read_snapshot", arguments=json.dumps({"key": f"{i:06}.SZ"})))
            inspected.update(json.loads(response)["rows"])

    calls = mock_research(monkeypatch, read)
    monkeypatch.setattr(worker.shadow, "capture", fn)
    daily.configure(svc, cfg, args.bot_id, change())
    for _ in range(2):
        sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            cycle(sup)
        finally:
            sup.stop()
    assert len(calls) == 1
    report, = worker.history(svc, args.bot_id)["native_reports"]
    assert not report["failure"]
    root = next(tmp_path.rglob(f"{args.start}.json")).parent
    return report, inspected, root


def replay(root, report):
    code = "print(len(data))"
    step = dict(code=code, evidence_hash=native._hash({}),
                request_hash=native._hash(["run_python", dict(code=code), 0]))
    return audit.original_inputs(root, dict(report, actions=[step]), 0)[0]


@pytest.mark.parametrize("count", [1, 4, 5, 24])
def test_native_studies_current_issuers_even_without_a_sector_estimate(tmp_path, monkeypatch, count):
    report, inspected, root = study(tmp_path, monkeypatch, feed(count))
    assert report["actions"][0]["count"] == len(replay(root, report)) == count
    assert len(inspected) == min(count, 4)
    assert all(r["previous"] for r in inspected.values())


def test_one_day_or_moved_company_does_not_inherit_a_baseline(tmp_path, monkeypatch):
    report, inspected, root = study(tmp_path, monkeypatch, feed(24, mixed=True))
    data = replay(root, report)
    assert len(data) == 23 and inspected["000000.SZ"]["previous"]
    assert "000003.SZ" not in data
    for code in ("000001.SZ", "000002.SZ"):
        assert data[code] == inspected[code] and data[code]["previous"] is None
    with pytest.raises(ValueError):
        replay(root, dict(report, snapshot_hash="changed"))


def test_old_snapshot_keeps_its_prior_coverage_and_hash(tmp_path, monkeypatch):
    report, _, root = study(tmp_path, monkeypatch, feed(9, mixed=True))
    market_ref = dict(before=report["before"], receipts=report["inputs"])
    state = dict(receipts=report["inputs"])
    before, today = market.frozen_closes(root, market_ref, report["day"], state)
    assert set(market.overview(market.groups(before, today), set())) == {"行业"}
    old = native.snapshot(root, dict(day=report["day"], market=market_ref, summaries=["行业"]), state)
    assert set(old) == {f"{i:06}.SZ" for i in (0, 4, 5, 6, 7, 8)}
    legacy = dict(report, snapshot_hash=native._hash(old))
    legacy.pop("current_inventory")
    assert replay(root, legacy) == old
    assert native.snapshot(root, dict(day=report["day"], market=market_ref, summaries=None),
                           dict(state, native_checkpoint=dict(snapshot_hash=legacy["snapshot_hash"]))) == old


def test_empty_observation_is_unavailable_and_retry_survives_restart(tmp_path, monkeypatch):
    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    calls = mock_research(monkeypatch)
    monkeypatch.setattr(worker.shadow, "capture", feed(0))
    daily.configure(svc, cfg, args.bot_id, change())

    def prepare():
        r = Resident(svc, cfg, None, Event(), managed=(args.bot_id, 1))
        return r.prepare(), r.lane.snapshot()

    first, state = prepare()
    assert first["stage"] == "cooldown" and first["cause"] == "MarketQuotesUnavailable"
    assert state["index"] == -1 and not list(tmp_path.rglob(f"{args.start}.json"))
    again, _ = prepare()
    assert again["retry_at"] == first["retry_at"] and not calls
    monkeypatch.setattr(worker.shadow, "capture", feed(1))
    monkeypatch.setattr("trade_compass_agent.bots.discovery_resident.time.time", lambda: first["retry_at"] + 1)
    retried, state = prepare()
    assert retried["stage"] == "pending" and state["index"] == 0 and not calls


@pytest.mark.parametrize("field", ["TRADE_DATE", "SECUCODE"])
def test_current_quote_identity_must_match_before_freezing(tmp_path, monkeypatch, field):
    from datetime import date
    day, period = date(2026, 1, 6), date(2025, 9, 30)
    frame = feed(1)(day, period)
    frame["market"]["000000.SZ"][field] = "other"
    monkeypatch.setattr(worker.shadow, "capture", lambda *_: frame)
    with pytest.raises(ValueError, match="unbound"):
        worker.shadow.freeze(tmp_path, day, period, require_quotes=True)
    assert not (tmp_path / f"{day}.json").exists()
