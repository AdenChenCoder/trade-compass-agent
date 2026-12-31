import pytest

from trade_compass_agent.evaluation.discovery_pricing import pricing_screen
from trade_compass_agent.evaluation.discovery_schedule import Supervisor, Plan, Decision


def inputs():
    def quotes(day, close):
        return [dict(SECUCODE=str(i), TRADE_DATE=day, TOTAL_SHARES=100, BOARD_NAME="行业",
                     CLOSE_PRICE=close if not i else 10, PE_TTM=10 if not i else 15) for i in range(6)]

    def report(period, day, growth):
        return [dict(SECUCODE="0", REPORTDATE=period, UPDATE_DATE=day, NOTICE_DATE=day, EITIME=day,
                     YSTZ=growth, SJLTZ=growth, MGJYXJJE=1, BASIC_EPS=2, PARENT_NETPROFIT=110)]

    return dict(early=quotes("2025-09-01", 12), pre=quotes("2025-10-20", 11),
                now=quotes("2025-11-04", 10), h=report("2025-06-30", "2025-08-18", 5),
                q=report("2025-09-30", "2025-10-29", 20),
                guide=[dict(SECUCODE="0", REPORT_DATE="2025-09-30", PREDICT_FINANCE_CODE="004",
                            NOTICE_DATE="2025-10-10", PREDICT_AMT_LOWER=95, PREDICT_AMT_UPPER=100)])


def test_rank_to_bot_packet(tmp_path):
    data = inputs()
    frame, diag = pricing_screen(**data)
    assert diag["facts"]["0"]["anchor"] == "above_range"
    assert frame == pricing_screen(**{k: v[::-1] for k, v in data.items()})[0]
    plan = Plan(sessions=[frame.day, "2025-11-05"], topics={}, daily=2, total=2, exploration=1)
    book = Supervisor(tmp_path/"book", plan)
    book.advance(frame)
    token, packet = book.claim()
    assert "10.00%" in packet["summaries"]["0"] and not packet["disclosures"]
    assert book.start(token)
    assert book.finish(token, Decision(reason="核查", selection=dict(subject="0", question="何时证伪")))
    resumed = Supervisor(tmp_path/"book", plan)
    resumed.advance(frame)
    _, packet = resumed.claim()
    assert packet["subject"] == "0" and "PARENT_NETPROFIT" in packet["disclosures"][packet["latest"]]["text"]


@pytest.mark.parametrize("table,key,value", [
    ("now", "CLOSE_PRICE", 12), ("early", "CLOSE_PRICE", 9), ("q", "UPDATE_DATE", "2025-11-06"),
    ("q", "EITIME", "2025-10-19"), ("q", "MGJYXJJE", -1), ("h", "SJLTZ", 30),
    ("guide", "PREDICT_AMT_UPPER", 110), ("guide", "NOTICE_DATE", "2025-10-23"),
    ("guide", "PREDICT_FINANCE_CODE", "002"), ("pre", "TOTAL_SHARES", 99),
    ("now", "PE_TTM", 16), ("q", "BASIC_EPS", None)])
def test_counterexamples(table, key, value):
    data = inputs()
    data[table][0][key] = value
    assert not pricing_screen(**data)[0].details


def test_guidance_coverage():
    data = inputs()
    data["guide"][0]["PREDICT_AMT_UPPER"] = 109.8
    assert pricing_screen(**data, minimum_beat_pct=0)[0].details
    assert pricing_screen(**data)[1]["counts"]["small_beat"] == 1
    data["guide"][0]["SECUCODE"] = "another"
    assert pricing_screen(**data)[1]["facts"]["0"]["anchor"] == "continuation"
    data["guide"].clear()
    with pytest.raises(ValueError):
        pricing_screen(**data)
    data["now"].append(data["now"][0])
    with pytest.raises(ValueError, match="ambiguous"):
        pricing_screen(**data)


