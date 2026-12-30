from datetime import date
import json
from types import SimpleNamespace

import pytest

from trade_compass_agent.evaluation import discovery_shadow as shadow
from trade_compass_agent.evaluation.discovery_schedule import Decision, ObservationReview, Plan, Supervisor


def sample(i):
    day = f"2026-01-{i:02}"
    market = {}
    for n in range(10):
        code = f"{n:06}.SZ"
        market[code] = dict(BOARD_NAME="电子" if n < 5 else "能源", CHANGE_RATE=i+n,
                            CLOSE_PRICE=10, PE_TTM=20, PB_MRQ=2, SECUCODE=code)
    return dict(day=day, period="2025-09-30", captured=day, market=market, finance={}, notices={})


def plan():
    return Plan(sessions=["2026-01-06", "2026-01-07"], topics={}, total=5, daily=3, exploration=2)


def start(book):
    token, packet = book.claim()
    assert book.start(token)
    return token, packet


def test_blind_then_deeper_and_restart(tmp_path):
    path = tmp_path/"shadow.db"
    book = Supervisor(path, plan())
    frame = shadow.observation(sample(5), sample(6), book.snapshot())
    book.advance(frame)
    token, packet = start(book)
    assert len(packet["summaries"]) == 2 and not packet["disclosures"] and "details" not in packet
    code = next(iter(packet["summaries"]))
    assert book.finish(token, Decision(reason="板块变化", selection=dict(subject=code, question="能持续吗")))
    book = Supervisor(path, plan())
    book.advance(frame)
    token, packet = start(book)
    assert packet["subject"] == code and packet["shadow"] and packet["question"] == "能持续吗"
    assert list(packet["disclosures"]) == [packet["latest"]]
    review = ObservationReview(question="明天呢", reason="待查", risk="回落", evidence=[packet["latest"]],
                               follow_up="next_observation")
    assert book.finish(token, review)
    assert not book.claim()
    nxt = shadow.observation(sample(6), sample(7), book.snapshot())
    assert code not in nxt.summaries
    with pytest.raises(ValueError, match="baseline"):
        book.advance(nxt.model_copy(update={"receipts": ["x", "y"]}))
    book.advance(nxt)
    token, packet = start(book)
    assert packet["previous"] == review.model_dump() and len(packet["disclosures"]) == 2
    assert not book.finish(token, review)
    assert book.snapshot()["topics"]["new/"+code]["status"] == "invalid_reference"


@pytest.mark.parametrize("invalid", [False, True])
def test_no_manufactured_subject(tmp_path, invalid):
    book = Supervisor(tmp_path/"book", plan())
    book.advance(shadow.observation(sample(5), sample(6), book.snapshot()))
    token, _ = start(book)
    pick = dict(subject="absent", question="不在清单") if invalid else None
    assert book.finish(token, Decision(selection=pick, reason="不足")) is not invalid
    assert not book.claim() and not book.snapshot()["docs"]


def test_visibility_and_gaps():
    data = sample(6)
    data["finance"]["a"] = dict(NOTICE_DATE=data["day"], UPDATE_DATE="2026-01-07")
    data["notices"]["x"] = dict(eiTime="2026-01-07")
    assert shadow._visible(data) == ({}, {})
    with pytest.raises(ValueError, match="inconsistent"):
        shadow._pages(lambda i: (2, []), "k", 1)
    with pytest.raises(ValueError, match="duplicate"):
        shadow._pages(lambda i: (2, [{"k": "a"}]), "k", 1)
    with pytest.raises(ValueError, match="completed"):
        shadow.capture(date.max, date.min)
    same = sample(6)
    for r in same["market"].values():
        r["CHANGE_RATE"] = None
    assert not shadow.observation(sample(5), same, {"topics": {}}).details


