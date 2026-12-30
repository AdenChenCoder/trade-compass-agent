"""Progress is measured against the evidence, independently of model wording."""
import json

import pytest

from trade_compass_agent.evaluation import discovery_schedule as sc
from trade_compass_agent.evaluation import discovery_shadow as shadow
from trade_compass_agent.evaluation.discovery_contrast import Contrast, calculate
from trade_compass_agent.evaluation.discovery_market import expand


def test_rank_recompute_ties_missing_and_exception():
    rows = {str(i): [i, -i if i%3 else i, 10, 2, 5, i-6, int(i in (0, 7))] for i in range(10)}
    rows["1"][2] = -1
    rows["2"][5] = None
    test = Contrast(group="prior", bins=4, match={"profit": "positive"}, where={"notices": "zero"})
    result = calculate(rows, test)
    assert result["eligible"] == 8
    assert [g["all"]["falling"] for g in result["groups"]] == [2, 1, 1, 1]
    assert result["groups"][0]["unknown_match"] == 1
    assert result["groups"][3]["codes"] == ["8", "9"]
    ties = calculate(rows, test.model_copy(update={"group": "pe"}))
    assert ties["unranked"]["all"]["n"] == 1
    assert [g["all"]["n"] for g in ties["groups"]] == [7, 0, 0, 0]
    assert calculate(dict(reversed(list(rows.items()))), test) == result


def start(book):
    token, packet = book.claim()
    assert book.start(token)
    json.dumps(packet, allow_nan=False)
    return token, packet


def make_book(path):
    plan = sc.ProgressPlan(sessions=["2026-01-06", "2026-01-07"], topics={}, batch_seconds=120)
    book = sc.Supervisor(path/"book", plan)

    def sample(day):
        rows = {}
        for i in range(48):
            code = f"{i:06}.SZ"
            rows[code] = dict(BOARD_NAME=f"group{i//6}", CHANGE_RATE=i%6+int(day[-1]),
                              CLOSE_PRICE=10, PE_TTM=i+1, PB_MRQ=2, SECUCODE=code)
        data = dict(day=day, period="2025-09-30", captured=day, market=rows, finance={}, notices={})
        (path/(day+".json")).write_text(json.dumps(dict(data=data)))
        return data

    a, b = sample("2026-01-05"), sample("2026-01-06")
    book.advance(shadow.observation(a, b, book.snapshot(), online=True, adaptive=True, wide=True))
    token, packet = start(book)
    spec = dict(group="prior", bins=2, match={"today": "positive"})
    answer = sc.FirstDirection(reason="检验", selection=dict(subject="group0", question="持续吗", test=spec))
    assert book.finish(token, answer, expansion=expand(path, packet, "group0", book.snapshot()))
    return book


def test_keep_progressing_then_choose_member(tmp_path):
    book = make_book(tmp_path)
    for i in range(1, 8):
        token, packet = start(book)
        assert packet["calculations"][0]["eligible"] == 6
        assert len(packet["rotation"]["options"]) == 8-i
        board = f"group{i}"
        answer = sc.MemberStudy(reason="没有分化", selection=None, redirect=dict(
            subject=board, reason="不同样本", question="扩散吗", test=dict(group="pe", bins=2, match={"pb": "positive"})))
        data = expand(tmp_path, packet, board, book.snapshot())
        assert book.finish(token, answer, expansion=data)
        book = sc.Supervisor(tmp_path/"book", book.plan)
    token, packet = start(book)
    assert not packet["rotation"]["options"]
    assert book.finish(token, sc.MemberStudy(reason="另查个体", selection=dict(subject="000042.SZ", question="为何")))
    token, packet = start(book)
    assert packet["direction"]["contrasts"][0]["in_matched_set"]
    assert book.finish(token, sc.CompanyStudy(action="close", method="risk", signal="none", attention="silent",
                       reason="无增量", alternative="偶然", question="为何", why_now="结束", falsifier="反弹",
                       evidence=[packet["latest"]]))
    assert book.snapshot()["used"] == 10 and book.snapshot()["free"] is None and not book.claim()


@pytest.mark.parametrize("empty", [True, False])
def test_same_partition_or_empty_stops_without_retry(tmp_path, empty):
    book = make_book(tmp_path)
    token, packet = start(book)
    spec = dict(group="today", bins=2, match={"prior": "positive"}, where={"notices": "positive"} if empty else {})
    answer = sc.MemberStudy(reason="换说法", selection=None, probe=dict(question="改问法", falsifier="分化", test=spec))
    assert book.finish(token, answer)
    book = sc.Supervisor(tmp_path/"book", book.plan)
    assert not book.claim()
    assert book.snapshot()["events"][-1]["action"] == ("empty_sample" if empty else "repeated_partition")
    assert book.snapshot()["reserved"] == 0


def test_negative_result_is_progress_and_survives_yield(tmp_path):
    book = make_book(tmp_path)
    token, _ = start(book)
    answer = sc.MemberStudy(reason="验证反向", selection=None, probe=dict(question="是否下跌", falsifier="无人下跌",
                            test=dict(group="prior", bins=2, match={"today": "negative"})))
    assert book.finish(token, answer)
    book.control(foreground=True)
    assert not book.claim()
    book = sc.Supervisor(tmp_path/"book", book.plan)
    book.control(foreground=False)
    token, packet = start(book)
    assert len(packet["calculations"]) == 2
    assert all(g["matched"]["n"] == 0 for g in packet["calculations"][-1]["groups"])
    assert book.finish(token, sc.MemberStudy(reason="有效反证，停止", selection=None))
    assert not book.claim()


def test_progress_cannot_silently_replace_a_capped_plan(tmp_path):
    book = make_book(tmp_path)
    with pytest.raises(ValueError):
        sc.ProgressPlan(**book.plan.model_dump(), unexpected=True)
    with pytest.raises(ValueError, match="plan mismatch"):
        sc.Supervisor(tmp_path/"book", sc.RotationPlan(sessions=book.plan.sessions, topics={}, total=6,
                      daily=6, tool_daily=4, tool_total=4, exploration=1, batch_seconds=120))
