"""No live service calls. Use the same plan, database and evidence writer as the isolated Bot."""
from datetime import date
import json

import pytest

from trade_compass_agent.bots.models import CreateBot
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.evaluation import discovery_market as market
from trade_compass_agent.evaluation import discovery_online as network
from trade_compass_agent.evaluation import discovery_schedule as sc
from trade_compass_agent.evaluation import discovery_shadow as shadow
from trade_compass_agent.evaluation import discovery_value as value
from trade_compass_agent.evaluation.discovery_bot import BotDiscovery

CODE = "000000.SZ"
DAY = date(2026, 1, 6)
END = date(2025, 9, 30)


def rows(code, end, tool):
    return [dict(SECUCODE=code, REPORT_DATE=f"{year}-09-30", UPDATE_DATE=f"{year}-10-20",
                 NOTICE_DATE=f"{year}-10-19", PARENT_NETPROFIT=v, OPERATE_COST=None,
                 INVEST_INCOME=v-1) for year, v in [(2025, 10.1), (2024, 11.4)]]


def study(path, plan_type=sc.ValuePlan):
    service = BotService(path/"data", path/"memory")
    bot = service.create(CreateBot(name="研究", instructions="研究", request_id="value-test"))
    plan = plan_type(sessions=[DAY, date(2026, 1, 7), date(2026, 1, 8)], topics={}, batch_seconds=120)
    lane = BotDiscovery(service, bot["id"], plan)

    def sample(day):
        quotes = {}
        for i in range(6):
            code = f"{i:06}.SZ"
            quotes[code] = dict(BOARD_NAME="A", CHANGE_RATE=i, CLOSE_PRICE=10, PE_TTM=8, PB_MRQ=i+1, SECUCODE=code)
        finance = {CODE: dict(REPORTDATE=str(END), SECUCODE=CODE, UPDATE_DATE="2025-10-20",
                              NOTICE_DATE="2025-10-19", SJLTZ=10, YSTZ=20)}
        data = dict(day=day, period=str(END), captured=day, market=quotes, finance=finance, notices={})
        (path/(day+".json")).write_text(json.dumps(dict(data=data)))
        return data

    lane.advance(shadow.observation(sample("2026-01-05"), sample(str(DAY)), lane.snapshot(),
                                    online=True, adaptive=True, wide=True))
    with service.connect(write=True) as db:
        book = lane._book(db)
        token, packet = book.claim()
        assert book.start(token)
        spec = dict(group="pb", bins=2, match={"today": "positive"})
        pick = sc.FirstDirection(reason="研究", selection=dict(subject="A", question="扩散", test=spec))
        assert book.finish(token, pick, expansion=market.expand(path, packet, "A", book.snapshot()))
        token, packet = book.claim()
        assert book.start(token)
        assert book.finish(token, sc.MemberStudy(reason="例外", selection=dict(subject=CODE, question="盈利")))
    return lane


def step(lane, action="fetch", field="INVEST_INCOME", **kwargs):
    with lane.service.connect(write=True) as db:
        book = lane._book(db)
        token, packet = book.claim()
        assert book.start(token)
        args = dict(method="earnings", reason="可比增量", question="盈利", alternative="基数", falsifier="利润下滑",
                    action=action, verdict="unresolved", change_reason="待查", signal="none", attention="silent",
                    why_now="复核", evidence=list(packet["disclosures"]))
        if action == "fetch":
            args.update(tool="income_yoy", needs={"income_yoy": dict(field=field, decision="下滑则削弱")})
        args.update(kwargs)
        return book.finish(token, sc.ValueStudy(**args)), packet


def test_value_receipt_restart_watch_and_counterevidence(tmp_path, monkeypatch):
    lane = study(tmp_path)
    monkeypatch.setattr(network, "_load", rows)
    ok, packet = step(lane)
    assert ok and "income_yoy" in packet["online"]["tools"]
    assert network.fulfill(lane)
    lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
    assert not network.fulfill(lane)
    watch = dict(kind="new_report", until="2026-05-01", on_hit="复算", on_expiry="review")
    ok, packet = step(lane, "next_observation", verdict="weakens", watch=watch, change_reason="投资收益下降")
    assert ok and packet["evidence_log"][0]["change"] == "new_fact"
    assert "PARENTNETPROFIT" not in packet["online"]["targets"]["quality"]
    assert "PARENT_NETPROFIT" not in packet["online"]["targets"]["financials"]
    result = lane.snapshot()["events"][-1]["result"]
    assert result["verdict"] == "weakens" and result["gain"]["new_targets"] == [packet["latest"]]
    draft = result["proposal"]
    assert draft["state"] == "proposed" and draft["report_after"] == str(END) and draft["subject"] == CODE
    assert not value.gain(lane.snapshot()["topics"]["new/"+CODE], result["evidence"])["new_targets"]