def test_frozen_restart_and_gap(tmp_path, monkeypatch):
    from contextlib import nullcontext
    calls = []

    def capture(day, period):
        calls.append(day.day)
        if day.day == 7:
            raise TimeoutError
        return sample(day.day)

    monkeypatch.setattr(shadow, "capture", capture)
    book = Supervisor(tmp_path/"book", plan())
    lane = SimpleNamespace(plan=plan(), bot_id="demo", snapshot=book.snapshot, advance=book.advance,
                           authorized=lambda b: True, service=SimpleNamespace(
                               data_dir=tmp_path, connect=nullcontext, _bot=lambda *a: {}))
    args = lane, date(2026, 1, 5), date(2025, 9, 30)
    assert shadow.advance_shadow(*args, plan().sessions[0])
    assert not shadow.advance_shadow(*args, plan().sessions[0])
    assert calls == [5, 6]
    token, _ = start(book)
    book.finish(token, Decision(selection=None, reason="不足"))
    with pytest.raises(TimeoutError):
        shadow.advance_shadow(*args, plan().sessions[1])
    assert book.snapshot()["index"] == 0
    path = tmp_path/"discovery/demo/2026-01-06.json"
    receipt = json.loads(path.read_text())
    receipt["data"]["market"] = {}
    path.write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match="changed"):
        shadow.advance_shadow(*args, plan().sessions[0])


def test_supplement_is_bounded_and_idempotent(tmp_path, monkeypatch):
    from trade_compass_agent.bots.models import CreateBot
    from trade_compass_agent.bots.store import BotService
    from trade_compass_agent.evaluation.discovery_bot import BotDiscovery

    svc = BotService(tmp_path/"data", tmp_path/"memory")
    bot = svc.create(CreateBot(name="独立", instructions="核查", request_id="research-demo"))
    lane = BotDiscovery(svc, bot["id"], plan())
    data = sample(6)
    code = "000002.SZ"
    data["notices"] = {str(i): dict(eiTime=data["day"], title="公告",
                                    codes=[dict(stock_code=code[:6])]) for i in range(5)}
    lane.advance(shadow.observation(sample(5), data, lane.snapshot()))
    with svc.connect(write=True) as db:
        book = lane._book(db)
        token, _ = start(book)
        assert book.finish(token, Decision(reason="有公告", selection=dict(subject=code, question="影响")))
    seen = []

    def read(subject, article):
        seen.append((subject, article))
        return {"gap": "timeout"}

    monkeypatch.setattr(shadow, "_excerpt", read)
    shadow.supplement_pending(lane)
    shadow.supplement_pending(lane)
    assert len(seen) == 3
    with svc.connect(write=True) as db:
        _, packet = start(lane._book(db))
    assert packet["latest"].endswith("/pdf")
    assert "timeout" in packet["disclosures"][packet["latest"]]["text"]


def test_pdf_identity(monkeypatch):
    from trade_compass_agent.data import announcements
    from trade_compass_agent.runtime import pdf_evidence
    monkeypatch.setattr(announcements, "read_announcement_pdf", lambda a: b"test")
    monkeypatch.setattr(pdf_evidence, "extract_pdf", lambda *a, **kw: dict(
        sha256="digest", limitations=[], pages=[dict(page=1, text="证券代码： 123456 公司公告")]))
    article = "AN"+"0"*18
    assert shadow._excerpt("123456.SZ", article)["page"] == 1
    assert shadow._excerpt("123455.SZ", article)["gap"] == "unconfirmed_issuer"


def network_study(tmp_path, daily=4, *, adaptive=False, batch=None):
    from trade_compass_agent.bots.models import CreateBot
    from trade_compass_agent.bots.store import BotService
    from trade_compass_agent.evaluation.discovery_bot import BotDiscovery

    service = BotService(tmp_path/"data", tmp_path/"memory")
    bot = service.create(CreateBot(name="公开", instructions="研究", request_id="online-sample"))
    settings = plan().model_copy(update={"daily": daily, "total": 9 if adaptive else 8})
    if batch is not None:
        from trade_compass_agent.evaluation.discovery_schedule import BatchPlan
        settings = BatchPlan(**settings.model_dump(), **batch)
    lane = BotDiscovery(service, bot["id"], settings)
    lane.advance(shadow.observation(sample(5), sample(6), lane.snapshot(), online=True, adaptive=adaptive))
    with service.connect(write=True) as db:
        book = lane._book(db)
        token, packet = start(book)
        code = next(iter(packet["summaries"]))
        assert packet["online_screen"]
        assert book.finish(token, Decision(reason="估值分歧", selection=dict(subject=code, question="能持续吗")))
    return lane