def test_balanced_ranks_and_reverse_pricing():
    from trade_compass_agent.evaluation.discovery_ranking import earnings_hurdles, rank_pool
    data = inputs()
    frame, diag = pricing_screen(**data, balanced=True)
    assert frame.period.isoformat() == "2025-09-30"
    assert diag["ranking"]["scores"] == {"0": .5}
    facts = {c: dict(diag["facts"]["0"], pe=pe, post_excess_pp=gap)
             for c, pe, gap in [("a", 14, -15), ("b", 9, -1), ("c", 9, -1)]}
    old = {k: data["h"][0] for k in facts}
    actual = {k: dict(data["q"][0], MGJYXJJE=0.1 if k == "a" else 2,
                      YSTZ=100 if k == "a" else 10) for k in facts}
    orders = rank_pool(facts, old, actual)["orders"]
    assert orders["acceleration"][0] == "a"
    assert orders["balanced"] == ["b", "c", "a"]
    for row in earnings_hurdles(12, 17).values():
        for key, target in [("flat_pct", 1), ("plus_ten_pct", 1.1)]:
            assert (1+row[key]/100)*row["exit_pe"]/12 == pytest.approx(target)
    with pytest.raises(ValueError):
        earnings_hurdles(0, 12)


def waiting(path):
    from trade_compass_agent.evaluation.discovery_schedule import EarningsReview
    frame, _ = pricing_screen(**inputs(), balanced=True)
    plan = Plan(sessions=[frame.day, "2026-03-01", "2026-03-02", "2026-03-03"],
                topics={}, total=4, daily=2, exploration=1)
    book = Supervisor(path, plan)
    book.advance(frame)
    token, _ = book.claim()
    assert book.start(token)
    assert book.finish(token, Decision(reason="需复核", selection=dict(subject="0", question="可持续？")))
    token, packet = book.claim()
    assert book.start(token)
    assert packet["report_period"] == "2025-09-30"
    assert book.finish(token, EarningsReview(reason="现金", question="年报", risk="低基数",
                                             evidence=[packet["latest"]], follow_up="next_report"))
    return plan


def test_wait_survives_restart_and_wakes_once(tmp_path):
    from trade_compass_agent.evaluation.discovery_pricing import report_frame
    from trade_compass_agent.evaluation.discovery_schedule import Disclosure, EarningsReview, ReportFrame
    path = tmp_path/"wait.db"
    plan = waiting(path)
    book = Supervisor(path, plan)
    state = book.snapshot()
    assert state["topics"]["new/0"]["waiting_for"]["after"] == "2025-09-30"
    book.publish(Disclosure(id="noise", subject="0", available=plan.sessions[0], text="财报预告"))
    row = dict(inputs()["q"][0], TOTAL_OPERATE_INCOME=300, REPORTDATE="2025-12-31",
               NOTICE_DATE="2026-03-01", UPDATE_DATE="2026-03-01", EITIME="2026-03-01")
    assert not report_frame(plan.sessions[2], inputs()["q"], state).reports
    assert not report_frame(plan.sessions[2], [dict(row, SECUCODE="9")], state).reports
    book.advance(report_frame(plan.sessions[1], [row], state))
    assert not book.claim() and book.snapshot()["used"] == 2
    arrival = report_frame(plan.sessions[2], [row], state)
    with pytest.raises(ValueError):
        ReportFrame(day=plan.sessions[1], closes={}, reports=arrival.reports)
    book.advance(arrival)
    book = Supervisor(path, plan)
    book.advance(arrival)
    token, packet = book.claim()
    assert packet["previous"]["question"] == "年报" and packet["triggers"] == ["next_report"]
    assert packet["latest"] == "report/0/2025-12-31" and book.start(token)
    assert book.finish(token, EarningsReview(reason="复核", question="下一期", risk="低基数",
                                             evidence=[packet["latest"]], follow_up="next_report"))
    book.advance(ReportFrame(day=plan.sessions[3], closes={}, reports=arrival.reports))
    assert not book.claim() and book.snapshot()["used"] == 3
    book.seal()
    topic = book.snapshot()["topics"]["new/0"]
    assert topic["status"] == "expired" and "waiting_for" not in topic


def test_revoke_while_waiting(tmp_path):
    path = tmp_path/"stop.db"
    book = Supervisor(path, waiting(path))
    book.control(revoke=True)
    assert not book.claim() and "waiting_for" not in book.snapshot()["topics"]["new/0"]