def test_disallow_unoffered_field_and_expired_watch(tmp_path):
    lane = study(tmp_path)
    assert not step(lane, field="unknown")[0]
    assert not lane.snapshot().get("public_request") and lane.snapshot()["tool_usage"]["total"] == 0
    second = tmp_path/"other"
    second.mkdir()
    lane = study(second)
    assert not step(lane, "next_observation", watch=dict(kind="new_filing", until=str(DAY),
                    on_hit="查看公告", on_expiry="expire"))[0]
    assert lane.snapshot()["events"][-1]["action"] == "invalid_watch"
    with pytest.raises(ValueError, match="price comparison"):
        value.Watch(kind="close", until=str(DAY), on_hit="核查", on_expiry="review")


def test_exact_pair_and_missing_not_zero():
    data = rows(CODE, END, "")
    res = value.compare(data, CODE, DAY, END, "income_yoy")
    assert res["changes"]["INVEST_INCOME"] == -1.3 and "OPERATE_COST" not in res["changes"]
    assert "OPERATE_COST" in res["missing"]
    for bad in (data[:1], [data[0], dict(data[1], REPORT_DATE="2024-06-30")],
                [dict(data[0], UPDATE_DATE=str(DAY)), data[1]]):
        assert value.compare(bad, CODE, DAY, END, "income_yoy")["gap"] == "missing_visible_comparable"
    for bad in ([data[0], data[0]], [dict(data[0], SECUCODE="bad")]):
        with pytest.raises(ValueError):
            value.compare(bad, CODE, DAY, END, "income_yoy")


@pytest.mark.parametrize("amount,expected", [(10.1, "duplicate"), (18, "conflict"), (None, "missing_target")])
def test_repeated_fact_and_conflict_never_promote(amount, expected):
    from types import SimpleNamespace
    topic = {}
    key = str(END)+"/PARENT_NETPROFIT"
    for tool, field, number in (("financials", "PARENT_NETPROFIT", 10.1), ("quality", "PARENTNETPROFIT", amount)):
        topic["last_request"] = dict(source_version="snapshot", needs={tool: dict(keys=[key])})
        receipt = dict(tool=tool, status="observed", result=dict(rows=[{"REPORT_DATE": str(END), field: number}]))
        value.assess(topic, SimpleNamespace(id=tool), receipt)
    assert topic["evidence_log"][-1]["change"] == expected
    assert topic["known_facts"][key]["value"] == 10.1
    assessment = dict(attention="review", supporting_ids=["quality"])
    answer = SimpleNamespace(fact=SimpleNamespace(period=END, field="PARENTNETPROFIT"))
    value.check_support(topic, answer, assessment)
    assert assessment["attention"] == "silent"
    assessment = dict(attention="review", supporting_ids=["financials"])
    value.check_support(topic, answer, assessment)
    assert assessment["attention"] == ("silent" if expected == "conflict" else "review")


def test_missing_target_no_credit_and_valid_support(tmp_path, monkeypatch):
    lane = study(tmp_path)
    monkeypatch.setattr(network, "_load", rows)
    assert step(lane)[0] and network.fulfill(lane)
    assert step(lane, "close", fact=dict(period=str(END), field="INVEST_INCOME", value=9.1),
                attention="review", signal="risk", verdict="weakens")[0]
    assert lane.snapshot()["events"][-1]["result"]["assessment"]["attention"] == "review"


@pytest.mark.parametrize("reverse", [False, True])
def test_same_target_batch_rejected_in_both_orders(tmp_path, reverse):
    lane = study(tmp_path)
    items = [("income_yoy", "PARENT_NETPROFIT"), ("quality", "PARENTNETPROFIT")]
    if reverse:
        items.reverse()
    needs = {tool: dict(field=field, decision="交叉验证") for tool, field in items}
    ok, _ = step(lane, tool=items[0][0], needs=needs, additional=[dict(tool=items[1][0], question="再查一次")])
    assert not ok and lane.snapshot()["events"][-1]["action"] == "invalid_evidence_target"
    assert not lane.snapshot().get("public_request")