def online_turn(lane, tool=None, attention="silent"):
    from trade_compass_agent.evaluation.discovery_online import Review
    with lane.service.connect(write=True) as db:
        book = lane._book(db)
        token, packet = start(book)
        answer = Review(action="fetch" if tool else "next_observation", question="折价合理吗", reason="现金",
                        alternative="周期", falsifier="利润率下降", tool=tool, evidence=[packet["latest"]],
                        growth_pct=12, attention=attention)
        return book.finish(token, answer), packet


def test_online_scope_restart_and_repricing(tmp_path, monkeypatch):
    from trade_compass_agent.evaluation import discovery_online as network
    from trade_compass_agent.evaluation.discovery_bot import BotDiscovery
    calls = []

    def load(code, day, finance):
        calls.append(code)
        row = dict(SECUCODE=code, REPORTDATE="2025-09-30", NOTICE_DATE="2025-10-20",
                   EITIME="2025-10-19", UPDATE_DATE="2025-10-20", BASIC_EPS=3)
        return [row, dict(row, REPORTDATE="2025-06-30", UPDATE_DATE="2026-01-07", BASIC_EPS=999)]

    monkeypatch.setattr(network, "_load", load)
    lane = network_study(tmp_path)
    ok, first = online_turn(lane, "financials")
    assert ok and not calls
    lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
    with lane.service.connect(write=True) as db:
        assert not lane._book(db).claim()
    assert network.fulfill(lane) and not network.fulfill(lane)
    ok, second = online_turn(lane, attention="review")
    assert ok and calls == [first["subject"]] and "financials" not in second["online"]["tools"]
    receipt = json.loads(second["disclosures"][second["latest"]]["text"])
    assert receipt["result"]["missing"] == ["2025-06-30"]
    assert [r["BASIC_EPS"] for r in receipt["result"]["rows"]] == [3]
    result = lane.snapshot()["events"][-1]["result"]["assessment"]
    assert result["conditional_return_pct"]["compression"] == pytest.approx(-10.4)
    assert result["attention"] == "review" and lane.snapshot()["used"] == 3
    lane.advance(shadow.observation(sample(6), sample(7), lane.snapshot(), online=True))
    ok, packet = online_turn(lane, attention="review")
    assert ok and "financials" in packet["online"]["tools"]
    assert lane.snapshot()["events"][-1]["result"]["assessment"]["attention"] == "silent"


@pytest.mark.parametrize("tool,daily", [("https://example.com", 4), ("financials", 2), ("pdf/other", 4)])
def test_reject_unfunded_or_unknown_fetch(tmp_path, tool, daily):
    lane = network_study(tmp_path, daily)
    assert not online_turn(lane, tool)[0]
    assert not lane.snapshot().get("public_request")


def test_no_replay_of_uncertain_public_fetch(tmp_path, monkeypatch):
    from trade_compass_agent.evaluation import discovery_online as network
    lane = network_study(tmp_path)
    assert online_turn(lane, "valuation")[0]
    calls = []

    def crash(*args):
        calls.append(args[0])
        raise RuntimeError("lost worker")

    monkeypatch.setattr(network, "fetch", crash)
    with pytest.raises(RuntimeError, match="lost worker"):
        network.fulfill(lane)
    with pytest.raises(ValueError, match="uncertain"):
        network.fulfill(lane)
    assert len(calls) == 1


@pytest.mark.parametrize("failure", ["wrong_code", "future", "missing", "timeout"])
def test_network_rejects_contamination(monkeypatch, failure):
    from trade_compass_agent.evaluation import discovery_online as network
    code = "000001.SZ"

    def rows(*args):
        if failure == "timeout":
            raise TimeoutError()
        if failure == "missing":
            return []
        return [dict(SECUCODE="000002.SZ" if failure == "wrong_code" else code,
                     TRADE_DATE="2026-01-07" if failure == "future" else "2026-01-06")]

    monkeypatch.setattr(network, "_load", rows)
    result = network.fetch(code, date(2026, 1, 6), "valuation",
                           {"本日": {"SECUCODE": code}, "公告ID标题入库时间节选": []})
    assert result["status"] == ("unavailable" if failure == "missing" else "execution_failed")


