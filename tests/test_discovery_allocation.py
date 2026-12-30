from datetime import date

import pytest

from trade_compass_agent.evaluation.discovery_allocation import Allocation, candidates, outcome_frame
from trade_compass_agent.evaluation.discovery_pricing import pricing_screen, report_frame
from trade_compass_agent.evaluation.discovery_schedule import (
    EarningsReview, Plan, Supervisor,
)


def sample(day="2026-08-20", prefix="A"):
    def quotes(d, move):
        return [dict(SECUCODE=prefix+str(i), TRADE_DATE=d, TOTAL_SHARES=10, BOARD_NAME="机械",
                     PE_TTM=8 if i < 3 else 20, CLOSE_PRICE=10+move if i < 3 else 10) for i in range(9)]

    def reports(period, d, gain):
        return [dict(SECUCODE=prefix+str(i), REPORTDATE=period, UPDATE_DATE=d, NOTICE_DATE=d, EITIME=d,
                     YSTZ=gain, SJLTZ=gain, MGJYXJJE=1, BASIC_EPS=2, PARENT_NETPROFIT=12,
                     TOTAL_OPERATE_INCOME=20) for i in range(3)]

    return dict(early=quotes("2026-07-01", 2), pre=quotes("2026-07-22", 1), now=quotes(day, 0),
                h=reports("2026-03-31", "2026-04-30", 5), q=reports("2026-06-30", "2026-08-01", 10),
                guide=[dict(SECUCODE="other", REPORT_DATE="2026-06-30", PREDICT_FINANCE_CODE="004",
                            NOTICE_DATE="2026-07-15")])


def setup_book(tmp_path, daily=3):
    plan = Plan(sessions=["2026-08-20", "2026-09-20", "2026-10-30", "2026-11-04", "2026-12-02"],
                topics={}, daily=daily, total=8, exploration=2)
    book = Supervisor(tmp_path/"book", plan)
    frame, _ = pricing_screen(**sample(), state=book.snapshot(), allocation_due=plan.sessions[1])
    book.advance(frame)
    return book


def allocate(book, subjects, citations=()):
    token, packet = book.claim()
    assert book.start(token)
    answer = Allocation(picks=[dict(subject=s, question="经营现金能覆盖吗", check="cash_cover")
                               for s in subjects], reason="比较风险", feedback_ids=list(citations))
    return book.finish(token, answer), packet


def test_multiple_and_feedback(tmp_path):
    book = setup_book(tmp_path)
    ok, packet = allocate(book, ["A2", "A0"])
    assert ok and not packet["feedback"] and not packet["disclosures"]
    for code in ("A2", "A0"):
        token, detail = book.claim()
        assert detail["subject"] == code and book.start(token)
        assert book.finish(token, EarningsReview(question="下期", reason="待证", risk="反证",
                                                 evidence=[detail["latest"]], follow_up="next_report"))
    assert not book.claim() and book.snapshot()["exploration"] == 1
    early = sample()["now"]
    later = sample("2026-09-20")["now"]
    later[1]["CLOSE_PRICE"] = 12
    later[2]["TOTAL_SHARES"] = 13
    result = outcome_frame(book.plan.sessions[0], early, later, book.snapshot())
    book.advance(result)
    book = Supervisor(tmp_path/"book", book.plan)
    book.advance(result)
    assert not book.claim()
    reports = [dict(row, REPORTDATE="2026-09-30", NOTICE_DATE="2026-10-27", EITIME="2026-10-27",
                    UPDATE_DATE="2026-10-27") for row in sample()["q"]]
    book.advance(report_frame(book.plan.sessions[2], reports, book.snapshot()))
    for _ in range(2):
        token, detail = book.claim()
        assert book.start(token)
        assert book.finish(token, EarningsReview(question="已核查", reason="不足", risk="季节性",
                                                 evidence=[detail["latest"]], follow_up="close"))
    nxt, _ = pricing_screen(**sample("2026-11-04", "B"), state=book.snapshot(), allocation_due=book.plan.sessions[-1])
    book.advance(nxt)
    ok, packet = allocate(book, [], ["prices/2026-08-20"])
    assert ok and not book.claim()
    feedback = packet["feedback"]
    groups = feedback["prices/2026-08-20"]["groups"]["双增长加速"]
    assert groups["passed"]["positive"] == 1 and groups["selected"]["gaps"] == 1
    assert feedback["report/A0/2026-09-30"]["outcome"] == "failed"
    assert len(feedback) == 3


