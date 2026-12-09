from dataclasses import replace
from datetime import datetime
import json
import sqlite3
from unittest.mock import patch
from uuid import uuid4

import pytest
from test_bot_order_cards_and_conditional_orders import ledger, propose, resolve, scene as scene
from test_mobile_pwa import HEADERS, pair_browser, pwa as pwa

from trade_compass_agent.bots.models import ControlInput, CreateBot
from trade_compass_agent.bots.paper_trade_events import KIND, synchronize
from trade_compass_agent.bots.runtime import BotSupervisor
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.ops.tick_scheduler import TickScheduler


def matching(service, bot_id):
    return [event for event in service.events(bot_id) if event["kind"] == KIND]


def test_manual_trade_go_to_round_trip_and_old_records_keep_provenance(pwa, monkeypatch):
    cfg, _, _, phone, web = pwa
    cfg = replace(cfg, llm=replace(cfg.llm, provider="disabled"), notifications=replace(cfg.notifications, enabled=False))
    bot = web.get("/api/bots").json()["primary_bot_id"]
    pair_browser(pwa)
    request = {"symbol": "000001", "account": "short_stock", "expected_account_id": "short_stock", "side": "buy",
               "quantity": 100, "price": 10.1, "reason": "不放入去向的手工说明"}
    assert web.post("/api/portfolio/trades", json={**request, "quantity": 0}).status_code == 400
    assert web.post("/api/portfolio/trades", json=request).status_code == 200
    path = cfg.data_dir / "paper_trades.jsonl"
    trade, = map(json.loads, path.read_text().splitlines())
    older = {"symbol": "600000", "account": "mid_term", "side": "buy", "quantity": 100, "price": 8.0,
             "timestamp": "2025-03-04T09:01:00+00:00"}
    with path.open("a") as out:
        out.write(json.dumps(older) + "\n")
    original = path.read_bytes()
    record_before = path.stat().st_mtime_ns
    supervisor = BotSupervisor(cfg, automatic=False)
    try:
        with patch.object(BotService, "_event", side_effect=sqlite3.OperationalError("injected archive interruption")):
            supervisor.tick()
            assert matching(supervisor.service, bot) == []
        supervisor.tick()
        supervisor.tick()
    finally:
        supervisor.stop()
    service = BotService(cfg.data_dir, cfg.memory_dir)
    assert len(matching(service, bot)) == 2 and service.claim("coordinate", config=cfg) is None
    assert path.read_bytes() == original and path.stat().st_mtime_ns == record_before

    today = datetime.fromisoformat(trade["timestamp"]).date().isoformat()
    route = f"/bots/{bot}/why"
    date = web.get(f"/api{route}", params={"date": today}).json()
    paired = phone.get(f"/mobile/v1{route}", headers=HEADERS, params={"date": today})
    assert paired.status_code == 200 and paired.json() == date
    same, = [record for record in date["events"] if record["kind"] == KIND]
    assert same["paper_trade"]["id"] == trade["trade_id"]
    params = {"event": same["id"]}
    current = web.get(f"/api{route}", params=params).json()["trace"]
    assert not current["attentions"] and not current["runs"] and not current["dispositions"]
    assert "不放入去向的手工说明" not in json.dumps(current, ensure_ascii=False)
    assert current == phone.get(f"/mobile/v1{route}", headers=HEADERS, params=params).json()["trace"]
    evidence = current["events"][0]["paper_trade"]
    assert evidence == {"id": trade["trade_id"], "symbol": "000001", "recorded_at": trade["timestamp"], "local_date": today,
                        "account": "short_stock", "side": "buy", "quantity": 100, "quantity_unit": "股", "price": 10.1,
                        "price_source": "user_confirmed", "price_as_of": None}
    older_event, = service.why(bot, day="2025-03-04")["events"]
    assert older_event["created_at"] == older["timestamp"]
    assert older_event["paper_trade"]["id"].startswith("legacy-")
    assert older_event["paper_trade"]["price_source"] == "legacy_import"

    scheduler = TickScheduler(cfg)
    monkeypatch.setattr(scheduler, "list_jobs", lambda: [])
    scheduler._tick()
    assert service.why(bot, event_id=same["id"])["trace"] == current
    assert len(matching(service, bot)) == 2 and path.read_bytes() == original