def test_reverse_excludes_self_and_missing_earnings():
    from trade_compass_agent.evaluation.discovery_online import reverse
    data = sample(6)["market"]
    code = "000001.SZ"
    assert "peer" not in reverse(code, data)["scenarios"]
    data[code]["PE_TTM"] = 12
    data["000005.SZ"]["BOARD_NAME"] = "电子"
    result = reverse(code, data)
    assert result["peers"] == 5 and result["consensus"] is None
    assert result["scenarios"]["peer"]["flat_pct"] == pytest.approx(-40)
    assert result["scenarios"]["compression"]["plus_ten_pct"] == pytest.approx(37.5)
    data[code]["PE_TTM"] = -4
    assert "gap" in reverse(code, data)


def adaptive_turn(lane, tool=None, **fields):
    from trade_compass_agent.evaluation.discovery_methods import Decision as Research
    if hasattr(lane.plan, "tool_total"):
        from trade_compass_agent.evaluation.discovery_methods import BatchDecision as Research
    with lane.service.connect(write=True) as db:
        book = lane._book(db)
        token, packet = start(book)
        answer = Research(action="fetch" if tool else "next_observation", question="下期能否持续", reason="经营变化",
                          alternative="一次性收益", falsifier="应收增加", tool=tool,
                          evidence=list(packet["disclosures"]), method="risk", why_now="现金压力",
                          **fields)
        return book.finish(token, answer), packet


def test_third_lookup_preserves_interpretation_and_risk_without_pe(tmp_path, monkeypatch):
    from trade_compass_agent.evaluation import discovery_online as network
    from trade_compass_agent.evaluation.discovery_bot import BotDiscovery

    lane = network_study(tmp_path, daily=5, adaptive=True)

    def rows(code, day, finance):
        if finance == "quality":
            return [dict(SECUCODE=code, REPORT_DATE="2025-09-30", NOTICE_DATE="2025-10-21",
                         UPDATE_DATE="2025-10-21", ZCFZL=76.2)]
        return []

    monkeypatch.setattr(network, "_load", rows)
    for left, tool in enumerate(["financials", "valuation", "quality"]):
        ok, packet = adaptive_turn(lane, tool, signal="none", attention="silent")
        assert ok and packet["online"]["remaining"] == 3-left
        lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
        assert network.fulfill(lane)
    fact = dict(period="2025-09-30", field="ZCFZL", value=76.2)
    ok, packet = adaptive_turn(lane, attention="review", signal="risk", fact=fact)
    assert ok and packet["online"]["remaining"] == 0 and not packet["online"]["tools"]
    assert lane.snapshot()["used"] == 5
    assert lane.snapshot()["events"][-1]["result"]["assessment"]["attention"] == "review"
    lane.advance(shadow.observation(sample(6), sample(7), lane.snapshot(), online=True, adaptive=True))
    assert adaptive_turn(lane, "quality", signal="none", attention="silent")[0]
    assert network.fulfill(lane)
    assert adaptive_turn(lane, attention="review", signal="risk", fact=fact)[0]
    assert lane.snapshot()["events"][-1]["result"]["assessment"]["basis"] == "no_new_verified_reference"


@pytest.mark.parametrize("signal,growth,quote,expected", [
    ("risk", None, "担保额度尚需审批", "review"),
    ("risk", None, "已发生逾期担保", "silent"),
    ("opportunity", None, "担保额度尚需审批", "silent"),
    ("opportunity", 7, "担保额度尚需审批", "review"),
])
def test_method_evidence_and_distinct_signal_gates(signal, growth, quote, expected):
    from trade_compass_agent.evaluation import discovery_methods as methods, discovery_online as online
    answer = methods.Decision(action="close", method="event", why_now="新的拟议安排", reason="评估影响",
                              question="发生了吗", alternative="正常授信", falsifier="到期未使用", signal=signal,
                              quote=quote, attention="review", growth_pct=growth, evidence=["doc"])
    receipt = dict(tool="pdf/id", status="observed", result=dict(sha256="digest", excerpt="担保额度尚需审批。"))
    pricing = online.reverse("000001.SZ", sample(6)["market"]) if signal != "risk" else dict(gap="no_pe")
    result = methods.evaluate(answer, pricing, {"doc": receipt}, set())
    assert result["attention"] == expected
    assert methods.evaluate(answer, pricing, {"other": receipt}, set())["attention"] == "silent"
    assert methods.evaluate(answer, pricing, {"doc": receipt}, {"digest"})["attention"] == "silent"
    assert methods.evaluate(answer.model_copy(update={"method": "earnings"}), pricing,
                            {"doc": receipt}, set())["attention"] == "silent"


