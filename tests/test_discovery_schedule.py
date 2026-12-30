from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import json
from types import SimpleNamespace

import pytest

from trade_compass_agent.config import AppConfig, LLMConfig
from trade_compass_agent.evaluation.discovery_schedule import Conclusion, Disclosure, Frame, Plan, Supervisor, WindowReview
from trade_compass_agent.llm.providers import ChatCompletion, LLMExecutionCancelled


DAYS = [date(2025, 1, 1)+timedelta(days=i) for i in range(21)]


def plan(**kw):
    return Plan.model_validate(dict(
        sessions=DAYS, total=4, daily=1, exploration=1, topics={
            "relative": dict(question="relative", subject="A", reserve=2,
                             window=dict(width=5, segments=4, minimum=3, benchmarks=["B", "C"])),
            "results": dict(question="profit", subject="D", reserve=1, due=[2])}) | kw)


def doc(key="n", name="D", text="growth", **kw):
    return Disclosure(id=key, subject=name, available=DAYS[2], text=text, **kw)


def frame(i, *docs, price=None):
    return Frame(day=DAYS[i], closes={"A": price or 100+i, "B": 90, "C": 80}, filings=docs)


def answer(key):
    return Conclusion(question="q", reason="r", risk="risk", follow_up="close", evidence=[key])


def opened(tmp_path, **kwargs):
    book = Supervisor(tmp_path/"db", plan(), **kwargs)
    for i in range(3):
        book.advance(frame(i, *([doc()] if i == 2 else [])))
    return book


@pytest.mark.parametrize("negative,expected", [(False, [2, 9, 15, 20]), (True, [2, 9, 15])])
def test_two_windows_with_reserved_discovery(tmp_path, negative, expected):
    calls = []
    config = AppConfig(llm=LLMConfig(provider="codex", model="test"),
                       data_dir=tmp_path/"data", memory_dir=tmp_path/"memory")

    def complete(messages, *, tools):
        packet = json.loads(messages[1].content)
        assert not tools
        calls.append(packet)
        if packet["window"]:
            reply = WindowReview(question="q", reason="r", risk="risk", observed=len(packet["segments"]),
                                 wins=sum(x["won"] for x in packet["segments"])).model_dump_json()
        else:
            reply = answer(packet["latest"]).model_dump_json()
        return ChatCompletion(content=reply,
                              provider="codex", model="test")

    for i in range(21):
        book = Supervisor(tmp_path/"db", plan())
        docs = {2: [doc()], 9: [doc("new", "E")]}
        book.advance(frame(i, *docs.get(i, []), price=110-i if negative and i in (10, 15) else None))
        status = book.tick(config, factory=lambda _: SimpleNamespace(complete=complete))
        assert status == ("reviewed" if i in expected else "idle")
        if i == 9:
            assert book.snapshot()["topics"]["relative"]["reserve"] == 2
    book.seal()
    s = book.snapshot()
    assert s["used"] == len(calls) == len(expected)
    assert calls[0]["triggers"] == ["calendar", "disclosure"]
    assert calls[1]["subject"] == "E"
    assert calls[2]["verdict"] == ("refuted" if negative else "provisional")
    assert s["topics"]["relative"]["status"] == "closed" and book.claim() is None
    assert len(s["topics"]["relative"]["segments"]) == (3 if negative else 4)
    if not negative:
        assert calls[-1]["previous"]["follow_up"] == "window_end"
        assert calls[-1]["previous"]["evidence"] == ["segments/0", "segments/1", "segments/2"]
        assert s["topics"]["relative"]["previous"]["follow_up"] == "close"
        assert calls[-1]["verdict"] == "threshold_met" and calls[-1]["previous"]["reason"] == "r"


def test_correction_and_competition(tmp_path):
    book = opened(tmp_path)
    with ThreadPoolExecutor(max_workers=5) as pool:
        claims = list(pool.map(lambda _: Supervisor(tmp_path/"db", plan()).claim(), range(5)))
    [(token, _)] = [item for item in claims if item]
    book.publish(doc("copy", text="g rowth"))
    assert book.active(token)
    book.publish(doc("fix", text="changed", supersedes="n"))
    assert not book.start(token)
    token, packet = book.claim()
    assert packet["latest"] == "fix" and list(packet["disclosures"]) == ["fix"]
    assert book.start(token)
    book.publish(doc("fix2", text="changed again", supersedes="fix"))
    assert not book.finish(token, answer("fix"))
    assert book.claim() is None
    s = book.snapshot()
    assert s["used"] == 1 and s["topics"]["results"]["documents"] == ["fix2"]
    assert "repost" in [r["action"] for r in s["events"]]


def test_control_cooldown_expiry_and_restart(tmp_path):
    now = [100]
    def clock():
        return now[0]

    book = opened(tmp_path, clock=clock)
    token, _ = book.claim()
    book.control(foreground=True)
    assert not book.start(token)
    assert all(book.claim() is None for _ in range(5))
    book.control(foreground=False, retry_at=180)
    book = Supervisor(tmp_path/"db", plan(), clock)
    assert book.claim() is None
    now[0] = 181
    old, _ = book.claim()
    now[0] += 121
    token, _ = book.claim()
    assert token != old and not book.start(old) and book.start(token)
    now[0] += 121
    assert not book.finish(token, answer("n"))
    assert book.snapshot()["topics"]["results"]["status"] == "uncertain"
    assert book.claim() is None


