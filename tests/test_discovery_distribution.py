"""Dated distribution evidence can explain a price break. It cannot turn it into a return."""
from copy import deepcopy
from datetime import date
import json

import pytest

from test_discovery_guidance import CODE, DAY, ARTICLE, add, history, packet_for
from trade_compass_agent.bots.discovery_review import _market_reading
from trade_compass_agent.evaluation import discovery_expectations as ex
from trade_compass_agent.evaluation import discovery_online as online
from trade_compass_agent.evaluation import discovery_sections as sections
from trade_compass_agent.evaluation import discovery_tracking as tracking
from trade_compass_agent.evaluation import discovery_value as value
from trade_compass_agent.evaluation.agent_research import _hash

BASE = f"{DAY}/{CODE}"
INDEX = "distribution_index"


def issuer_document():
    text = (f"证券代码：{CODE[:6]}  证券简称：示例\n年度权益分派实施公告\n"
            "每10股派发现金红利2.86元（含税）\n股权登记日为2026年1月7日，除权除息日为2026年1月8日。")
    return dict(sha256="a"*64, status="extracted", limitations=[], page_count=1,
                pages=[dict(page=1, tables=[], text=text)])


def listing():
    entry = dict(art_code=ARTICLE, title="公司年度权益分派实施公告", eiTime="2025-12-29 09:13:00",
                 notice_date="2025-12-30", codes=[{"stock_code": CODE[:6]}],
                 columns=[dict(column_code="001002002001005")])
    return dict(total_hits=1, list=[entry])


def screen(monkeypatch, *, plan=True, quotes=None):
    tape = history()
    tape[0].update(CLOSE_PRICE=10.71, CHANGE_RATE=0)
    p, source = packet_for(monkeypatch, tape=quotes or tape)

    def menu():
        docs = p["disclosures"]
        state = dict(tracking=True, marginal=True, expectations=True, filing_sections={}, docs=docs,
                     test_price_basis=True, check_distributions=plan)
        view = deepcopy(source)
        tracking.menu(state, {"documents": list(docs)}, BASE, view)
        return view
    return p, menu


def test_price_break_opens_an_optional_issuer_check_in_the_new_plan_only(monkeypatch):
    older, legacy = screen(monkeypatch, plan=False)
    assert INDEX not in online.offers(legacy(), adaptive=True, comparisons=True)
    packet, menu = screen(monkeypatch)
    assert packet["expectations"]["report_sensitivity"]["gap"] == "price_basis_changed"
    tools = online.offers(menu(), adaptive=True, comparisons=True)
    assert INDEX in tools and INDEX not in online.offers(menu())
    assert "pdf/"+ARTICLE not in tools
    assert older["expectations"] == packet["expectations"]
    view = {"online": {"tools": {INDEX: tools[INDEX]}}}
    value.configure(view, {}, menu())
    assert view["online"]["targets"][INDEX] == {"articles": []}
    receipt = packet["disclosures"][BASE+"/online/price_path"]
    receipt["text"] = receipt["text"].replace("10.71", "10.72")
    with pytest.raises(ValueError):
        menu()


@pytest.mark.parametrize("change", ["normal", "shares_after", "missing", "negative", "no_baseline"])
def test_does_not_offer_unsupported_comparisons(monkeypatch, change):
    q = history()
    if change != "normal":
        q[1].update(CLOSE_PRICE=9.71, CHANGE_RATE=0)
        q[0].update(CLOSE_PRICE=9.71)
    if change == "shares_after":
        q[0]["TOTAL_SHARES"] += 1
    elif change == "missing":
        del q[1]
    elif change == "no_baseline":
        q[2]["PE_TTM"] = None
    packet, menu = screen(monkeypatch, quotes=q)
    if change == "negative":
        doc = packet["disclosures"][BASE+"/online/financials"]
        got = json.loads(doc["text"])
        got["result"]["rolling"]["trailing_yuan"] = -10
        doc["text"] = json.dumps(dict(got, digest=_hash(got["result"])))
    assert INDEX not in online.offers(menu(), adaptive=True, comparisons=True)