def test_quality_vintage_and_duplicates(tmp_path, monkeypatch):
    from trade_compass_agent.evaluation import discovery_methods as methods, discovery_online as network
    row = dict(SECUCODE="A", REPORT_DATE="2025-09-30", NOTICE_DATE="2025-10-21",
               UPDATE_DATE="2026-01-06", ZCFZL=81)
    assert methods.quality([row], "A", date(2026, 1, 6))["gap"]
    with pytest.raises(ValueError):
        methods.quality([row], "B", date(2026, 1, 7))
    lane = network_study(tmp_path, daily=6, adaptive=True)
    assert adaptive_turn(lane, "quality", signal="none", attention="silent")[0]
    monkeypatch.setattr(network, "_load", lambda *_: [])
    assert network.fulfill(lane)
    ok, packet = adaptive_turn(lane, "quality", signal="none", attention="silent")
    assert not ok and "quality" not in packet["online"]["tools"]


def batch_study(tmp_path, limit=3, seconds=120):
    return network_study(tmp_path, daily=3, adaptive=True,
                         batch=dict(tool_daily=limit, tool_total=3, batch_seconds=seconds))


def request_set(lane, *extra):
    return adaptive_turn(lane, "financials", attention="silent", signal="none",
                         additional=[dict(tool=t, question="是否有独立依据") for t in extra])[0]


def test_batch_partial_failure_and_resume(tmp_path, monkeypatch):
    from trade_compass_agent.evaluation import discovery_online as network
    from trade_compass_agent.evaluation.discovery_bot import BotDiscovery

    lane = batch_study(tmp_path)
    calls = []

    def rows(code, day, finance):
        calls.append(finance)
        if finance == "quality":
            return [dict(SECUCODE=code, REPORT_DATE="2025-09-30", NOTICE_DATE="2025-10-21",
                         UPDATE_DATE="2025-10-21", ZCFZL=76.2)]
        if not finance:
            raise TimeoutError()
        return []

    monkeypatch.setattr(network, "_load", rows)
    assert request_set(lane, "valuation", "quality")
    assert lane.snapshot()["tool_usage"] == dict(total=0, daily=0, reserved=3)
    assert network.fulfill_one(lane)
    lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
    with lane.service.connect(write=True) as db:
        assert not lane._book(db).claim()
    assert network.fulfill(lane) and not network.fulfill(lane)
    assert calls == [True, False, "quality"]
    assert lane.snapshot()["tool_usage"] == dict(total=3, daily=3, reserved=0)
    assert [e["status"] for e in lane.snapshot()["events"] if e["action"] == "fetched"] == [
        "unavailable", "execution_failed", "observed"]
    fact = dict(period="2025-09-30", field="ZCFZL", value=76.2)
    ok, packet = adaptive_turn(lane, attention="review", signal="risk", fact=fact)
    assert ok and not packet["online"]["tools"] and lane.snapshot()["used"] == 3
    assert lane.snapshot()["events"][-1]["result"]["assessment"]["attention"] == "review"
    lane.advance(shadow.observation(sample(6), sample(7), lane.snapshot(), online=True, adaptive=True))
    assert lane.snapshot()["tool_usage"] == dict(total=3, daily=0, reserved=0)
    assert not adaptive_turn(lane, attention="silent", signal="none")[1]["online"]["tools"]


@pytest.mark.parametrize("limit,extra", [(1, "quality"), (3, "outside")])
def test_batch_rejects_whole_unfunded_or_unoffered_set(tmp_path, limit, extra):
    lane = batch_study(tmp_path, limit)
    assert not request_set(lane, extra)
    assert not lane.snapshot().get("public_request")
    assert lane.snapshot()["tool_usage"] == dict(total=0, daily=0, reserved=0)


def test_batch_duplicate(tmp_path):
    with pytest.raises(ValueError, match="repeated tool"):
        request_set(batch_study(tmp_path), "financials")