@pytest.mark.parametrize("subjects,refs", [(["A0","A1"], []), (["absent"], []), (["A0"], ["future"])])
def test_no_partial_or_unfunded_picks(tmp_path, subjects, refs):
    book = setup_book(tmp_path, daily=2)
    ok, packet = allocate(book, subjects, refs)
    assert not ok and packet["slots"] == 1 and not book.snapshot()["docs"]


def test_duplicate_and_window(tmp_path):
    book = setup_book(tmp_path)
    assert not allocate(book, ["A1", "A1"])[0]
    with pytest.raises(ValueError):
        outcome_frame(book.plan.sessions[0], sample()["now"], sample("2026-10-30")["now"], book.snapshot())
    early = sample()["now"]
    early[1]["TOTAL_SHARES"] = 91
    with pytest.raises(ValueError):
        outcome_frame(book.plan.sessions[0], early, sample("2026-09-20")["now"], book.snapshot())


def test_expansion_and_dedup(tmp_path):
    data = sample()
    data["q"][0].update(YSTZ=2, MGJYXJJE=3)
    data["q"][1].update(YSTZ=2)
    data["h"][1].update(SJLTZ=-10)
    data["q"][2].update(MGJYXJJE=-1)
    frame, diag = pricing_screen(**data, state={"topics": {}}, allocation_due=date(2026, 9, 20))
    assert set(frame.pool.values()) == {"现金覆盖改善","归母增速转正"}
    assert not diag["counts"].get("eligible")
    book = setup_book(tmp_path)
    seen, _ = pricing_screen(**data, state=book.snapshot(), allocation_due=date(2026, 9, 20))
    assert not seen.pool
    assert candidates({}, {}, {}, set(), 5) == ({}, [])


def test_screen_cannot_spend_last_slot_or_use_later_evidence(tmp_path):
    from trade_compass_agent.evaluation.discovery_schedule import Frame
    book = setup_book(tmp_path, daily=1)
    assert not book.claim() and book.snapshot()["used"] == 0
    assert book.snapshot()["events"][-1]["action"] == "no_review_slot"
    with pytest.raises(ValueError, match="unsettled"):
        book.advance(Frame(day=book.plan.sessions[1], closes={}))


def start_studies(tmp_path, count=1, daily=5, total=7):
    from trade_compass_agent.evaluation.discovery_explore import ResearchPlan
    plan = Plan(sessions=["2026-08-20", "2026-09-20", "2026-10-30"],
                topics={}, daily=daily, total=total, exploration=1)
    book = Supervisor(tmp_path/"study", plan)
    frame, _ = pricing_screen(**sample(), state=book.snapshot(), allocation_due=plan.sessions[1], explore=True)
    book.advance(frame)
    token, packet = book.claim()
    assert packet["explore"] and "peer_sources" not in packet
    assert book.start(token)
    assert book.finish(token, ResearchPlan(reason="核实利润改善", feedback_ids=[], picks=[
        dict(subject=k, question="盈利可持续吗", hypothesis="定价能力改善", alternative="行业周期")
        for k in list(packet["summaries"])[:count]]))
    return book


def step(packet, tool=None, action="close", **kwargs):
    from trade_compass_agent.evaluation.discovery_explore import Step
    history = packet["investigation"]["history"]
    if tool:
        action = "probe"
        kwargs["probe"] = dict(tool=tool, operator="ge", threshold=2, purpose="检验增幅")
    return Step(action=action, reason="核对增幅", risk="季节性",
                evidence=[history[-1]["id"] if history else packet["latest"]], **kwargs)