def test_partial_failure_does_not_erase_valid_evidence(tmp_path, monkeypatch):
    lane = study(tmp_path)

    def load(code, day, tool):
        if tool == "quality_yoy":
            raise TimeoutError()
        return rows(code, day, tool)

    monkeypatch.setattr(network, "_load", load)
    needs = {tool: dict(field=field, decision="下降则削弱") for tool, field in
             [("income_yoy", "INVEST_INCOME"), ("quality_yoy", "KCFJCXSYJLR")]}
    assert step(lane, needs=needs, additional=[dict(tool="quality_yoy", question="扣非呢")])[0]
    assert network.fulfill_one(lane)
    assert network.fulfill(BotDiscovery(lane.service, lane.bot_id, lane.plan))
    ok, packet = step(lane, "close")
    assert ok and packet["evidence_log"][-1]["status"] == "execution_failed"
    gain = lane.snapshot()["events"][-1]["result"]["gain"]
    assert gain["new_targets"][0].endswith("income_yoy") and gain["gaps"] == [packet["latest"]]


def test_comparison_must_preserve_unseen_sequential_periods(tmp_path, monkeypatch):
    lane = study(tmp_path)

    def load(code, end, tool):
        if tool == "quality_yoy":
            return [dict(SECUCODE=code, REPORT_DATE=f"{year}-09-30", UPDATE_DATE=f"{year}-10-20",
                         NOTICE_DATE=f"{year}-10-19", **dict.fromkeys(value.FIELDS, 1)) for year in (2025, 2024)]
        assert tool == "quality"
        return [dict(SECUCODE=code, REPORT_DATE="2025-06-30", UPDATE_DATE="2025-08-15",
                     NOTICE_DATE="2025-08-15", PARENTNETPROFIT=2)]

    monkeypatch.setattr(network, "_load", load)
    needs = dict(quality_yoy=dict(field="PARENTNETPROFIT", decision="同比是否下降"))
    assert step(lane, tool="quality_yoy", needs=needs)[0] and network.fulfill(lane)
    lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
    target = "prev1:PARENTNETPROFIT"
    ok, packet = step(lane, tool="quality", needs=dict(quality=dict(field=target, decision="环比是否下降")))
    assert ok
    available = packet["online"]["targets"]["quality"]
    assert "PARENTNETPROFIT" not in available and available[target] == ["2025-06-30/PARENT_NETPROFIT"]
    assert available["prev3:PARENTNETPROFIT"] == ["2024-12-31/PARENT_NETPROFIT"]
    assert network.fulfill(lane)
    ok, packet = step(lane, "close")
    assert ok and packet["evidence_log"][-1]["change"] == "new_fact"
    assert len(lane.snapshot()["events"][-1]["result"]["gain"]["new_targets"]) == 1


def test_failure_not_hidden_by_omitted_citation():
    topic = dict(evidence_log=[dict(document="absent", status="unavailable"),
                               dict(document="failed", status="execution_failed")])
    result = value.gain(topic, ["failed"])
    assert result["uncited"] == ["absent"] and result["gaps"] == ["absent", "failed"]
    assert not result["new_targets"]


def follow(lane, day, price=10, extra=None, screen=False):
    before = lane.snapshot()["receipts"][-1]
    doc = lane.snapshot()["docs"][f"{DAY}/{CODE}"]
    view = json.loads(doc["text"])
    view["本日"].update(CLOSE_PRICE=price, CHANGE_RATE=(price-10)*10)
    view["跟踪"] = extra
    d = date(2026, 1, day)
    filing = sc.Disclosure(id=f"{d}/{CODE}", subject=CODE, available=d, text=json.dumps(view))
    frame = sc.MarketScreen(day=d, before=date(2026, 1, day-1), period=END,
                            overview={"B": [5]} if screen else {}, closes={}, summaries={}, details={},
                            filings=[filing], receipts=[before, str(day)*64])
    lane.advance(frame)
    lane.advance(frame)
    return BotDiscovery(lane.service, lane.bot_id, lane.plan)