def test_batch_deadline_without_charge(tmp_path, monkeypatch):
    from trade_compass_agent.evaluation import discovery_online as network
    lane = batch_study(tmp_path, seconds=1)
    monkeypatch.setattr(network, "fetch", lambda *a, **kw: pytest.fail("unexpected I/O"))
    assert request_set(lane, "quality") and network.fulfill(lane)
    assert lane.snapshot()["tool_usage"] == dict(total=0, daily=0, reserved=0)
    assert [e["status"] for e in lane.snapshot()["events"] if e["action"] == "fetched"] == ["not_started"]*2
    assert adaptive_turn(lane, attention="silent", signal="none")[0]


def test_batch_uncertain_no_replay_and_revoke(tmp_path, monkeypatch):
    from trade_compass_agent.evaluation import discovery_online as network
    lane = batch_study(tmp_path)
    assert request_set(lane, "quality", "valuation")
    monkeypatch.setattr(network, "_load", lambda *a: [])
    assert network.fulfill_one(lane)

    def crash(*a, **kwargs):
        raise RuntimeError("interrupted")

    monkeypatch.setattr(network, "fetch", crash)
    with pytest.raises(RuntimeError, match="interrupted"):
        network.fulfill_one(lane)
    with pytest.raises(ValueError, match="uncertain"):
        network.fulfill(lane)
    assert lane.snapshot()["tool_usage"] == dict(total=2, daily=2, reserved=1)
    with lane.service.connect(write=True) as db:
        lane._book(db).control(revoke=True)
    assert lane.snapshot()["tool_usage"] == dict(total=2, daily=2, reserved=0)
    assert not lane.snapshot().get("public_request")


def market_book(tmp_path, daily=3, *, rotate=False):
    from trade_compass_agent.evaluation.discovery_schedule import MarketPlan
    from trade_compass_agent.evaluation.discovery_schedule import RotationPlan
    mode = RotationPlan if rotate else MarketPlan
    settings = mode(**plan().model_copy(update={"daily": daily, "exploration": 1}).model_dump(),
                          tool_total=4, tool_daily=4, batch_seconds=120)
    book = Supervisor(tmp_path/"book", settings)
    a, b = sample(5), sample(6)
    for data in (a, b):
        (tmp_path/(data["day"]+".json")).write_text(json.dumps(dict(data=data)))
    book.advance(shadow.observation(a, b, book.snapshot(), online=True, adaptive=True, wide=True))
    return book


@pytest.mark.parametrize("board,code", [("电子", "000000.SZ"), ("能源", "000005.SZ")])
def test_market_first_restart_and_member_selection(tmp_path, board, code):
    from trade_compass_agent.evaluation.discovery_market import expand
    book = market_book(tmp_path)
    token, packet = start(book)
    assert set(packet["summaries"]) == {"电子", "能源"} and ".SZ" not in json.dumps(packet)
    assert packet["summaries"]["电子"][:6] == [5, 5, 7, 8, 5, 0]
    answer = Decision(reason="比较两组", selection=dict(subject=board, question="有广度吗"))
    data = expand(tmp_path, packet, board, book.snapshot())
    assert book.finish(token, answer, expansion=data)
    book = Supervisor(tmp_path/"book", book.plan)
    token, members = start(book)
    assert len(members["summaries"]) == 5 and members["direction"]["board"] == board
    assert code in members["summaries"] and "market" not in members and "details" not in members
    assert book.finish(token, Decision(reason="检验分布", selection=dict(subject=code, question="能持续吗")))
    token, stock = start(book)
    assert stock["subject"] == code and stock["direction"]["member_test"] == "检验分布"
    assert stock["online"]["remaining"] == 0 and book.snapshot()["used"] == 3


def test_market_budget_and_evidence_boundary(tmp_path):
    from trade_compass_agent.evaluation.discovery_market import expand
    assert market_book(tmp_path, daily=2).claim() is None
    other = tmp_path/"new"
    other.mkdir()
    book = market_book(other)
    token, packet = start(book)
    (other/"2026-01-06.json").write_text('{"data":{}}')
    with pytest.raises(ValueError, match="changed market"):
        expand(other, packet, "电子", book.snapshot())
    assert not book.finish(token, Decision(reason="不存在", selection=dict(subject="未知", question="持续吗")))
    assert not book.claim()