def test_fair_studies_restart_and_refutation(tmp_path):
    book = start_studies(tmp_path, 2, daily=4)
    token, first = book.claim()
    assert book.start(token)
    assert "actual" not in str(first) and first["investigation"]["remaining"] == 1
    assert book.finish(token, step(first, "multiple_change"))
    book = Supervisor(tmp_path/"study", book.plan)
    token, other = book.claim()
    assert other["subject"] != first["subject"] and not other["investigation"]["tools"]
    assert book.start(token) and book.finish(token, step(other))
    token, last = book.claim()
    assert last["subject"] == first["subject"]
    receipt, = last["investigation"]["history"]
    assert receipt["outcome"] == "contradicted" and receipt["value"] == 0
    assert not last["investigation"]["tools"]
    assert book.start(token) and book.finish(token, step(last, action="refute"))
    assert book.snapshot()["used"] == 4 and book.claim() is None


@pytest.mark.parametrize("case", ["duplicate", "missing", "invented", "unfunded", "error"])
def test_reject_unsupported_continuation(tmp_path, case, monkeypatch):
    from trade_compass_agent.evaluation.discovery_explore import TOOLS
    if case == "error":
        monkeypatch.setitem(TOOLS, "cash_quality", ("cash", lambda *_: 1/0))
    book = start_studies(tmp_path, total=3 if case == "unfunded" else 6)
    token, packet = book.claim()
    assert book.start(token) and book.finish(token, step(packet, "cash_quality"))
    token, packet = book.claim()
    record, = packet["investigation"]["history"]
    assert record["outcome"] == ("execution_failed" if case == "error" else "unavailable")
    answer = step(packet, action="refute")
    if case == "invented":
        answer = step(packet).model_copy(update={"evidence": ["invented"]})
    if case in ("duplicate", "unfunded"):
        answer = step(packet, "peer_growth" if case == "unfunded" else "cash_quality")
    assert book.start(token) and not book.finish(token, answer)
    assert not book.claim() and book.snapshot()["used"] == 3


@pytest.mark.parametrize("foreign", [True, False])
def test_study_future_comparison(tmp_path, foreign):
    book = start_studies(tmp_path)
    token, packet = book.claim()
    assert book.start(token) and book.finish(token, step(packet, "multiple_change"))
    token, packet = book.claim()
    assert book.start(token) and book.finish(token, step(packet, action="next_report",
                                             future=dict(metric="margin_pct", operator="ge", threshold=61)))
    assert book.snapshot()["used"] == 3 and not book.claim()
    early = sample()["now"]
    later = sample("2026-09-20")["now"]
    book.advance(outcome_frame(book.plan.sessions[0], early, later, book.snapshot()))
    reports = [dict(row, REPORTDATE="2026-09-30", NOTICE_DATE="2026-10-27", EITIME="2026-10-27",
                    UPDATE_DATE="2026-10-27") for row in sample()["q"]]
    book.advance(report_frame(book.plan.sessions[2], reports, book.snapshot()))
    token, resumed = book.claim()
    feedback = book.snapshot()["feedback"][resumed["latest"]]
    assert feedback["outcome"] == "contradicted" and feedback["value"] == 60
    assert resumed["comparison"] == feedback
    receipt = resumed["previous"]["investigation"]["history"][0]["id"]
    answer = EarningsReview(question="跨期复核", reason="条件未满足", risk="同行差异",
                            follow_up="close", evidence=[resumed["latest"], packet["latest"],
                            "other/multiple_change" if foreign else receipt])
    assert book.start(token)
    assert book.finish(token, answer) is (not foreign)
    assert resumed["previous"]["future"]["threshold"] == 61 and "investigation" not in resumed


