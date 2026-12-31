"""Point-in-time issuer labels in public market research and the owner's review."""
import json

import pytest

from trade_compass_agent.evaluation import discovery_market as market

from test_discovery_choices import read
from test_discovery_frontier import BotDiscovery, CODE, DAYS, advance, lane_at, peer_final, pick, sc, step


def dated_lane(tmp_path, captured):
    lane = lane_at(tmp_path, sc.ExpectationPlan)
    root = lane.service.data_dir / "discovery" / lane.bot_id
    for day in DAYS[:2]:
        path = root / f"{day}.json"
        data = json.loads(path.read_text())["data"]
        data["captured"] = captured
        data["market"][CODE].update(SECURITY_NAME_ABBR="市集股份" if day == DAYS[1] else "市集前名",
                                    COMPANY_NAME="事后全称")
        data["finance"][CODE].update(SECURITY_NAME_ABBR="财务新名", COMPANY_NAME="事后全称")
        data["notices"] = {"notice": dict(eiTime=f"{day} 15:30:00", codes=[{"stock_code": CODE[:6]}],
                                          title="*ST样例：风险提示公告")}
        path.write_text(json.dumps(dict(data=data, digest=sc._hash(data))))
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(selection=dict(subject=CODE, question="现金回款是否改善"), reason="核实订单"))
    return lane


@pytest.mark.parametrize(("captured", "state", "label", "on"), [
    ("2026-01-06T19:00:01+08:00", "same_day", "市集股份", "2026-01-06"),
    ("2026-01-06T15:59:59+00:00", "same_day", "市集股份", "2026-01-06"),
    ("2026-01-06T16:00:00+00:00", "backfill", CODE, "2026-01-07"),
    ("2026-01-16T22:00:00+08:00", "backfill", CODE, "2026-01-16"),
    ("2026-01-06T10:59:59Z", "unknown", CODE, None),
    ("2026-01-05T22:00:00+08:00", "unknown", CODE, None),
    ("2026-01-06T21:00:00", "unknown", CODE, None),
    ("2026-01-06", "unknown", CODE, None),
    ("invalid", "unknown", CODE, None),
])
def test_historical_names_not_in_model_or_owner_labels_after_restart(tmp_path, monkeypatch, captured, state, label, on):
    lane = dated_lane(tmp_path, captured)
    raw = lane.snapshot()
    key = f"{DAYS[1]}/{CODE}"
    assert "市集前名" in raw["docs"][key]["text"]
    lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
    packet = step(lane, peer_final(CODE))
    encoded = json.dumps(packet, ensure_ascii=False)
    view = json.loads(packet["disclosures"][key]["text"])
    assert all(label not in encoded for label in ("市集前名", "事后全称", "财务新名"))
    assert ("市集股份" in encoded) == (label != CODE)
    assert "*ST样例：风险提示公告" in encoded
    assert view["本日"]["SECUCODE"] == CODE and view["本日"]["BOARD_NAME"] == "A"
    assert view["本日"]["CLOSE_PRICE"] == view["前次"]["CLOSE_PRICE"] == 10
    assert view["财务"]["SJLTZ"] == 12
    assert view["行情来源"]["state"] == state
    owner = read(lane, monkeypatch)
    item, = owner["items"]
    assert item["name"] == label and item["subject"] == CODE
    assert item["quote_origin"] == {"state": state, "captured_on": on}
    assert owner["allocation"]["directions"][0]["studies"] == [item["id"]]
    assert lane.snapshot()["docs"] == raw["docs"]
    assert lane.snapshot()["receipts"] == raw["receipts"]


def test_a_tool_result_or_dated_announcement_is_not_a_mutable_quote():
    for identifier in ["2026-01-06/000000.SZ/online/report_index", "notice"]:
        doc = dict(id=identifier, subject=CODE, available=str(DAYS[1]), text="公告中的原始证券简称")
        assert market.for_research(doc) == doc


@pytest.mark.parametrize("change", [{"SECUCODE": "000099.SZ"}, {"TRADE_DATE": "2026-01-07"},
                                     {"SECUCODE": None}, {"TRADE_DATE": 42}])
def test_same_day_capture_does_not_override_quote_identity(change):
    source = {"抓取时间": "2026-01-06T19:00:01+08:00",
              "本日": dict(dict(SECUCODE=CODE, TRADE_DATE=str(DAYS[1]), SECURITY_NAME_ABBR="市集股份"), **change)}
    with pytest.raises(ValueError):
        market.quote_origin(source, CODE, str(DAYS[1]))


def test_historical_valuation_series_retains_economic_fields_without_provider_aliases(tmp_path):
    from test_discovery_pricing import inputs, pricing_screen

    raw = inputs()
    for key in ("early", "pre", "now", "h", "q", "guide"):
        for row in raw[key]:
            row.update(SECURITY_NAME_ABBR="新简称", COMPANY_NAME="新全称")
    frame, _ = pricing_screen(**raw)
    plan = sc.Plan(sessions=[frame.day, "2025-11-05"], topics={}, daily=2, total=2, exploration=1)
    book = sc.Supervisor(tmp_path/"book", plan)
    book.advance(frame)
    token, _ = book.claim()
    assert book.start(token)
    assert book.finish(token, sc.Decision(reason="核查", selection=dict(subject="0", question="检验")))
    _, packet = sc.Supervisor(tmp_path/"book", plan).claim()
    text = packet["disclosures"][packet["latest"]]["text"]
    assert "新简称" not in text and "新全称" not in text
    assert json.loads(text)["quotes"][1]["TOTAL_SHARES"] == raw["pre"][0]["TOTAL_SHARES"]
    assert "新简称" in frame.details["0"].text