def test_market_decline_and_exclusions(tmp_path):
    from trade_compass_agent.evaluation.discovery_market import groups, overview
    book = market_book(tmp_path)
    token, _ = start(book)
    assert book.finish(token, Decision(reason="样本无差异", selection=None))
    assert not book.claim() and book.snapshot()["used"] == 1
    a, b = sample(5), sample(6)
    b["market"]["000001.SZ"]["BOARD_NAME"] = "能源"
    b["market"]["000005.SZ"]["PE_TTM"] = -10
    b["finance"]["000006.SZ"] = dict(NOTICE_DATE=b["day"], UPDATE_DATE="2026-01-07", YSTZ=100)
    result = overview(groups(a, b), {"000007.SZ"})
    assert set(result) == {"能源"}
    assert result["能源"] == [5, 4, 12, 13, 5, 0, 20, 4, 2, 5, None, 0, None, 0]


def test_market_member_cannot_escape_board(tmp_path):
    from trade_compass_agent.evaluation.discovery_market import expand
    book = market_book(tmp_path)
    token, packet = start(book)
    data = expand(tmp_path, packet, "电子", book.snapshot())
    assert book.finish(token, Decision(reason="研究", selection=dict(subject="电子", question="扩散吗")), expansion=data)
    token, _ = start(book)
    assert not book.finish(token, Decision(reason="越界", selection=dict(subject="000005.SZ", question="为何")))
    assert not book.claim()


def rotating_book(path, daily=5):
    from trade_compass_agent.evaluation.discovery_market import expand
    book = market_book(path, daily=daily, rotate=True)
    token, packet = start(book)
    data = expand(path, packet, "电子", book.snapshot())
    assert book.finish(token, Decision(reason="比较", selection=dict(subject="电子", question="扩散吗")), expansion=data)
    return book


def rotation_answer(board="能源"):
    from trade_compass_agent.evaluation.discovery_schedule import MemberDecision
    return MemberDecision(reason="剔除极端值后不成立", selection=None,
                          redirect=dict(subject=board, question="盈利能否解释？", reason="比较有无盈利增长的公司"))


def test_redirect_after_disproof_survives_restart(tmp_path):
    from trade_compass_agent.evaluation.discovery_market import expand
    book = rotating_book(tmp_path)
    token, packet = start(book)
    assert packet["rotation"]["calls_left"] == 3 and set(packet["rotation"]["options"]) == {"能源"}
    data = expand(tmp_path, packet, "能源", book.snapshot())
    assert book.finish(token, rotation_answer(), expansion=data)
    book = Supervisor(tmp_path/"book", book.plan)
    assert not book.finish(token, rotation_answer(), expansion=data)
    token, other = start(book)
    assert other["direction"]["board"] == "能源" and "000000.SZ" not in other["summaries"]
    assert other["rotation"]["history"][0]["result"] == "剔除极端值后不成立"
    assert not other["rotation"]["options"]
    assert book.finish(token, Decision(reason="不值得再查", selection=None))
    assert not book.claim() and book.snapshot()["used"] == 3
    assert sum(e["action"] == "redirected" for e in book.snapshot()["events"]) == 1


@pytest.mark.parametrize("daily,board", [(3, "能源"), (5, "电子"), (5, "未知")])
def test_redirect_rejects_unfunded_repeat_and_unknown(tmp_path, daily, board):
    book = rotating_book(tmp_path, daily)
    token, packet = start(book)
    assert board not in packet["rotation"]["options"]
    assert not book.finish(token, rotation_answer(board))
    assert book.snapshot()["events"][-1]["action"] == "invalid_redirect"
    assert not book.claim()


def test_redirect_after_company_close(tmp_path):
    from trade_compass_agent.evaluation.discovery_market import expand
    from trade_compass_agent.evaluation.discovery_schedule import CompanyDecision
    book = rotating_book(tmp_path)
    token, members = start(book)
    code = next(iter(members["summaries"]))
    assert book.finish(token, Decision(reason="值得查", selection=dict(subject=code, question="现金流呢")))
    token, packet = start(book)
    assert packet["rotation"]["calls_left"] == 2
    fields = dict(question="现金流呢", reason="缺少线索", method="earnings", signal="none", why_now="不再跟踪",
                  evidence=[packet["latest"]], alternative="基数效应", falsifier="现金转好", attention="silent",
                  redirect=rotation_answer().redirect)
    with pytest.raises(ValueError, match="closing"):
        CompanyDecision(action="next_observation", **fields)
    data = expand(tmp_path, packet, "能源", book.snapshot())
    assert book.finish(token, CompanyDecision(action="close", **fields), expansion=data)
    assert book.snapshot()["topics"]["new/"+code]["status"] == "closed"
    token, other = start(book)
    assert other["direction"]["board"] == "能源" and not other["rotation"]["options"]
    assert book.finish(token, Decision(reason="无新增", selection=None))
    assert not book.claim()