def test_issuer_evidence_needs_both_dates_and_one_unambiguous_unit(monkeypatch):
    doc = issuer_document()
    assert "cash_terms" not in sections.index(doc)
    parsed = sections.index(doc, distribution_for=CODE)
    assert parsed["cash_terms"] == dict(record="2026-01-07", ex="2026-01-08", amount="2.86", per_shares=10,
                                        record_page=1, ex_page=1, amount_page=1)
    alt = issuer_document()
    p = alt["pages"][0]
    p["text"] = p["text"].split("股权登记日")[0].replace("每10股派发现金红利2.86", "每股现金红利0.286")
    p["tables"] = [{"index": 1, "rows": [["股份类别", "除权（息）日", "股权登记日"],
                              ["B股", "2026/1/8", "2026/1/5"], ["A股", "2026/1/8", "2026/1/7"]]}]
    assert sections.index(alt, distribution_for=CODE)["cash_terms"]["per_shares"] == 1
    for extra in ("每股现金红利0.5元(含税)", "股权登记日2026年1月6日", "除权除息日2026年1月5日"):
        bad = issuer_document()
        bad["pages"][0]["text"] += "\n" + extra
        assert "cash_terms" not in sections.index(bad, distribution_for=CODE)
    assert "cash_terms" not in sections.index(doc, distribution_for="000222.SZ")
    assert "cash_terms" not in sections.index(dict(doc, status="partial"), distribution_for=CODE)


def test_full_model_to_inbox_rebuild_preserves_the_gap_and_checks_the_entire_reference_set(monkeypatch):
    from trade_compass_agent.evaluation import discovery_distribution as dist
    p, menu = screen(monkeypatch)
    def catalogue(symbol, **kw):
        assert symbol == CODE[:6] and kw["last"] == date(2026, 1, 7)
        return listing()
    monkeypatch.setattr(dist, "announcement_page", catalogue)
    idx = add(p, menu(), DAY, INDEX)
    assert "pdf/"+ARTICLE in online.offers(menu(), adaptive=True, comparisons=True)
    assert value.facts(json.loads(p["disclosures"][idx]["text"])) == {"article/"+ARTICLE: listing()["list"][0]["title"]}
    def pdf(code, article, **kw):
        assert (code, article) == (CODE, ARTICLE) and kw["check_distributions"]
        return sections.index(issuer_document(), distribution_for=CODE)
    monkeypatch.setattr(online, "_excerpt", pdf)
    main = add(p, menu(), DAY, "pdf/"+ARTICLE)
    ex.configure(p, test_price_basis=True)
    saved = p["expectations"]
    assert saved["price_windows"]["2026-01-07"] == saved["report_sensitivity"] == {"gap": "price_basis_changed"}
    entry, = saved["pricing_tests"]
    assert entry["break_even"]["low_pe"] == pytest.approx(1071/130)
    assert entry["cash_basis"]["events"][0]["cash_per_share"] == .286
    assert entry["cash_basis"]["before"] == "2026-01-06"
    assert entry["cash_basis"]["events"][0]["article"] == ARTICLE
    assert entry["cash_basis"]["events"][0]["sha256"] == "a"*64
    def read(record):
        return _market_reading(menu(), record, p["disclosures"], test_price_basis=True, check_distributions=True)
    rec = dict(expectations=saved, evidence=list(reversed(p["disclosures"])))
    assert read(rec)["pricing_tests"] == [entry]
    with pytest.raises(ValueError):
        _market_reading(menu(), rec, p["disclosures"], test_price_basis=True)
    for key in (idx, main, BASE+"/online/price_path", BASE+"/online/financials"):
        with pytest.raises(ValueError):
            read(dict(rec, evidence=[k for k in rec["evidence"] if k != key]))
        less = deepcopy(p)
        del less["disclosures"][key]
        ex.configure(less, test_price_basis=True)
        assert not any(t.get("break_even") for t in less["expectations"].get("pricing_tests", []))
    altered = deepcopy(rec)
    altered["expectations"]["pricing_tests"][0]["cash_basis"]["events"][0]["ex"] = "2026-01-03"
    with pytest.raises(ValueError):
        read(altered)
    for target, amount in (("amount", "2.85"), ("record", "2026-01-06"), ("ex", "2026-01-09")):
        changed = deepcopy(p)
        doc = changed["disclosures"][main]
        source = json.loads(doc["text"])
        source["result"]["cash_terms"][target] = amount
        doc["text"] = json.dumps(dict(source, digest=_hash(source["result"])))
        ex.configure(changed, test_price_basis=True)
        assert not any(t.get("break_even") for t in changed["expectations"].get("pricing_tests", []))


@pytest.mark.parametrize("damage", ["wrong_subject", "invalid", "partial", "correction", "late", "empty", "outage"])
def test_catalogue_never_treats_missing_or_unrelated_articles_as_a_cash_adjustment(monkeypatch, damage):
    from trade_compass_agent.evaluation import discovery_distribution as dist
    _, menu = screen(monkeypatch)
    raw = listing()
    row = raw["list"][0]
    if damage == "wrong_subject":
        row["codes"][0]["stock_code"] = "123456"
    if damage == "invalid":
        row["art_code"] = "any"
    if damage == "partial":
        raw["total_hits"] = 102
    if damage == "correction":
        row["title"] += "更正公告"
    if damage == "late":
        row["eiTime"] = str(DAY)
    if damage == "empty":
        raw.update(total_hits=0, list=[])
    def read(*args, **kwargs):
        if damage == "outage":
            raise TimeoutError
        return raw
    monkeypatch.setattr(dist, "announcement_page", read)
    result = online.fetch(CODE, DAY, INDEX, menu(), adaptive=True, comparisons=True)
    expected = "execution_failed" if damage in ("wrong_subject", "invalid", "outage") else "unavailable"
    assert result["status"] == expected and "articles" not in result["result"]