def test_revoke_and_pause(tmp_path):
    book = opened(tmp_path)
    book.control(paused=True)
    assert Supervisor(tmp_path/"db", plan()).claim() is None
    book.control(paused=False)
    token, _ = book.claim()
    assert book.start(token)
    book.control(revoke=True)
    assert not book.finish(token, answer("n"))
    book.control(paused=False)
    assert book.snapshot()["used"] == 1 and not book.claim()
    with pytest.raises(ValueError):
        book.advance(frame(3))


def test_uncovered_candidate_does_not_borrow(tmp_path):
    book = Supervisor(tmp_path/"db", plan(total=3, exploration=0))
    for i in range(10):
        book.advance(frame(i))
    book.publish(doc("new", "E"))
    assert book.claim() is None
    s = book.snapshot()
    assert s["topics"]["relative"]["reserve"] == 2 and s["events"][-1]["action"] == "no_budget"
    assert any(e["action"] == "missing_filing" for e in s["events"])


def test_replay_guards_and_missing_boundary(tmp_path):
    with pytest.raises(ValueError):
        plan(total=2)
    with pytest.raises(ValueError):
        frame(0, doc())
    book = opened(tmp_path)
    with pytest.raises(ValueError):
        book.advance(frame(2, price=88))
    with pytest.raises(ValueError):
        Supervisor(tmp_path/"db", plan(daily=2))
    for i in range(3, 6):
        book.advance(Frame(day=DAYS[i], closes={}))
    assert book.snapshot()["topics"]["relative"]["status"] == "evidence_gap"


@pytest.mark.parametrize("mode", ["timeout", "incomplete", "bad_reference", "interrupted"])
def test_worker_never_auto_retries(tmp_path, mode):
    config = AppConfig(llm=LLMConfig(provider="codex", model="test"),
                       data_dir=tmp_path/"data", memory_dir=tmp_path/"memory")
    book = opened(tmp_path)

    def complete(messages, *, tools):
        if mode == "timeout":
            raise TimeoutError
        if mode == "interrupted":
            Supervisor(tmp_path/"db", plan()).control(foreground=True)
        return ChatCompletion(content="{}" if mode == "incomplete" else answer("x").model_dump_json(),
                              provider="codex", model="test")
    if mode == "interrupted":
        with pytest.raises(LLMExecutionCancelled):
            book.tick(config, factory=lambda _: SimpleNamespace(complete=complete))
    else:
        assert book.tick(config, factory=lambda _: SimpleNamespace(complete=complete)) != "reviewed"
    book.control(foreground=False)
    status = dict(timeout="execution_failed", incomplete="incomplete", bad_reference="invalid_reference",
                  interrupted="uncertain")
    assert book.snapshot()["topics"]["results"]["status"] == status[mode]
    assert not book.claim()


def test_supervisor_foreground_and_shutdown(tmp_path):
    from threading import Event

    book = opened(tmp_path)
    sup = SimpleNamespace(stop_event=Event(), active={"user": object()}, model_probe=None)
    book.observe_supervisor(sup)
    assert not book.claim()
    sup.active.clear()
    sup.model_probe = object()
    book.observe_supervisor(sup)
    assert not book.claim()
    sup.model_probe = None
    book.observe_supervisor(sup)
    token, _ = book.claim()
    sup.stop_event.set()
    book.observe_supervisor(sup)
    assert not book.start(token) and Supervisor(tmp_path/"db", plan()).snapshot()["paused"]


def test_free_reserve_reallocated_after_early_close(tmp_path):
    book = Supervisor(tmp_path/"db", plan(total=3, exploration=0))
    for i in range(16):
        book.advance(frame(i, *([doc("new", "E")] if i == 9 else []),
                           price=110-i if i in (10, 15) else None))
    token, packet = book.claim()
    assert packet["verdict"] == "refuted" and book.start(token)
    assert book.finish(token, WindowReview(question="q", reason="r", risk="risk", observed=3, wins=1))
    assert book.snapshot()["free"] == 1
    assert not book.claim()
    book.advance(frame(16))
    token, packet = book.claim()
    assert packet["subject"] == "E" and book.start(token)
    assert book.snapshot()["free"] == 0


def test_paused_window_expires_without_revival(tmp_path):
    book = opened(tmp_path)
    book.control(paused=True)
    for i in range(3, 21):
        book.advance(frame(i))
    book.seal()
    book.control(paused=False)
    assert book.claim() is None
    assert book.snapshot()["topics"]["results"]["status"] == "expired"
    assert book.snapshot()["used"] == 0


def test_incorrect_counts_cannot_be_committed(tmp_path):
    book = Supervisor(tmp_path/"db", plan())
    for i in range(16):
        book.advance(frame(i))
    token, _ = book.claim()
    assert book.start(token)
    assert not book.finish(token, WindowReview(question="q", reason="r", risk="risk", observed=3, wins=2))
    assert book.snapshot()["topics"]["relative"]["status"] == "inconsistent_window"