def test_redirect_excludes_commitments_and_allows_stop(tmp_path):
    from trade_compass_agent.evaluation.discovery_schedule import MemberDecision
    book = rotating_book(tmp_path, daily=4)
    with book._transaction() as state:
        state["exploration"] = 2
    token, packet = start(book)
    assert packet["rotation"]["calls_left"] == 1 and not packet["rotation"]["options"]
    with pytest.raises(ValueError, match="cannot pursue"):
        MemberDecision(reason="冲突", selection=dict(subject="000001.SZ", question="为何"),
                       redirect=rotation_answer().redirect)
    assert book.finish(token, MemberDecision(reason="到此结束", selection=None))
    assert not book.claim() and book.snapshot()["exploration"] == 2


def test_old_review_protected_before_redirect(tmp_path):
    from trade_compass_agent.evaluation.discovery_market import expand
    from trade_compass_agent.evaluation.discovery_schedule import CompanyDecision, RotationPlan
    settings = RotationPlan(sessions=plan().sessions, topics={}, daily=4, total=8, exploration=1,
                            tool_total=4, tool_daily=4, batch_seconds=120)
    book = Supervisor(tmp_path/"book", settings)
    for i in (5, 6, 7):
        (tmp_path/(sample(i)["day"]+".json")).write_text(json.dumps(dict(data=sample(i))))
    code = None
    for i in (6, 7):
        book.advance(shadow.observation(sample(i-1), sample(i), book.snapshot(), online=True, adaptive=True, wide=True))
        token, packet = start(book)
        if i == 7:
            assert packet["subject"] == code and "rotation" not in packet and not packet["online"]["tools"]
            assert book.finish(token, CompanyDecision(action="close", question="完成", reason="无新增",
                               method="cycle", signal="none", why_now="停止", evidence=[packet["latest"]],
                               alternative="基数", falsifier="下滑", attention="silent"))
            token, packet = start(book)
        board = "电子" if i == 6 else "能源"
        data = expand(tmp_path, packet, board, book.snapshot())
        assert book.finish(token, Decision(reason="检测", selection=dict(subject=board, question="扩散吗")), expansion=data)
        token, members = start(book)
        if i == 6:
            code = next(iter(members["summaries"]))
            assert book.finish(token, Decision(reason="检验", selection=dict(subject=code, question="继续吗")))
            token, first = start(book)
            assert book.finish(token, CompanyDecision(action="next_observation", question="下一期", reason="等待",
                               method="cycle", signal="none", why_now="待查", evidence=[first["latest"]],
                               alternative="基数", falsifier="下滑", attention="silent"))
        else:
            assert members["rotation"]["calls_left"] == 1 and not members["rotation"]["options"]
            assert book.finish(token, Decision(reason="结束", selection=None))
            assert not book.claim()


def test_reporting_season_complete_or_no_receipt(monkeypatch):
    day = date(2026, 4, 23)
    seen = []

    def page(symbol, *, size, page, **kwargs):
        seen.append(page)
        rows = [dict(art_code=f"AN{n:018d}", notice_date=str(day))
                for n in range((page-1)*size, min(10003, page*size))]
        return dict(total_hits=10003, list=rows)

    monkeypatch.setattr(shadow, "announcement_page", page)
    assert len(shadow._notices(day)) == 10003
    assert seen == list(range(1, 102))
    with pytest.raises(ValueError, match="inconsistent"):
        shadow._pages(lambda p: (2 if p == 1 else 3, [dict(id=p)]), "id", 1)
    with pytest.raises(ValueError, match="invalid"):
        shadow._pages(lambda p: (-1, []), "id", 1)
    assert shadow._pages(lambda p: (0, []), "id", 1) == {}