def test_correction_invalidates_probe(tmp_path):
    from trade_compass_agent.evaluation.discovery_schedule import Disclosure
    book = start_studies(tmp_path)
    token, packet = book.claim()
    assert book.start(token)
    book.publish(Disclosure(subject=packet["subject"], available=packet["day"],
                            id="replacement", supersedes=packet["latest"], text="更正"))
    assert not book.finish(token, step(packet, "quarter_margin"))
    assert not book.claim() and book.snapshot()["used"] == 2


def test_matched_peer_sample_and_quarter(tmp_path):
    from trade_compass_agent.evaluation.discovery_schedule import ExplorationScreen
    data = sample()
    data["q"].extend(dict(data["q"][0], SECUCODE="A"+str(i), YSTZ=4) for i in range(3, 9))
    data["q"][-1]["UPDATE_DATE"] = "2026-08-21"
    for row in data["q"][:3]:
        row.update(PARENT_NETPROFIT=24, TOTAL_OPERATE_INCOME=60)
    frame, _ = pricing_screen(**data, state=dict(topics={}, cohorts={}), allocation_due="2026-09-20", explore=True)
    key = next(iter(frame.details))
    assert len(frame.peers[key]) == 7
    bad = frame.model_dump()
    bad["peers"][key][0]["available"] = "2026-08-21"
    with pytest.raises(ValueError):
        ExplorationScreen.model_validate(bad)
    import json
    from trade_compass_agent.evaluation.discovery_explore import TOOLS
    raw = json.loads(frame.details[key].text)
    peers = [p.model_dump() for p in frame.peers[key]]
    for tool, expected in [("quarter_margin", -30), ("peer_growth", 6), ("peer_margin", -20)]:
        assert TOOLS[tool][1](raw, peers)[0] == pytest.approx(expected)


def open_book(tmp_path, **override):
    from trade_compass_agent.evaluation.discovery_explore import ResearchPlan
    from trade_compass_agent.evaluation.discovery_schedule import OpenScreen
    plan = Plan(sessions=["2026-08-20", "2026-09-20", "2026-10-30", "2027-04-20", "2027-05-10"],
                topics={}, daily=6, total=10, exploration=1)
    book = Supervisor(tmp_path/"open", plan)
    frame, _ = pricing_screen(**sample(), state=book.snapshot(), allocation_due=plan.sessions[1], explore=True)
    code = next(iter(frame.details))
    doc = dict(subject=code, id="file", title="公开报告", digest="a"*64, notice="2026-08-20",
               ingested="2026-08-19", pages=["目录", "主营收入增加来自海外销量增长"])
    doc.update(override)
    book.advance(OpenScreen(**frame.model_dump(), archives=[doc]))
    token, packet = book.claim()
    assert packet["catalogs"][code]["file"]["pages"] == 2 and "海外销量" not in str(packet)
    assert book.start(token) and book.finish(token, ResearchPlan(
        reason="核实来源", feedback_ids=[], picks=[dict(subject=code, question="增长持续吗",
                                                     hypothesis="业务改善", alternative="低基数")]))
    return book


def open_turn(book, *, action="lookup", attention="silent", quote=None, **kwargs):
    from trade_compass_agent.evaluation.discovery_open import OpenStep
    token, packet = book.claim()
    history = packet["investigation"]["history"]
    ids = [packet["latest"], *(r["id"] for r in history)]
    decision = None if action in ("lookup", "probe") else dict(attention=attention, why_now="新增依据", quote=quote)
    answer = OpenStep(action=action, reason="核对", risk="季节性", decision=decision, evidence=ids, **kwargs)
    assert book.start(token)
    return book.finish(token, answer)


@pytest.mark.parametrize("change", [dict(subject="other"), dict(notice="2026-08-21"), dict(ingested="2026-08-20")])
def test_archive_scope(tmp_path, change):
    with pytest.raises(ValueError, match="unlinked"):
        open_book(tmp_path, **change)