def test_distribution_replay_keeps_source_identity_and_the_gap_after_restart(tmp_path, monkeypatch):
    import test_discovery_frontier as fx
    from trade_compass_agent.bots.discovery import PublicDistributionPlan
    from trade_compass_agent.bots.discovery_review import inbox
    from trade_compass_agent.evaluation import discovery_distribution as dist

    dates = [date(2026, 1, d) for d in (7, 8, 9, 12)]
    monkeypatch.setattr(fx, "DAYS", dates)
    subject = fx.CODE
    lane = fx.lane_at(tmp_path, PublicDistributionPlan, period=date(2025, 9, 30))
    root = lane.service.data_dir / "discovery" / lane.bot_id
    current = root / f"{DAY}.json"
    frame = json.loads(current.read_text())["data"]
    frame["market"][subject]["CLOSE_PRICE"] = 20.40
    current.write_text(json.dumps(dict(data=frame, digest=_hash(frame))))
    fx.advance(lane, 1)
    fx.step(lane, fx.pick("A"))
    fx.step(lane, fx.sc.MemberStudy(selection=dict(subject=subject, question="核对基准"), reason="价差"))
    tape = history()
    for i, row in enumerate(tape):
        row.update(SECUCODE=subject, CLOSE_PRICE=20.40 if i == 0 else 20.29,
                   CHANGE_RATE=2 if i == 0 else 0, PE_TTM=8)
    from test_discovery_baseline import financials
    def load(code, day, tool):
        assert (code, day) == (subject, DAY)
        return dict(issued_reports=[dict(r, SECUCODE=code) for r in financials()], priced_path=tape)[tool]
    monkeypatch.setattr(online, "_load", load)
    offers = listing()
    offers["list"][0]["codes"] = [dict(stock_code=subject[:6])]
    monkeypatch.setattr(dist, "announcement_page", lambda *a, **kw: offers)
    def pdf(code, article, **kw):
        assert kw["check_distributions"] and article == ARTICLE and code == subject
        raw = issuer_document()
        page = raw["pages"][0]
        page["text"] = page["text"].replace(CODE[:6], subject[:6])
        return sections.index(raw, distribution_for=code)
    monkeypatch.setattr(online, "_excerpt", pdf)
    start, ids = f"{DAY}/{subject}", []
    for tool, field in [("financials", "PARENT_NETPROFIT"), ("price_path", "price_response"),
                        (INDEX, "articles"), ("pdf/"+ARTICLE, "excerpt")]:
        answer = fx.marginal_study(action="fetch", tool=tool, evidence=[start, *ids],
                                    needs={tool: dict(field=field, decision="是否仍有独立依据")})
        packet = fx.step(lane, fx.sc.GapStudy(**answer.model_dump()))
        assert tool in packet["online"]["tools"]
        assert (INDEX in packet["online"]["tools"]) == (tool == INDEX)
        assert online.fulfill(lane)
        ids.append(start+"/online/"+tool)
        lane = fx.BotDiscovery(fx.BotService(lane.service.data_dir, lane.service.memory_dir), lane.bot_id, lane.plan)
    decision = fx.sc.GapStudy(**dict(fx.peer_final(subject).model_dump(), evidence=ids))
    final = fx.step(lane, decision)
    assert INDEX not in final["online"]["tools"]
    assert "pdf/"+ARTICLE not in final["online"]["tools"]
    event, = final["expectations"]["pricing_tests"]
    assert event["cash_basis"]["events"][0]["cash_per_share"] == .286
    before = lane.snapshot()
    item, = inbox(lane.service, lane.bot_id)["items"]
    assert not item["review"] and item["market"]["scenario"] == {"gap": "price_basis_changed"}
    assert item["market"]["pricing_tests"] == [event]
    assert any(ref["kind"] == "权益分派实施公告目录" for ref in item["evidence"])
    reopened = fx.BotService(lane.service.data_dir, lane.service.memory_dir)
    assert inbox(reopened, lane.bot_id)["items"] == [item] and lane.snapshot() == before


def test_later_pages_cannot_supply_amounts_or_dates_by_accident():
    doc = issuer_document()
    front = doc["pages"][0]
    front["text"] = front["text"].replace("每10股", ("普通信息。" * 1000) + "\n每10股")
    assert "cash_terms" not in sections.index(doc, distribution_for=CODE)