def watch(kind="close", expiry="expire"):
    return dict(kind=kind, until="2026-01-08", on_hit="复算", on_expiry=expiry,
                **(dict(operator="gte", threshold=11) if kind == "close" else {}))


def test_tracking_restart_hit_and_feedback(tmp_path):
    lane = study(tmp_path, sc.TrackingPlan)
    assert step(lane, "next_observation", watch=watch())[0]
    before = lane.snapshot()["used"]
    lane = follow(lane, 7)
    with lane.service.connect(write=True) as db:
        assert lane._book(db).claim() is None
    assert lane.snapshot()["used"] == before
    lane = follow(lane, 8, 11, screen=True)
    ok, packet = step(lane, "close", verdict="weakens")
    assert ok and packet["wake"]["cause"] == "hit" and packet["previous"]["question"] == "盈利"
    assert lane.snapshot()["research_outcomes"][-1]["wake"]["state"] == "settled"
    with lane.service.connect(write=True) as db:
        _, p = lane._book(db).claim()
        assert "market" in p and p["research_history"]["earnings"]["changed"] == 1


@pytest.mark.parametrize("policy", ["review", "expire"])
def test_tracking_expiry_gap_and_revoke(tmp_path, policy):
    lane = study(tmp_path, sc.TrackingPlan)
    assert step(lane, "next_observation", watch=watch("new_report", policy))[0]
    lane = follow(lane, 7, extra={"gap": "execution_failed"})
    w = lane.snapshot()["topics"]["new/"+CODE]["watch"]
    assert w["observations"][0]["outcome"] == "execution_failed" and "cursor" not in w
    lane = follow(lane, 8)
    with lane.service.connect(write=True) as db:
        book = lane._book(db)
        if policy == "review":
            token, packet = book.claim()
            assert packet["wake"]["cause"] == "expiry"
            book.control(revoke=True)
            assert not book.start(token)
        assert book.claim() is None


def test_catalogue_bound_menu_and_no_title_support(tmp_path, monkeypatch):
    from trade_compass_agent.evaluation import discovery_tracking as tracking
    lane = study(tmp_path, sc.TrackingPlan)
    article = "AN"+"1"*18
    row = dict(art_code=article, codes=[dict(stock_code=CODE[:6])], title="公开公告",
               notice_date=str(DAY), eiTime=str(DAY))
    monkeypatch.setattr(tracking, "announcement_page", lambda *a, **k: dict(list=[row], total_hits=1))
    ok, p = step(lane, tool="filing_search", needs={"filing_search": dict(field="articles", decision="找原文")})
    assert ok and "pdf/"+article not in p["online"]["tools"]
    assert network.fulfill(lane)
    ok, p = step(lane, "close")
    assert ok and "pdf/"+article in p["online"]["tools"] and "filing_search" not in p["online"]["tools"]
    assert not lane.snapshot()["research_outcomes"][-1]["supported"]
    row["codes"][0]["stock_code"] = "111111"
    with pytest.raises(ValueError):
        tracking.catalogue(CODE, DAY)


@pytest.mark.parametrize("kind", ["new_report", "new_filing"])
def test_tracking_new_version_only(tmp_path, kind):
    lane = study(tmp_path, sc.TrackingPlan)
    assert step(lane, "next_observation", watch=watch(kind))[0]

    def extra(period, visible):
        if kind == "new_report":
            return dict(rows=[dict(SECUCODE=CODE, REPORTDATE=period, UPDATE_DATE=visible,
                                   NOTICE_DATE=visible, EITIME=visible)], missing=[])
        return dict(articles=[["AN"+"1"*18, "公告", visible]], dates={"AN"+"1"*18: visible}, partial=False)

    lane = follow(lane, 7, extra=extra(str(END), str(DAY)))
    assert not lane.snapshot()["topics"]["new/"+CODE]["pending"]
    lane = follow(lane, 8, extra=extra("2025-12-31", "2026-01-07"))
    ok, packet = step(lane, "next_observation", watch=watch(kind) | {"until": "2026-02-01"})
    assert ok and packet["wake"]["cause"] == "hit"
    state = lane.snapshot()
    assert state["research_outcomes"][-1]["wake"]["state"] == "settled"
    assert state["topics"]["new/"+CODE]["watch"]["state"] == "waiting"