@pytest.mark.parametrize("page,quote,expected", [
    (None, "主营收入增加来自海外销量增长", "missing_primary_quote"),
    ("file#2", "主营收入来自政府补助", "missing_primary_quote"),
    ("file#2", "主营收入增加来自海外销量增长", "review"),
])
def test_attention_requires_measured_condition_and_opened_text(tmp_path, page, quote, expected):
    book = open_book(tmp_path)
    assert open_turn(book, lookup=dict(tool="search", terms=["主营收入"]))
    book = Supervisor(tmp_path/"open", book.plan)
    receipt = book.snapshot()["events"][-1]["receipt"]
    assert receipt["detail"]["hits"][0]["page"] == "file#2"
    if page:
        assert open_turn(book, lookup=dict(tool="read", page=page))
    assert open_turn(book, action="probe", probe=dict(tool="multiple_change", purpose="观察估值",
                                                      operator="ge", threshold=0))
    assert open_turn(book, action="close", attention="review", quote=quote)
    assert book.snapshot()["events"][-1]["result"]["attention"] == expected
    assert not book.claim()


def test_foreign_page_and_unexposed_files(tmp_path):
    book = open_book(tmp_path)
    assert not open_turn(book, lookup=dict(tool="read", page="other#2"))
    assert book.snapshot()["events"][-1]["action"] == "invalid_page"


def test_financial_tools_and_budget(tmp_path):
    book = open_book(tmp_path)
    for tool in ("financials", "valuation", "industry"):
        assert open_turn(book, lookup=dict(tool=tool))
        receipt = book.snapshot()["events"][-1]["receipt"]
        if tool == "industry":
            assert receipt["outcome"] == "unavailable"
        else:
            assert len(receipt["detail"]["rows"]) == (2 if tool == "financials" else 3)
    assert not open_turn(book, lookup=dict(tool="read", page="file#2"))


def test_revise_pause_reactivate_after_restart(tmp_path):
    from trade_compass_agent.evaluation.discovery_open import Revision
    book = open_book(tmp_path)
    assert open_turn(book, lookup=dict(tool="read", page="file#2"))
    page_id = book.snapshot()["events"][-1]["receipt"]["id"]
    assert open_turn(book, action="next_report", future=dict(metric="eps", operator="ge", threshold=3))
    book.advance(outcome_frame(book.plan.sessions[0], sample()["now"], sample("2026-09-20")["now"],
                               book.snapshot()))
    for i, (period, published, cash) in enumerate([
            ("2026-09-30", "2026-10-25", 1), ("2026-12-31", "2027-04-15", 1),
            ("2027-03-31", "2027-04-29", 4)], 2):
        book = Supervisor(tmp_path/"open", book.plan)
        rows = [dict(row, REPORTDATE=period, NOTICE_DATE=published, EITIME=published, UPDATE_DATE=published,
                     MGJYXJJE=cash) for row in sample()["q"]]
        frame = report_frame(book.plan.sessions[i], rows, book.snapshot())
        book.advance(frame)
        book.advance(frame)
        if i == 3:
            assert not book.claim() and book.snapshot()["used"] == 4
            continue
        token, packet = book.claim()
        assert packet["revise"] and "actual" not in str(packet)
        assert packet["comparison"]["outcome"] == ("contradicted" if i == 2 else "met")
        if i == 4:
            assert packet["previous"]["hypothesis"] == "现金改善"
        answer = Revision(action="pause" if i == 2 else "close", hypothesis="现金改善", alternative="预收款增加",
                          question="现金可持续吗", reason="盈利承压", risk="季节性", evidence=[packet["latest"], page_id],
                          decision=dict(attention="silent", why_now="证据不足"),
                          future=dict(metric="cash_per_share", operator="ge", threshold=2) if i == 2 else None)
        assert book.start(token) and book.finish(token, answer)
    assert book.snapshot()["used"] == 5 and not book.claim()