@pytest.mark.parametrize(("symbol", "account", "unit"), [
    ("510300", "short_stock", "份"),
    ("000001", "etf_rotation", "股"),
])
def test_order_card_and_trade_replay_use_the_security_unit(scene, pwa, symbol, account, unit):
    service, cfg, bot, _ = scene
    card = propose(scene, account, symbol=symbol)
    assert card["quantity_unit"] == unit and card["title"] == f"买入 {symbol} 100 {unit} · 订单卡片"
    assert "quantity_unit" not in card["payload"]
    assert f"买入 {symbol} 100 {unit}" in service.snapshot(bot)["messages"][-1]["content"]

    with service.connect(write=True) as db:
        # Keep the persisted title from the version that labelled every card in shares.
        old_title = f"买入 {symbol} 100 股 · 订单卡片"
        db.execute("UPDATE bot_attentions SET title=? WHERE id=?", (old_title, card["id"]))
        before = tuple(db.execute("SELECT payload, payload_sha256 FROM bot_attentions WHERE id=?", (card["id"],)).fetchone())

    _, _, _, phone, web = pwa
    pair_browser(pwa)
    path = f"/bots/{bot}"
    view = web.get(f"/api{path}").json()
    assert view["attentions"] == [card]
    assert phone.get(f"/mobile/v1{path}", headers=HEADERS).json()["attentions"] == [card]
    receipt = resolve(scene, card, "modify", quantity=200)
    assert receipt["attention_state"] == "resolved"
    synchronize(cfg.data_dir, cfg.memory_dir, None)
    ledger_path = cfg.data_dir / "paper_trades.jsonl"
    ledger_bytes = ledger_path.read_bytes()
    filled, = ledger(cfg)
    assert filled.quantity == 200

    after = web.get(f"/api{path}").json()
    assert after["messages"][:len(view["messages"])] == view["messages"]
    assert any(f"买入 {symbol} 200 {unit}，成交价" in message["content"] for message in after["messages"])
    replacement = next(item for item in after["attentions"] if item["id"] == receipt["attention_id"])
    assert replacement["title"] == f"买入 {symbol} 200 {unit}（已按你的修改更新）"
    assert replacement["payload"]["supersedes_attention_id"] == card["id"]
    event, = matching(service, bot)
    params = {"event": event["id"]}
    web_trace = web.get(f"/api{path}/why", params=params).json()
    assert phone.get(f"/mobile/v1{path}/why", headers=HEADERS, params=params).json() == web_trace
    trace = web_trace["trace"]
    archived_trade, = [item["paper_trade"] for item in trace["events"] if "paper_trade" in item]
    assert archived_trade["id"] == filled.trade_id and archived_trade["quantity_unit"] == unit
    assert {(item["order"]["quantity"], item["order"]["quantity_unit"]) for item in trace["attentions"]} == {(100, unit), (200, unit)}
    reopened = BotService(cfg.data_dir, cfg.memory_dir)
    assert reopened.why(bot, event_id=event["id"]) == web_trace
    with reopened.connect() as db:
        stored = db.execute("SELECT title,payload,payload_sha256 FROM bot_attentions WHERE id=?", (card["id"],)).fetchone()
        assert stored["title"] == old_title and (stored["payload"], stored["payload_sha256"]) == before
    assert ledger_path.read_bytes() == ledger_bytes


def test_projection_recovers_a_ledger_commit_under_the_originating_order_bot(scene, monkeypatch):
    service, cfg, primary, clock = scene
    specialist = service.create(CreateBot(name="原订单席位", instructions="模拟交易验收", request_id=uuid4().hex))
    origin = specialist["id"]
    card = propose((service, cfg, origin, clock))
    assert synchronize(cfg.data_dir, cfg.memory_dir, None) is None
    assert not matching(service, primary) and not matching(service, origin)
    with monkeypatch.context() as interruption:
        def stop(*args, **kwargs):
            raise OSError("lost card acknowledgement after ledger commit")
        interruption.setattr(service, "_record_order_fill", stop)
        with pytest.raises(OSError):
            resolve((service, cfg, origin, clock), card)
    committed, = ledger(cfg)
    snapshot = (cfg.data_dir / "paper_trades.jsonl").read_bytes()
    version = synchronize(cfg.data_dir, cfg.memory_dir, None)
    assert version is not None and not matching(service, primary)
    evidence, = matching(service, origin)
    assert evidence["payload"]["attention_id"] == card["id"]
    assert evidence["payload"]["paper_trade"]["id"] == committed.trade_id
    partial = service.why(origin, event_id=evidence["id"])["trace"]
    assert partial["attentions"][0]["state"] == "waiting_price"

    reopened = BotService(cfg.data_dir, cfg.memory_dir)
    waiting, = reopened.snapshot(origin)["attentions"]
    assert resolve((reopened, cfg, origin, clock), waiting, "withdraw")["attention_state"] == "resolved"
    reopened.control(origin, ControlInput(action="set_primary", expected_revision=1, request_id=uuid4().hex))
    synchronize(cfg.data_dir, cfg.memory_dir, None)
    assert matching(reopened, origin) == [evidence] and not matching(reopened, primary)
    recovered = reopened.why(origin, event_id=evidence["id"])["trace"]
    assert recovered["attentions"][0]["execution"]["trade_id"] == committed.trade_id
    assert any(event["id"] == evidence["id"] for event in reopened.why(origin, work_id=card["work_id"])["trace"]["events"])
    assert (cfg.data_dir / "paper_trades.jsonl").read_bytes() == snapshot


def test_projection_handles_conflicting_source_and_never_reads_experiment_ledger(tmp_path):
    data, memory = tmp_path / "data", tmp_path / "memory"
    service = BotService(data, memory)
    bot = service.ensure_primary_bot()
    lab = data / "bots" / bot / "labs" / "separate" / "trades.jsonl"
    lab.parent.mkdir(parents=True)
    sample = {"symbol": "600000", "account": "mid_term", "side": "buy", "quantity": 100, "price": 8.0,
              "timestamp": "2026-12-01T10:00:00+08:00", "trade_id": "example"}
    lab.write_text(json.dumps(sample) + "\n")
    synchronize(data, memory, None)
    assert matching(service, bot) == []
    ledger_path = data / "paper_trades.jsonl"
    rows = [sample, {**sample, "quantity": 200}, {**sample, "trade_id": "real-ledger"}]
    ledger_path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    synchronize(data, memory, None)
    entry, = matching(service, bot)
    assert entry["payload"]["paper_trade"]["id"] == "real-ledger"
    ledger_path.write_text("corrupt")
    synchronize(data, memory, None)
    assert matching(service, bot) == [entry] and ledger_path.read_text() == "corrupt"
