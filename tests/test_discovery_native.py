"""Consumer checks for isolated, public-only native research."""
import json
import sys
from types import SimpleNamespace

import pytest

from test_discovery_worker import setup, public_feed
from trade_compass_agent.bots import discovery as worker
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.evaluation import discovery_native as native
from trade_compass_agent.llm.providers import ChatCompletion


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS sandbox")
def test_workspace_denies_host_access(tmp_path):
    secret = tmp_path/"outside"
    secret.write_text("private")
    source = f"""
import os
for op in (lambda:open({str(secret)!r}),lambda:open("x","w"),lambda:os.fork()):
    try:op()
    except PermissionError:print("denied")
"""
    result = native.compute(tmp_path, source, {})
    assert result["output"] == "denied\n"*3
    assert native.compute(tmp_path, "print(1/0)", {})["status"] == "execution_failed"
    assert native.compute(tmp_path, "print('a'*70000)", {})["status"] == "truncated"


@pytest.mark.parametrize("mode", ["read", "python", "empty", "incomplete"])
def test_native_worker_and_restart(tmp_path, monkeypatch, mode):
    service, config, args = setup(tmp_path)
    args.native_research = True
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    calls = []

    def run(messages, *, tools, execute_tool, max_calls, timeout):
        assert max_calls is None and timeout is None
        calls.append(1)
        def use(name, **arguments):
            return json.loads(execute_tool(SimpleNamespace(name=name, arguments=json.dumps(arguments))))
        if mode == "python" and sys.platform == "darwin":
            use("run_python", code="print(1/0)")
            use("run_python", code="print(len(data))")
            use("run_python", code="print(len(data))")
        elif mode != "empty":
            use("read_snapshot", key="*")
        return ChatCompletion(provider="codex", model="test", content="研究结果",
                              incomplete_reason="interrupted" if mode == "incomplete" else "")

    original = worker.BotDiscovery
    class FakeLane(original):
        def __init__(self, *args):
            super().__init__(*args, factory=lambda _: SimpleNamespace(run_agent=run))
    monkeypatch.setattr(worker, "BotDiscovery", FakeLane)
    result = worker.run(service, config, args)
    assert calls == [1]
    assert result["status"] == ("incomplete" if mode in ("empty", "incomplete") else "stopped"), result
    report, = result["native_reports"]
    assert report["verification"] == "not_reviewed" and report["report"] == "研究结果"
    if mode == "python" and sys.platform == "darwin":
        failed, good = report["actions"]
        assert failed["status"] == "execution_failed" and good["output"] == "6\n"
    restart = BotService(config.data_dir, config.memory_dir)
    assert worker.run(restart, config, args) == result and len(calls) == 1
    assert not restart.snapshot(args.bot_id, config=config)["messages"]
    args.native_research = False
    with pytest.raises(ValueError):
        worker.run(restart, config, args)


def test_private_or_publication_refused(tmp_path):
    service, config, args = setup(tmp_path)
    args.native_research = True
    args.research_account = "private"
    with pytest.raises(ValueError):
        worker.run(service, config, args)
    assert worker.history(service, args.bot_id) == {"status": "not_started"}


def test_cancel_workspace_during_execution(tmp_path, monkeypatch):
    if sys.platform != "darwin":
        pytest.skip("macOS sandbox")
    def stop():
        raise RuntimeError("cancelled")
    monkeypatch.setattr(native, "check_execution_active", stop)
    with pytest.raises(RuntimeError, match="cancelled"):
        native.compute(tmp_path, "while True: pass", {})
    assert not list(tmp_path.iterdir())


def test_revoke_during_native_turn(tmp_path, monkeypatch):
    service, config, args = setup(tmp_path)
    args.native_research = True
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    original = worker.BotDiscovery
    class FakeLane(original):
        def __init__(self, *args):
            super().__init__(*args, factory=lambda _: self)

        def run_agent(self, messages, *, tools, execute_tool, max_calls, timeout):
            execute_tool(SimpleNamespace(name="read_snapshot", arguments='{"key":"*"}'))
            self.revoke()
            return ChatCompletion(provider="codex", model="test", content="stale")
    monkeypatch.setattr(worker, "BotDiscovery", FakeLane)
    result = worker.run(service, config, args)
    assert result["status"] == "revoked" and not result["native_reports"]


def test_resume_committed_native_evidence(tmp_path, monkeypatch):
    from trade_compass_agent.evaluation import discovery_sources as sources
    svc, cfg, args = setup(tmp_path)
    args.native_research = True
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    observed = []
    def fetch(code, day, tool, view, **kw):
        observed.append(code)
        return dict(status="observed", result={"value": 29})
    monkeypatch.setattr(sources.online, "fetch", fetch)
    def run(messages, *, tools, execute_tool, **kw):
        def ask(name, **params):
            return json.loads(execute_tool(SimpleNamespace(name=name, arguments=json.dumps(params))))
        assert "search_public_web" not in str(tools)
        assert "price_path" in ask("research_data", key="catalog")
        result = ask("research_data", key="000001.SZ/valuation")
        if len(observed) == 1 and result["status"] == "observed":
            raise RuntimeError("simulated interruption")
        assert result["status"] == "duplicate"
        row = ask("recall_action", index="0")
        assert row["result"]["value"] == 29
        if sys.platform == "darwin":
            assert ask("run_python", code="print(evidence['000001.SZ/valuation']['result']['value'])")["output"] == "29\n"
        return ChatCompletion(provider="codex", model="test", content="复核完成")
    original = worker.BotDiscovery
    class FakeLane(original):
        def __init__(self, *args):
            super().__init__(*args, factory=lambda _: SimpleNamespace(run_agent=run))
    monkeypatch.setattr(worker, "BotDiscovery", FakeLane)
    report = worker.run(svc, cfg, args)
    assert report["native_progress"]["interrupted"] and report["native_progress"]["actions"] == 1
    restart = BotService(cfg.data_dir, cfg.memory_dir)
    assert worker.run(restart, cfg, args) == report
    args.resume_native = True
    done = worker.run(restart, cfg, args)
    assert done["status"] == "stopped" and done["calls"] == 2 and observed == ["000001.SZ"]
    assert "native_progress" not in done
    assert done["native_reports"][0]["report"] == "复核完成"
    with pytest.raises(ValueError):
        worker.run(restart, cfg, args)


def test_online_boundaries(tmp_path, monkeypatch):
    from trade_compass_agent.evaluation import discovery_sources as sources
    svc, cfg, args = setup(tmp_path)
    args.native_research = args.native_web = True
    with pytest.raises(ValueError, match="历史"):
        worker.run(svc, cfg, args)
    assert sources.web("read_public_page", "https://example.org", [], tmp_path)["status"] == "unavailable"
    monkeypatch.setattr(sources.online, "fetch", lambda *a, **kw: pytest.fail("outside verified evidence"))
    code = "123456.SZ"
    data = {code: dict(today={}, financials=None, notices=[])}
    for query in ["000000.SZ/financials", code+"/pdf/AN123456789012345678", code+"/unknown"]:
        assert sources.fetch(query, data, "2026-01-06", [])["status"] == "unavailable"


def test_keyed_snapshot_adapts_to_issuer_tools(monkeypatch):
    from trade_compass_agent.evaluation import discovery_sources as sources
    code = "000001.SZ"
    row = dict(today=dict(TRADE_DATE="2026-01-06"), notices=[],
               financials=dict(REPORTDATE="2025-09-30", SJLTZ=1))
    def take(subject, day, tool, view, **kw):
        assert view["本日"]["SECUCODE"] == view["财务"]["SECUCODE"] == code == subject
        return dict(status="observed")
    monkeypatch.setattr(sources.online, "fetch", take)
    key = code+"/price_path"
    assert sources.fetch(key, {code:row}, "2026-01-06", [])["status"] == "observed"
    assert "SECUCODE" not in row["today"]
    row["financials"]["SECUCODE"] = "000002.SZ"
    with pytest.raises(ValueError):
        sources.fetch(key, {code:row}, "2026-01-06", [])


def test_web_search_links_and_failure_status(tmp_path, monkeypatch):
    from trade_compass_agent.evaluation import discovery_sources as sources
    from trade_compass_agent.runtime.tools import fetch_url, search
    monkeypatch.setattr(search, "_web_search_ddg", lambda **kw: json.dumps(
        dict(provider="brave", results=[dict(url="/go/v1/opaque")])))
    receipt = sources.web("search_public_web", "query", [], tmp_path)
    rows = [dict(tool="search_public_web", receipt=receipt)]
    url = receipt["result"]["results"][0]["url"]
    assert url == "https://search.brave.com/go/v1/opaque"
    for content, status in [("(blocked URL: non-public)", "execution_failed"),
                            ("(empty response)", "unavailable"), ("published text", "observed")]:
        monkeypatch.setattr(fetch_url, "fetch_url_content", lambda _: dict(content=content))
        assert sources.web("read_public_page", url, rows, tmp_path)["status"] == status


@pytest.mark.parametrize("fresh", [True, False])
def test_native_prior_report_across_windows(tmp_path, monkeypatch, fresh):
    from datetime import date

    service, config, args = setup(tmp_path)
    args.native_research = True
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    calls = []

    def run(messages, *, tools, execute_tool, **kw):
        def read(name, key):
            return json.loads(execute_tool(SimpleNamespace(name=name, arguments=json.dumps(dict(key=key)))))
        available = {t["function"]["name"] for t in tools}
        assert ("read_history" in available) == bool(calls)
        if calls:
            prior = read("read_history", calls[-1])
            assert prior["status"] == "historical" and prior["result"]["report"] == "上次的研究"
            assert read("read_history", calls[0]+"/0")["result"]["action"]["tool"] == "read_snapshot"
            assert read("read_history", str(args.as_of))["status"] == "unavailable"
            assert "上次的研究" in messages[0].content
        if fresh or not calls:
            assert read("read_snapshot", "*")["status"] == "observed"
        calls.append(str(args.as_of))
        return ChatCompletion(provider="codex", model="test", content="上次的研究")

    class FakeLane(worker.BotDiscovery):
        def __init__(self, *args):
            super().__init__(*args, factory=lambda _: SimpleNamespace(run_agent=run))

    monkeypatch.setattr(worker, "BotDiscovery", FakeLane)
    first = worker.run(service, config, args)
    args.as_of = args.end
    second = worker.run(BotService(config.data_dir, config.memory_dir), config, args)
    last = second["native_reports"][-1]
    assert last["prior_day"] == calls[0] and last["consulted_days"] == calls[:1]
    assert first["native_reports"] == second["native_reports"][:1]
    if not fresh:
        assert second["status"] == "incomplete" and last["failure"] == "no_evidence"
        return
    args.as_of = args.end = date(2026, 1, 8)
    args.extend_window = True
    args.native_research = False
    with pytest.raises(ValueError, match="不能切换"):
        worker.run(service, config, args)
    assert worker.history(service, args.bot_id) == second
    args.native_research = True
    third = worker.run(service, config, args)
    assert third["status"] == "stopped" and third["native_reports"][-1]["consulted_days"] == calls[:2]
    assert worker.run(service, config, args) == third and len(calls) == 3
    from trade_compass_agent.bots import discovery_review as reviews
    study = first["native_reviews"][0]["id"]
    assert third["native_reviews"][-1]["id"] == study
    vote = reviews.Feedback(study_id=study, reaction="useful", expected_revision=0, request_id="owner-reaction")
    assert reviews.react(service, args.bot_id, vote) == reviews.react(service, args.bot_id, vote)
    after = worker.history(BotService(config.data_dir, config.memory_dir), args.bot_id)
    assert after["native_reviews"][-1]["feedback"]["reaction"] == "useful"
    assert after["native_reports"] == third["native_reports"]
    reviews.react(service, args.bot_id, vote.model_copy(update=dict(
        reaction="clear", expected_revision=1, request_id="owner-clear")))
    assert worker.history(service, args.bot_id)["native_reviews"][-1]["feedback"]["revision"] == 2


def test_history_does_not_leak_live_future_or_failed_research():
    def event(day, **kw):
        return dict(action="native_report", result=dict(day=day, **dict({"failure": None}, **kw)))
    state = dict(events=[event("2026-01-03"), event("2026-01-04", live_web=True),
                         event("2026-01-05", failure="incomplete"), event("2026-01-07")])
    packet = dict(day="2026-01-06", sources_enabled=True)
    assert list(native._history(state, packet)) == ["2026-01-03"]
    assert not native._history(state, dict(packet, sources_enabled=False))
    assert len(native._history(state, dict(packet, live_web=True))) == 2


def test_direct_search_order_is_scoped(tmp_path, monkeypatch):
    import ddgs.engines
    from ddgs.ddgs import DDGS
    from trade_compass_agent.evaluation.discovery_sources import web
    from trade_compass_agent.runtime.tools.search import _web_search_ddg

    monkeypatch.setattr(ddgs.engines, "ENGINES", {"text": {"brave": object(), "yahoo": object()}})
    monkeypatch.setattr(DDGS, "text", lambda *a, **kw: [{"href": "https://example.org/source"}])
    assert web("search_public_web", "q", [], tmp_path)["result"]["provider"] == "yahoo"
    assert json.loads(_web_search_ddg(query="q", limit=1, data_dir=tmp_path))["provider"] == "brave"


def test_native_watch_restores_across_period_change(tmp_path, monkeypatch):
    from datetime import date

    svc, cfg, args = setup(tmp_path)
    args.start, args.end = date(2026, 3, 30), date(2026, 3, 31)
    args.period = date(2025, 12, 31)
    args.native_research = args.continuous = args.watch = True
    args.as_of = None
    days = []

    def run(messages, *, tools, execute_tool, **kw):
        call = SimpleNamespace(name="read_snapshot", arguments=json.dumps(dict(key="*")))
        day = json.loads(execute_tool(call))["rows"]["000000.SZ"]["today"]["TRADE_DATE"]
        if days:
            assert days[-1] in messages[0].content
        days.append(day)
        return ChatCompletion(provider="codex", model="test", content=f"当日观察 {day}")

    class Lane(worker.BotDiscovery):
        def __init__(self, *params):
            super().__init__(*params, factory=lambda _: SimpleNamespace(run_agent=run))

    class Idle(Exception):
        pass

    monkeypatch.setattr(worker, "BotDiscovery", Lane)
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    monkeypatch.setattr(worker.shadow, "_report", lambda *a: {"x": dict(NOTICE_DATE="2026-04-02", UPDATE_DATE="2026-04-02")})
    monkeypatch.setattr(worker, "time", SimpleNamespace(sleep=lambda _: (_ for _ in ()).throw(Idle())))
    for d in [args.start, args.end, date(2026, 4, 1), date(2026, 4, 2), date(2026, 4, 2)]:
        monkeypatch.setattr(worker, "datetime", SimpleNamespace(now=lambda zone: worker.shadow.datetime(
            d.year, d.month, d.day, 20, tzinfo=zone)))
        with pytest.raises(Idle):
            worker.run(BotService(cfg.data_dir, cfg.memory_dir), cfg, args)
    assert days == ["2026-03-30", "2026-03-31", "2026-04-01", "2026-04-02"]
    root = cfg.data_dir / "discovery" / args.bot_id
    assert [json.loads((root / f"{day}.json").read_text())["data"]["period"] for day in days] == [
        "2025-12-31", "2025-12-31", "2025-12-31", "2026-03-31"]
    assert [r["day"] for r in worker.history(svc, args.bot_id)["native_reviews"]] == days[::-1]


@pytest.mark.parametrize("parent", [True, False])
def test_native_progress_has_no_turn_cap_and_respects_parent(tmp_path, monkeypatch, parent):
    from datetime import datetime, timezone, timedelta
    from trade_compass_agent.llm.providers import _remaining_request_time
    from trade_compass_agent.runtime.turn_health import current_turn_health

    service, config, args = setup(tmp_path)
    args.native_research = True
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    deadline = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat() if parent else None
    claim = service.claim
    active = {}

    def reserve(*a, **kw):
        result = claim(*a, parent_deadline=deadline, **kw)
        assert result["deadline"] == deadline
        active.update(result)
        return result

    class Lane(worker.BotDiscovery):
        def __init__(self, *params):
            super().__init__(*params, factory=lambda _: self)

        def run_agent(self, messages, *, execute_tool, max_calls, timeout, **kw):
            assert max_calls is timeout is None
            remaining = _remaining_request_time()
            assert remaining > 900 if parent else remaining is None
            assert current_turn_health() is not None
            with service.connect(write=True) as db:
                db.execute("UPDATE bot_discovery_books SET data=json_set(data,'$.lease.until',?) WHERE bot_id=?",
                           (datetime.now(timezone.utc).timestamp()+5, args.bot_id))
            assert service.heartbeat(active)
            assert self.snapshot()["lease"]["until"] > datetime.now(timezone.utc).timestamp()+20
            for i in range(32):
                key = f"{i:06}.SZ" if i < 6 else f"unknown-{i}"
                execute_tool(SimpleNamespace(name="read_snapshot", arguments=json.dumps(dict(key=key))))
            return ChatCompletion(provider="codex", model="test", content="自主完成")

    monkeypatch.setattr(service, "claim", reserve)
    monkeypatch.setattr(worker, "BotDiscovery", Lane)
    result = worker.run(service, config, args)
    assert result["status"] == "stopped" and len(result["native_reports"][0]["actions"]) == 32
    assert not service.heartbeat(active)


def test_native_lease_can_renew_past_900_seconds_but_not_after_expiry(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    import time

    from trade_compass_agent.bots import store
    from trade_compass_agent.evaluation import discovery_bot

    service, config, args = setup(tmp_path)
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    lane = worker.BotDiscovery(service, args.bot_id, worker.window(args.start, args.end, args.period))
    lane.native_research = True
    worker.shadow.advance_shadow(lane, worker.prev_trading_day(args.start), args.period, args.start,
                                 online=True, adaptive=True)
    claim = service.claim("work", config=config, discovery=lane)
    assert claim["deadline"] is None
    elapsed = 0

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(seconds=elapsed)

    monkeypatch.setattr(store, "datetime", Clock)
    monkeypatch.setattr(discovery_bot, "time", SimpleNamespace(time=lambda: time.time() + elapsed))
    for elapsed in range(10, 951, 10):
        assert service.heartbeat(claim)
    assert service.valid(claim)
    elapsed += 31
    assert not service.heartbeat(claim)
    with pytest.raises(RuntimeError, match="grant changed"):
        lane._save_native(claim, "late", [])
    assert not lane.snapshot().get("native_checkpoint")


@pytest.mark.parametrize("mode", ["reuse", "history_only", "refresh", "changed"])
def test_native_workspace_keeps_origin_and_reruns_on_current_data(tmp_path, monkeypatch, mode):
    from trade_compass_agent.bots.discovery_review import inbox
    from trade_compass_agent.evaluation import discovery_sources as sources

    service, config, args = setup(tmp_path)
    args.native_research = True
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    article = "000000.SZ/pdf/AN202601051234567890"
    first = str(args.start)
    requests = []
    code = "print(data['000000.SZ']['today']['TRADE_DATE'])"

    def fetch(key, data, day, records):
        assert key == article
        requests.append(day)
        archive = [dict(first=2, last=2, text="旧正文")]
        version = "f" if mode == "changed" and day != first else "a"
        body = dict(excerpt="原文", sections=1, sha256=version * 64, section_hash=native._hash(archive),
                    limitations=[], page_count=2)
        return dict(status="observed", subject="000000.SZ", as_of=day, tool=key.split("/", 1)[1],
                    digest=native._hash(body), result=body, archive=archive)

    monkeypatch.setattr(sources, "fetch", fetch)

    class Lane(worker.BotDiscovery):
        def __init__(self, *params):
            super().__init__(*params, factory=lambda _: self)

        def run_agent(self, messages, *, execute_tool, **kw):
            def use(name, **params):
                call = SimpleNamespace(name=name, arguments=json.dumps(params))
                return json.loads(execute_tool(call))
            if str(args.as_of) == first:
                use("research_data", key=article)
                if sys.platform == "darwin":
                    assert first in use("run_python", code=code)["output"]
            else:
                assert use("list_workspace", day="*")["filings"][article] == first+"/0"
                assert use("list_workspace", day=first)["sources"] == {"000000.SZ": "observed"}
                assert "sources" not in use("list_workspace", day=str(args.end))
                assert "历史直接取证" in messages[0].content
                r = use("research_data", key=article)
                assert r["status"] == "historical" and "archive" not in r and r["as_of"] == first
                assert use("research_data", key=article+"/2")["result"]["excerpt"] == "旧正文"
                if mode in ("refresh", "changed"):
                    refreshed = use("research_data", key="fresh/"+article)
                    assert refreshed["same_version"] == (mode == "refresh")
                if mode == "reuse":
                    if sys.platform == "darwin":
                        assert str(args.end) in use("rerun_program", ref=first+"/1")["output"]
                        assert use("run_python", code=code)["status"] == "duplicate"
                        assert use("run_python", code=code+"\n")["same_output_as"] == 2
                    else:
                        use("read_snapshot", key="*")
            return ChatCompletion(provider="codex", model="test", content="本地研究")

    monkeypatch.setattr(worker, "BotDiscovery", Lane)
    worker.run(service, config, args)
    args.as_of = args.end
    view = worker.run(BotService(config.data_dir, config.memory_dir), config, args)
    assert requests == ([first, str(args.end)] if mode in ("refresh", "changed") else [first])
    reviews = inbox(service, args.bot_id)["native_reviews"]
    assert reviews == view["native_reviews"]
    if mode in ("history_only", "refresh"):
        assert view["native_reports"][-1]["failure"] == "no_evidence" and len(reviews) == 1
    else:
        assert view["status"] == "stopped" and len(reviews[0]["reused_filings"]) == 2
        assert reviews[0]["consulted_days"] == [first]
    actions = view["native_reports"][0]["actions"]
    from trade_compass_agent.evaluation.discovery_workspace import Workspace
    space = Workspace({first: view["native_reports"][0]})
    assert space.reuse(article, {}, []) is None
    actions[0]["receipt"]["archive"][0]["text"] = "篡改"
    with pytest.raises(ValueError):
        space.reuse(article, {"000000.SZ": {}}, [])


@pytest.mark.parametrize("parallel,announcement,intervention", [
    (False, False, None), (True, False, None), (False, True, None),
    (True, False, "takeover"), (True, False, "pause"),
])
def test_native_followup_delivery_and_restart(tmp_path, monkeypatch, parallel, announcement, intervention):
    _delivered_history(tmp_path, monkeypatch, parallel, announcement, intervention)


def _delivered_history(tmp_path, monkeypatch, parallel=True, announcement=False, intervention=None):
    from trade_compass_agent.bots import discovery_delivery as delivery
    from trade_compass_agent.evaluation import discovery_sources
    from trade_compass_agent.ops.notifications import JsonNotificationStore

    svc, cfg, args = setup(tmp_path)
    args.native_research = args.local_updates = True
    with pytest.raises(ValueError, match="历史回放"):
        worker.run(svc, cfg, args)
    args.as_of = None
    from dataclasses import replace
    cfg = replace(cfg, notifications=replace(cfg.notifications, enabled=True))
    def feed(day, *params, **kw):
        snap = public_feed(day, *params, **kw)
        if announcement and day == args.end:
            snap["notices"]["AN202601070000000001"] = dict(
                codes=[dict(stock_code="000001")], eiTime=str(day)+" 16:00:00", title="预期调整")
        return snap
    monkeypatch.setattr(worker.shadow, "capture", feed)
    code = "000001.SZ"
    key = code + "/analyst_eps"
    assert "analyst_eps" in discovery_sources.catalog()
    def fetch(query, data, day, records):
        assert query == key
        result = dict(sample=[1 if day == str(args.start) else 2])
        return dict(subject=code, as_of=day, tool="analyst_eps", status="observed", result=result,
                    digest=native._hash(result))

    monkeypatch.setattr(discovery_sources, "fetch", fetch)
    calls = []
    def run(messages, *, tools, execute_tool, **kw):
        def use(name, **arguments):
            return json.loads(execute_tool(SimpleNamespace(name=name, arguments=json.dumps(arguments))))
        first = not calls
        calls.append(1)
        if not first:
            assert ("\"due\": [\"announcement\"]" if announcement else '"due": ["date"]') in messages[0].content
            assert "区分财年" in messages[0].content
            assert '"price_response":' in messages[0].content and '"subject_pct": 1.0' in messages[0].content
        n = dict(subject=code, finding="盈利分歧" if first else "预测修正", method="区分财年",
                 invalidate="预测下修", action="alert" if first else "correct", source=key,
                 parent=None if first else str(args.start), revisit=str(args.end) if first and not announcement else "2026-02-10")
        if parallel:
            n["hypothesis"] = "盈利分歧"
            if first:
                assert use("record_test", plan="比较机构样本")["index"] == 0
                assert use("recall_action", index="0")["plan"] == "比较机构样本"
            else:
                assert use("read_history", key=str(args.start)+"/0")["result"]["action"]["plan"] == "比较机构样本"
                assert use("record_review", note=json.dumps(dict(n, hypothesis="不存在")))["status"] == "invalid"
        assert use("research_data", key=key)["status"] == "observed"
        assert use("record_review", note=json.dumps(dict(n, subject="000002.SZ")))["status"] == "invalid"
        assert any(t["function"]["name"] == "check_followups" for t in tools)
        before = use("check_followups", subject="*")["plan"]
        if first:
            assert before == []
        else:
            assert before[0]["outstanding"] == ["announcement" if announcement else "date"]
            assert not before[0]["staged"]
        assert use("record_review", note=json.dumps(n))["status"] == "staged"
        plan = use("check_followups", subject=code)["plan"]
        assert plan[0]["staged"] and not plan[0]["outstanding"]
        assert plan[0]["revisit"] == n["revisit"]
        assert use("check_followups", subject="*")["plan"] == plan
        if parallel and first:
            other = dict(n, hypothesis="覆盖变化", finding="机构覆盖", revisit="2026-02-11")
            assert use("record_review", note=json.dumps(other))["status"] == "staged"
        return ChatCompletion(provider="codex", model="test", content="报告")

    class Lane(worker.BotDiscovery):
        def __init__(self, *params):
            super().__init__(*params, factory=lambda _: SimpleNamespace(run_agent=run))

    monkeypatch.setattr(worker, "BotDiscovery", Lane)
    if intervention:
        # Simulate process exit after settlement, before writing either message.
        drain = delivery.drain
        monkeypatch.setattr(delivery, "drain", lambda *args, **kwargs: None)
    for day in (args.start, args.end):
        monkeypatch.setattr(worker, "datetime", SimpleNamespace(now=lambda zone: worker.shadow.datetime(
            day.year, day.month, day.day, 20, tzinfo=zone)))
        monkeypatch.setattr(delivery, "_today", lambda: str(day))
        svc = BotService(cfg.data_dir, cfg.memory_dir)
        view = worker.run(svc, cfg, args)
        assert view["status"] == "stopped", view
        if intervention:
            from test_discovery_review import api
            fresh = BotService(cfg.data_dir, cfg.memory_dir)
            client = api(monkeypatch, fresh)
            path = f"/api/bots/{args.bot_id}/discovery"
            first, second = client.get(path).json()["native_reviews"][0]["decisions"]
            assert first["delivery"] == second["delivery"] == "pending"
            for action in ([intervention, "resume"] if intervention == "pause" else [intervention]):
                current = client.get(path).json()["native_reviews"][0]["decisions"][0]
                body = dict(study_id=first["id"], action=action, expected_revision=current["control"]["revision"],
                            request_id="before-delivery-"+action)
                assert client.post(path+"/control", json=body).status_code == 200
            drain(fresh, args.bot_id, notify=True)
            drain(BotService(cfg.data_dir, cfg.memory_dir), args.bot_id, notify=True)
            held, sent = client.get(path).json()["native_reviews"][0]["decisions"]
            assert (held["delivery"], held["delivery_reason"]) == ("withheld", "inactive")
            assert sent["delivery"] == "delivered" and "delivery_reason" not in sent
            message, = fresh.snapshot(args.bot_id, config=cfg)["messages"]
            assert message["message_id"] == "research-" + second["id"]
            assert len(JsonNotificationStore(cfg.data_dir/"notifications.jsonl").events(20)) == 1
            return
        assert view["native_reviews"][0]["decisions"][0]["delivery"] == "delivered"
        delivery.drain(BotService(cfg.data_dir, cfg.memory_dir), args.bot_id, notify=True)
    messages = svc.snapshot(args.bot_id, config=cfg)["messages"]
    assert len(messages) == len(JsonNotificationStore(cfg.data_dir/"notifications.jsonl").events(20)) == 2 + parallel
    if parallel:
        assert messages[0]["message_id"] != messages[1]["message_id"]
        assert messages[-1]["metadata"]["previous_study"] == messages[0]["message_id"].removeprefix("research-")
        assert "机构覆盖" not in messages[-1]["content"]
        assert view["native_reviews"][0]["due_reviews"] == [
            dict(subject=code, hypothesis="盈利分歧", reasons=["date"],
                 price_response=dict(status="observed", start=str(args.start), through=str(args.end),
                                     sessions=1, subject_pct=1., reference_pct=1., difference_pp=0.,
                                     benchmark=None, min_peers=5, original_peers=5))]
    assert "研究更正" in messages[-1]["content"] and "盈利分歧" in messages[-1]["content"]
    assert messages[-1]["metadata"]["discovery_study"] == view["native_reviews"][0]["id"]
    return svc, cfg, args.bot_id


def test_native_repricing_is_not_a_revision_and_missed_trigger_persists():
    from trade_compass_agent.evaluation.discovery_followup import context, decide
    code = "000001.SZ"
    key = code + "/analyst_eps"
    data = {code: dict(today=dict(CLOSE_PRICE=10))}
    n = dict(subject=code, finding="预期", method="核对机构", invalidate="业绩", above=12,
             action="alert", source=key)
    def record(day, multiple, history):
        panel = dict(sample=[[1, 2]], price_to_median_eps=multiple)
        r = dict(subject=code, tool="analyst_eps", as_of=day, status="observed", digest=native._hash(panel), result=panel)
        return decide(json.dumps(n), data, day, history,
                      [dict(tool="research_data", status="observed", key=key, receipt=r)])
    first, second = "2026-01-05", "2026-01-06"
    history = {first: dict(decisions=[record(first, 9, {})["decision"]])}
    n.update(parent=first, finding="改写预期")
    assert record(second, 10, history)["status"] == "unchanged"
    assert not context(history, data, second)[0]["due"]
    data[code]["today"]["CLOSE_PRICE"] = 12
    assert context(history, data, second)[0]["due"] == ["above"]
    history[second] = dict(triggered=[code])
    data[code]["today"]["CLOSE_PRICE"] = 10
    assert context(history, data, "2026-01-07")[0]["due"] == ["unresolved"]


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS sandbox")
@pytest.mark.parametrize("mode", ["correction", "stale", "only_history"])
def test_original_input_method_audit(tmp_path, monkeypatch, mode):
    from datetime import date
    from trade_compass_agent.bots.discovery_review import inbox

    svc, cfg, args = setup(tmp_path)
    args.native_research = True
    start = str(args.start)
    second = str(args.end)
    def feed(day, period, **kwargs):
        rows = public_feed(day, period)
        for x in rows["market"].values():
            x["CLOSE_PRICE"] = day.day
        return rows
    monkeypatch.setattr(worker.shadow, "capture", feed)
    calls = []
    def run(messages, *, execute_tool, **kwargs):
        def use(name, **fields):
            return json.loads(execute_tool(SimpleNamespace(name=name, arguments=json.dumps(fields))))
        if not calls:
            assert use("run_python", code="print(len(data))")["output"] == "6\n"
        elif len(calls) == 1:
            ref = start+"/0"
            assert ref in messages[0].content and "output_lines" in messages[0].content
            assert use("audit_program", ref=second+"/0", code="")["status"] == "unknown_program"
            original = use("audit_program", ref=ref, code="")
            if mode == "stale":
                assert original["status"] == "unavailable"
            else:
                assert original["status"] == "historical" and original["same_output"]
                assert use("record_method", index=original["index"], impact="x", lesson="y")["status"] == "invalid"
                check = use("audit_program", ref=ref, code="print(sum(x['today']['CLOSE_PRICE'] for x in data.values()))")
                assert check["status"] == "historical" and check["output"] == "36\n"
                assert use("recall_action", index=check["index"])["output"] == "36\n"
                assert "revision" not in original
                assert use("rerun_program", ref="audit/"+original["index"])["status"] == "unknown_program"
                if mode == "correction":
                    migrated = use("rerun_program", ref=check["revision"])
                    assert migrated["status"] == "observed" and migrated["output"] == f"{args.end.day * 6}\n"
                    assert migrated["coverage"] == check["coverage"]
                    assert migrated["method_index"] == check["index"]
                registration = dict(index=check["index"], impact="口径不同", lesson="检查单位")
                if mode == "correction":
                    for fields in [dict(criterion="只填判据"), dict(through="2026-01-08"),
                                   dict(criterion="当日复算", through=second),
                                   dict(criterion="不可用", through="2026-02-30")]:
                        assert use("record_method", **registration, **fields)["status"] == "invalid"
                    registration.update(criterion="按同一批报价核对汇总，遗漏任何成员即撤回", through="2026-01-08")
                assert use("record_method", **registration)["status"] == "recorded"
            if mode != "only_history":
                use("read_snapshot", key="*")
        else:
            if len(calls) == 2:
                assert "检查单位" in messages[0].content
                assert '"open_tests": ["2026-01-08"]' in messages[0].content
                plan, = use("read_method", ref=second+"/3")["methods"][0]["plans"]
                assert plan["day"] == second and plan["criterion"].startswith("按同一批报价")
                assert plan["observations"] == 0 and not plan["expired"]
                trial = use("rerun_program", ref=second+"/3")
                assert trial["output"] == "48\n"
                assert trial["matched_baseline"] is None
                claim = dict(index=trial["index"], impact="数值不可比", lesson="改用同口径样本", disposition="suspend")
                assert use("record_method", **claim)["status"] == "invalid"
                assert use("rerun_program", ref=start+"/0")["output"] == "6\n"
                assert use("record_method", **claim)["status"] == "recorded"
            else:
                assert '"state": "suspended"' in messages[0].content
                assert "改用同口径样本" not in messages[0].content
                assert use("read_method", ref=start+"/0")["status"] == "unknown_program"
                detail = use("read_method", ref=second+"/3")["methods"][0]
                assert detail["trials"][0]["lesson"] == "改用同口径样本"
                assert '"open_tests":' not in messages[0].content
                assert detail["plans"][0]["matched_days"] == ["2026-01-08"]
                use("rerun_program", ref=start+"/0")
                retry = use("rerun_program", ref=second+"/3")
                assert retry["matched_baseline"] == 0 and not retry["same_as_baseline"]
                assert use("record_method", index=retry["index"], impact="同口径复核", lesson="重新核对单位",
                           disposition="restore")["status"] == "recorded"
        calls.append(1)
        return ChatCompletion(provider="codex", model="test", content="测试报告")

    class Lane(worker.BotDiscovery):
        def __init__(self, *a):
            super().__init__(*a, factory=lambda _: SimpleNamespace(run_agent=run))
    monkeypatch.setattr(worker, "BotDiscovery", Lane)
    first = worker.run(svc, cfg, args)
    if mode == "stale":
        path = cfg.data_dir/"discovery"/args.bot_id/"2026-01-05.json"
        path.write_text("{}")
    args.as_of = args.end
    view = worker.run(BotService(cfg.data_dir, cfg.memory_dir), cfg, args)
    assert len(calls) == 2, view["status"]
    assert view["native_reports"][0] == first["native_reports"][0]
    old = inbox(svc, args.bot_id)["native_reviews"][-1]
    assert old["id"] == first["native_reviews"][0]["id"]
    if mode != "correction":
        assert not old["method_updates"]
        if mode == "only_history":
            assert view["native_reports"][-1]["failure"] == "no_evidence"
        return
    assert old["method_updates"][0]["impact"] == "口径不同"
    assert old["method_checks"][second+"/3"]["plans"][0]["observations"] == 0
    args.as_of = args.end = date(2026, 1, 8)
    args.extend_window = True
    last = worker.run(BotService(cfg.data_dir, cfg.memory_dir), cfg, args)
    assert len(calls) == 3 and last["status"] == "stopped"
    method = old["method_updates"][0]["program"]
    assert last["native_reviews"][-1]["method_checks"][method]["state"] == "suspended"
    args.as_of = args.end = date(2026, 1, 9)
    after = worker.run(BotService(cfg.data_dir, cfg.memory_dir), cfg, args)
    assert len(calls) == 4 and after["status"] == "stopped"
    assert after["native_reports"][:3] == last["native_reports"]
    assert after["native_reviews"][-1]["method_updates"] == old["method_updates"]
    owner = inbox(BotService(cfg.data_dir, cfg.memory_dir), args.bot_id)["native_reviews"][-1]
    checks = owner["method_checks"][method]
    assert checks == after["native_reviews"][-1]["method_checks"][method]
    assert checks["state"] == "active" and checks["trial_days"] == 2
    assert [v["disposition"] for v in checks["trials"]] == ["suspend", "restore"]
    plan, = checks["plans"]
    assert plan["expired"] and plan["observations"] == 1 and plan["matched_days"] == ["2026-01-08"]
    assert not plan["failed_days"] and plan["through"] == "2026-01-08"
    from trade_compass_agent.evaluation.discovery_workspace import Workspace
    w = Workspace({r["day"]: r for r in after["native_reports"]})
    assert w.method_catalog()[start+"/0"][0]["state"] == "active"
    assert w.method_catalog()[start+"/0"][0]["latest"] == "重新核对单位"


@pytest.mark.parametrize("gap", [None, "suspended", "unconfirmed"])
def test_native_comparison_scope_restart_and_cost(tmp_path, monkeypatch, gap):
    from test_discovery_portfolio import write_ledger
    from trade_compass_agent.evaluation import discovery_sources

    service, config, args = setup(tmp_path)
    args.native_research = args.share_position_symbols = True
    args.research_account = "scope1"
    write_ledger(config.data_dir, "000001")

    def sample(day, *args, **kw):
        frame = public_feed(day, *args, **kw)
        if gap:
            code = "000001.SZ" if gap == "suspended" else "000003.SZ"
            frame["market"][code].update(price_gap=gap, CHANGE_RATE=0)
        return frame

    monkeypatch.setattr(worker.shadow, "capture", sample)

    def fetch(key, data, day, records):
        code, tool = key.split("/")
        value = dict(revenue=100)
        return dict(subject=code, as_of=day, tool=tool, status="observed", result=value, digest=native._hash(value))

    monkeypatch.setattr(discovery_sources, "fetch", fetch)
    calls = []

    def run(messages, *, tools, execute_tool, **kwargs):
        def use(name, **kw):
            return json.loads(execute_tool(SimpleNamespace(name=name, arguments=json.dumps(kw))))
        calls.append(1)
        names = [t["function"]["name"] for t in tools]
        assert "private-account" not in str(messages) and "scope1" not in str(messages)
        use("read_snapshot", key="*")
        if len(calls) == 1:
            assert "000001.SZ" in messages[0].content
            pair = dict(benchmark="000001.SZ", candidate="000003.SZ", mechanism="同一驱动", judgment="敏感",
                        invalidate="降价", benchmark_key="000001.SZ/quality", candidate_key="000003.SZ/financials",
                        benchmark_eps_pct=5, candidate_eps_pct=12)
            use("research_data", key=pair["benchmark_key"])
            missing = use("record_comparison", note=json.dumps(pair))
            assert missing["status"] == "missing_evidence"
            assert missing["eligible_keys"] == {"000001.SZ": ["000001.SZ/quality"], "000003.SZ": []}
            use("research_data", key=pair["candidate_key"])
            assert use("record_comparison", note=json.dumps(pair))["status"] == "staged"
        else:
            assert "record_comparison" not in names and "read_history" not in names
            assert "000001.SZ" not in messages[0].content
        return ChatCompletion(provider="codex", model="test", content="报告")

    base = worker.BotDiscovery

    class Lane(base):
        def __init__(self, *a):
            super().__init__(*a, factory=lambda _: SimpleNamespace(run_agent=run))
    monkeypatch.setattr(worker, "BotDiscovery", Lane)
    result = worker.run(service, config, args)
    assert result["account_review"]["linked"] == 1, result
    restart = BotService(config.data_dir, config.memory_dir)

    def local(cost=None):
        return worker.portfolio_history(restart, args.bot_id, "scope1", cost_bps=cost)["native_comparisons"]

    if gap:
        for cost in (None, 0, 20):
            pair, = local(cost)
            assert pair["research_stress"] == dict(status="unavailable_quote", reason=gap)
            assert pair["independent"]["status"] == pair["sensitivity"]["status"] == "unavailable"
            assert "common_exit" not in pair and pair["mechanism"] == "同一驱动"
        return
    assert local()[0]["research_stress"]["status"] == "unknown_cost"
    pair = local(20)[0]
    assert pair["research_stress"]["decision"] == "sensitive"
    assert pair["independent"]["status"] == "conditional"
    assert pair["common_exit"]["status"] == "unavailable"  # Only four other peers.
    view = worker.portfolio_history(restart, args.bot_id, "scope1", cost_bps=20, growth_range=(1, 1.2))
    assert view["native_comparisons"][0]["sensitivity"]["scenario_edge"] == "sensitive"
    write_ledger(config.data_dir, "000001", "000002")
    assert local() == []
    args.share_position_symbols = False
    args.research_account = None
    args.as_of = args.end
    worker.run(restart, config, args)
    assert len(calls) == 2


@pytest.mark.parametrize("change", ["historical", "other", "price", "digest", "repeated", "valid"])
def test_native_pair_evidence(change):
    from trade_compass_agent.evaluation.discovery_native_comparison import stage

    a, b = "000001.SZ", "000002.SZ"
    day = "2026-01-06"
    note = dict(benchmark=a, candidate=b, benchmark_key=a+"/quality", candidate_key=b+"/quality",
                mechanism="共同驱动", judgment="不确定", invalidate="需求反转")
    actions = [dict(tool="research_data", status="observed", key=k+"/quality", receipt=dict(
        subject=k, tool="quality", status="observed", as_of=day, result={"x": 1}, digest=native._hash({"x": 1})))
        for k in (a, b)]
    actions[1]["receipt"].update(dict(historical=dict(as_of="2026-01-05"), other=dict(subject=a),
                                      price=dict(tool="price_path"), digest=dict(digest="bad"),
                                      repeated=dict(same_version=True), valid={})[change])
    result = stage(json.dumps(note), [a], {a: {}, b: {}}, day, actions)
    assert result["status"] == ("staged" if change == "valid" else "missing_evidence")
    if change != "valid":
        assert result["eligible_keys"] == {a: [a+"/quality"], b: []}
    else:
        wrong = stage(json.dumps(dict(note, candidate_key=b+"/valuation")), [a], {a: {}, b: {}}, day, actions)
        note.update(candidate_key=wrong["eligible_keys"][b][0])
        assert stage(json.dumps(note), [a], {a: {}, b: {}}, day, actions) == result


def test_relative_review_tracks_both_sides_without_repeating_or_guessing():
    from trade_compass_agent.evaluation.discovery_followup import context, decide, review_inputs

    a, b = "000001.SZ", "000002.SZ"
    day, later = "2026-01-06", "2026-01-07"
    finance = dict(REPORTDATE="2025-09-30", UPDATE_DATE="2025-10-19", YSTZ=8)
    data = {k: dict(today=dict(CLOSE_PRICE=10), notices=[["old", "旧公告", day]], financials=finance)
            for k in (a, b)}
    n = dict(subject=b, benchmark=a, hypothesis="共同需求", finding="待确认", invalidate="降价",
             method="对照", action="watch", revisit="2026-03-01")
    pair = dict(tool="record_comparison", status="staged", comparison=dict(benchmark=a, candidate=b))
    assert decide(json.dumps(n), data, day, {}, [])["status"] == "invalid"
    note = decide(json.dumps(n), data, day, {}, [pair])["decision"]
    history = {day: dict(decisions=[note], review_inputs=review_inputs([note], data, {}))}
    assert not context(history, data, later)[0]["due"]
    data[b]["financials"] = dict(finance, REPORTDATE="2025-06-30")
    data[a]["notices"] = []
    assert not context(history, data, later)[0]["due"]
    data[b]["financials"] = dict(finance, UPDATE_DATE=later, YSTZ=6)
    data[a]["notices"] = [["new", "更正公告", later]]
    row = context(history, data, later)[0]
    assert row["due"] == ["announcement", "financials"]
    assert row["changes"][a]["notices"] == ["new"]
    assert row["changes"][b]["financials"]["before"] == finance
    update = dict(n, parent=day)
    assert decide(json.dumps(dict(update, benchmark=b)), data, later, history, [])["status"] == "invalid"
    del update["benchmark"]
    new = decide(json.dumps(update), data, later, history, [])["decision"]
    assert new["benchmark"] == a
    history[later] = dict(decisions=[new], review_inputs=review_inputs([new], data, history))
    data[a]["notices"] = [["old", "转载", later]]
    assert not context(history, data, "2026-01-08")[0]["due"]
    new["action"] = "close"
    data[a]["notices"] = [["additional", "新变化", later]]
    assert not context(history, data, "2026-01-09")[0]["due"]


def test_review_plan_merges_checkpoint_without_reopening_closed_or_losing_due():
    from trade_compass_agent.evaluation.discovery_followup import review_plan

    old = dict(subject="000001.SZ", action="watch", hypothesis="销量", due=["date"])
    other = dict(old, hypothesis="成本", benchmark="600000.SH", due=["financials"])
    tracking = [old, other, dict(old, subject="600001.SH", action="close")]
    actions = [dict(tool="record_review", status="staged",
                    decision=dict(subject=old["subject"], hypothesis="销量", action=action))
               for action in ("watch", "close")]
    actions.append(dict(tool="record_review", status="invalid"))
    rows = review_plan(tracking, actions, "*")
    assert len(rows) == 2 and rows[0]["action"] == "close" and not rows[0]["outstanding"]
    assert rows[1]["outstanding"] == ["financials"] and rows[1]["benchmark"] == "600000.SH"
    assert review_plan(tracking, actions, "600001.SH") == []
    assert review_plan(tracking, [], "*")[0]["outstanding"] == ["date"]


def test_method_transfer_requires_matching_inputs_and_scope():
    from trade_compass_agent.evaluation import discovery_method_audit as audit

    pairs = {"new": "old"}
    programs = {"old": "print(1)", "new": "print(2)"}
    runs = [dict(tool="run_python", status="observed", program_ref=k, code=v, evidence_hash="a", output="x")
            for k, v in programs.items()]
    result = audit.trial(runs, "1", "未变化", "待复验", pairs, programs)
    assert result["same_output"]
    claim = dict(tool="record_method", **result)
    assert list(audit.trials([*runs, claim], {}, {})) == []
    for change in (dict(status="failed"), dict(evidence_hash="b"), dict(code="print(3)")):
        changed = [dict(runs[0], **change), runs[1]]
        assert audit.trial(changed, "1", "未变化", "待复验", pairs, programs)["status"] == "invalid"
        with pytest.raises(ValueError):
            list(audit.trials([*changed, claim], pairs, programs, checkpoint=True))


def test_method_catalog_conflict_is_local_and_requires_later_retest():
    from trade_compass_agent.evaluation.discovery_workspace import Workspace

    w = Workspace({})
    tests = [dict(day="2026-05-19", disposition=vote, lesson="旧建议") for vote in ("suspend", "restore")]
    w.lessons = [dict(original="a", program="b", lesson="旧建议", trials=tests),
                 dict(original="a", program="c", lesson="另一个方案", trials=[])]
    for _ in range(2):
        first, second = w.method_catalog()["a"]
        assert first["state"] == "conflict" and "lesson" not in first
        assert first["trial_days"] == 1 and first["same_output_days"] == 0
        assert second["state"] == "active"
        tests.reverse()
    tests.append(dict(day="2026-05-20", lesson="本轮不适用"))
    assert w.method_catalog()["a"][0]["state"] == "conflict"
    tests.append(dict(day="2026-05-21", lesson="新条件", disposition="restore"))
    assert w.method_catalog()["a"][0]["latest"] == "新条件"


def test_revision_identity_and_partial_coverage():
    from trade_compass_agent.evaluation import discovery_method_audit as audit
    from trade_compass_agent.evaluation.discovery_workspace import Workspace

    assert audit.coverage({"a": {}, "b": {"financials": {"REPORTDATE": "2026-06-30 00:00"}},
                           "c": {"financials": None}}) == {"periods": {"2026-06-30": 1}, "missing": 2}
    args = dict(ref="2026-05-13/0", code="print(len(data))")
    a = dict(tool="audit_program", status="historical", same_program=False, **args,
             request_hash=audit._hash(["audit_program", args, None]))
    b = dict(tool="run_python", code=a["code"], revision_ref="audit/0")
    w = Workspace({})
    w.validate({}, [a, b])
    for actions in ([b, a], [dict(a, status="execution_failed"), b], [dict(a, same_program=True), b],
                    [dict(a, code="print(0)"), dict(b, code="print(0)")], [a, dict(b, code="print(0)")]):
        with pytest.raises(ValueError):
            w.validate({}, actions)


def test_program_issue_survives_restart_and_clears_on_success():
    from trade_compass_agent.evaluation.discovery_workspace import Workspace

    original = dict(tool="run_python", status="observed", code="print(1)")
    audit = dict(tool="audit_program", status="historical", same_program=False,
                 ref="2026-09-08/0", code="print(2)")
    method = dict(tool="record_method", status="recorded", index=0, ref=audit["ref"],
                  impact="检查样本", lesson="核查期间")
    ref = "2026-09-09/0"
    attempt = dict(tool="run_python", program_ref=ref, code=audit["code"], status="execution_failed")
    history = {day: dict(day=day, actions=actions) for day, actions in [
        ("2026-09-08", [original]), ("2026-09-09", [audit, method]), ("2026-09-10", [attempt])]}
    w = Workspace(history)
    assert w.program_issues[ref] == dict(action="2026-09-10/0", status="execution_failed")
    assert w.method_catalog()[audit["ref"]][0]["state"] == "needs_repair"
    assert w.programs[ref] == audit["code"]
    assert not Workspace({"2026-09-10": history["2026-09-10"]}).program_issues
    history["2026-09-11"] = dict(day="2026-09-11", actions=[dict(attempt, status="observed")])
    restored = Workspace(history)
    assert not restored.program_issues
    assert restored.method_catalog()[audit["ref"]][0]["state"] == "active"


@pytest.mark.parametrize("intervention", ["takeover", "pause_resume"])
def test_control_one_native_hypothesis_during_turn(tmp_path, monkeypatch, intervention):
    from test_discovery_review import api

    svc, cfg, args = setup(tmp_path)
    args.native_research = True
    monkeypatch.setattr(worker.shadow, "capture", public_feed)
    path = f"/api/bots/{args.bot_id}/discovery"
    client = api(monkeypatch, svc)

    def controls():
        return client.get(path).json()["native_reviews"][-1]["decisions"]

    def change(note, action, uid):
        return client.post(path+"/control", json=dict(action=action, study_id=note["id"],
                           expected_revision=note["control"]["revision"], request_id="control-"+uid))

    def run(messages, *, execute_tool, **kw):
        def use(name, **args):
            return json.loads(execute_tool(SimpleNamespace(name=name, arguments=json.dumps(args))))
        use("read_snapshot", key="*")
        first = args.as_of == args.start
        for h in ("现金流", "扩产", "售价"):
            n = dict(subject="000001.SZ", hypothesis=h, finding="待观察", method="比较", invalidate="下修",
                     action="watch", parent=None if first else str(args.start), revisit="2026-02-10")
            result = use("record_review", note=json.dumps(n))
            assert result["status"] == ("inactive" if not first and h == "售价" else "staged")
        if not first:
            assert client.get(path).json()["control"]["busy"]
            from trade_compass_agent.bots.models import Action, MessageInput
            svc.send(args.bot_id, MessageInput(request_id="parallel-chat", content="解释样本范围"))
            chat = svc.claim("coordinate")
            assert chat
            svc.finish(chat, Action(kind="reply", text="仅含本次观察样本。"))
            assert client.get(path).json()["control"]["busy"]
            a, b, c = controls()
            action = "takeover" if intervention == "takeover" else "pause"
            assert change(a, action, "in-turn").status_code == 200
            assert change(a, action, "in-turn").status_code == 200
            assert change(a, action, "conflict").status_code == 409
            # Owner controls must not copy an in-flight workspace into permanent history.
            with svc.connect() as db:
                saved = db.execute("SELECT data,checkpoint FROM bot_discovery_books "
                                   "JOIN bot_discovery_progress USING(bot_id) WHERE bot_id=?", (args.bot_id,)).fetchone()
                assert json.loads(saved["checkpoint"])["actions"]
                assert "native_checkpoint" not in json.loads(saved["data"])
            if action == "pause":
                assert change(controls()[0], "resume", "resume").status_code == 200
            else:
                assert change(controls()[0], "resume", "forbidden").status_code == 409
            assert [row["hypothesis"] for row in use("check_followups", subject="*")["plan"]] == ["扩产"]
        return ChatCompletion(provider="codex", model="test", content="复核")

    class Lane(worker.BotDiscovery):
        def __init__(self, *params):
            super().__init__(*params, factory=lambda _: SimpleNamespace(run_agent=run))

    monkeypatch.setattr(worker, "BotDiscovery", Lane)
    worker.run(svc, cfg, args)
    original = controls()
    assert change(original[2], "pause", "before").status_code == 200
    args.as_of = args.end
    after = worker.run(BotService(cfg.data_dir, cfg.memory_dir), cfg, args)
    assert after["status"] == "stopped"
    latest, old = client.get(path).json()["native_reviews"]
    assert [n["hypothesis"] for n in latest["decisions"]] == ["扩产"]
    assert "control" not in old["decisions"][1]
    assert change(original[1], "takeover", "stale").status_code == 409
    assert old["decisions"][0]["control"]["state"] == ("taken_over" if intervention == "takeover" else "active")
    assert old["decisions"][2]["control"]["state"] == "paused"
    assert change(old["decisions"][2], "resume", "restart").status_code == 200
    assert controls()[2]["control"]["state"] == "active"


def test_native_control_by_chat_across_restart(tmp_path, monkeypatch):
    from test_discovery_review import api
    from trade_compass_agent.bots.runtime import BotExecutor
    from trade_compass_agent.runtime.session import SessionMessageRecord

    svc, cfg, bot = _delivered_history(tmp_path, monkeypatch)
    client = api(monkeypatch, svc)
    path = f"/api/bots/{bot}"

    def rows():
        return {n["hypothesis"]: n for report in client.get(path+"/discovery").json()["native_reviews"]
                for n in report["decisions"] if n.get("control")}

    def send(uid, text, intent, after=None):
        payload = dict(request_id="chat-test-"+uid, content=text)
        res = client.post(path+"/messages", json=payload)
        assert res.status_code == 202
        if after:
            after()
        fresh = BotService(cfg.data_dir, cfg.memory_dir)
        ex = BotExecutor(cfg, fresh)
        seen = []

        def review(config, value, instructions, cancelled, **kwargs):
            seen.append(value)
            assert kwargs["require_complete"]
            return dict(kind=intent, hypothesis="盈利分歧" if "盈利分歧" in text else None)
        monkeypatch.setattr(ex, "_review_user_request", review)
        from trade_compass_agent.bots.context import BotRuntimeContext
        from trade_compass_agent.bots.runtime import build_prompt

        claim = fresh.claim("coordinate", config=cfg)
        if uid == "resume":
            assert claim["event"]["payload"]["followup_target"]["hypothesis"] == "盈利分歧"
            prompt = build_prompt(BotRuntimeContext(fresh, claim))
            assert text in prompt and "followup_target" not in prompt and "盈利分歧" not in prompt
        ex.execute(claim)
        assert seen == [{"用户本轮": text}]
        assert client.post(path+"/messages", json=payload).json() == res.json()
        assert not fresh.claim("coordinate", config=cfg)
        message = client.get(path+"/messages").json()[-1]
        assert message["role"] == "assistant"
        assert rows()["覆盖变化"]["control"]["state"] == "active"
        return message["content"]

    def later_message():
        svc.sessions.append_once(svc.get(bot)["main_session_id"], SessionMessageRecord(
            role="assistant", content="另一项跟踪", message_id="result:other",
            metadata={"controlled_followup": rows()["覆盖变化"]["id"]}))

    assert "盈利分歧" in send("pause", "这条先暂停", "pause", later_message)
    assert rows()["盈利分歧"]["control"]["state"] == "paused"
    assert "已恢复" in send("resume", "恢复这项跟踪", "resume")
    assert "哪一条" in send("ambiguous", "暂停000001.SZ跟踪", "pause")
    assert "哪一条" in send("exchange", "暂停000001.SH的盈利分歧", "pause")
    assert "未改变" in send("mismatch", "暂停盈利分歧", "takeover")
    assert rows()["盈利分歧"]["control"]["state"] == "active"

    def race():
        n = rows()["盈利分歧"]
        for action in ("pause", "resume"):
            req = dict(study_id=n["id"], expected_revision=rows()["盈利分歧"]["control"]["revision"],
                       action=action, request_id="other-device-"+action)
            assert client.post(path+"/discovery/control", json=req).status_code == 200

    assert "未改变" in send("race", "盈利分歧由我来接管", "takeover", race)
    assert "已由你接管" in send("takeover", "盈利分歧由我来接管", "takeover")
    assert "未改变" in send("terminal", "恢复这条研究", "resume")
    assert rows()["盈利分歧"]["control"]["state"] == "taken_over"


def test_chat_control_stale_global_and_no_implicit_mutation(tmp_path, monkeypatch):
    from trade_compass_agent.bots import discovery_chat as chat
    from trade_compass_agent.bots.discovery_review import control_research, ResearchControl, inbox
    from trade_compass_agent.bots.models import Action, MessageInput
    from trade_compass_agent.bots.runtime import BotExecutor
    from trade_compass_agent.bots.store import BotError

    svc, cfg, bot = _delivered_history(tmp_path, monkeypatch)
    state = inbox(svc, bot)
    svc.send(bot, MessageInput(request_id="stale-global", content="这条先暂停"))
    claim = svc.claim("coordinate", config=cfg)
    for action in ("pause", "resume"):
        control_research(svc, bot, ResearchControl(action=action, request_id="global-"+action,
                         expected_revision=inbox(svc, bot)["control"]["revision"]))
    executor = BotExecutor(cfg, svc)
    monkeypatch.setattr(executor, "_review_user_request", lambda *a, **kw: {"kind": "pause", "hypothesis": None})
    executor.execute(claim)
    assert "未改变" in svc.snapshot(bot, config=cfg)["messages"][-1]["content"]
    assert inbox(svc, bot)["native_reviews"] == state["native_reviews"]
    svc.send(bot, MessageInput(request_id="ordinary-chat", content="看一下今天的情况"))
    claim = svc.claim("coordinate", config=cfg)
    assert "followup_target" not in claim["event"]["payload"]
    with pytest.raises(BotError, match="原消息"):
        svc.finish(claim, Action(kind="reply", text="操作"), followup_action="takeover")
    assert inbox(svc, bot)["native_reviews"] == state["native_reviews"]
    payload = dict(content="不要暂停盈利分歧", followup_target={})
    for result, expected in (({"kind": "discuss"}, None), ({"kind": "pause", "extra": 1}, "unclear"),
                             (None, "unclear"), ({"kind": "takeover"}, "unclear")):
        assert chat.classify(lambda *a, **kw: result, cfg, payload, lambda: False) == expected


def test_review_context_separates_programs_from_direct_evidence():
    def lookup(key, subject, status):
        return dict(tool="research_data", key=key, receipt=dict(subject=subject), status=status)

    day = "2026-01-08"
    program = dict(tool="run_python", code="print(1)", output="1\n", status="observed")
    report = dict(day=day, actions=[
        program, lookup("a/one", "a", "observed"), lookup("a/two", "a", "observed"),
        lookup("b/one", "b", "historical"), lookup("c/one", "c", "unavailable"),
        lookup("missing/one", "missing", "observed"), dict(program, status="execution_failed"),
        dict(program, code="pass", output="")])
    data = {code: dict(today=dict(BOARD_NAME=board)) for code, board in
            (("a", "材料"), ("b", "旅游"), ("c", "农业"))}
    workspace = native.Workspace({day: report})
    context = workspace.review_context(report, data)
    assert context["sources_by_current_board"] == {"材料": ["a"], "旅游": ["b"]}
    assert context["programs"] == {day+"/0": dict(evidence_keys=0, output_lines=1),
                                   day+"/7": dict(evidence_keys=5, output_lines=0)}
    assert not workspace.review_context(report, {})["sources_by_current_board"]


@pytest.mark.parametrize("reverse", [False, True])
def test_activity_uses_authorized_security_days_without_counting_retries(reverse):
    def action(code, status, same=False):
        return dict(tool="research_data", key=code+"/quality", status=status,
                    receipt=dict(subject=code, status=status, same_version=same))

    data = {k: dict(today=dict(BOARD_NAME=b)) for k, b in zip("abcd", ["材料", "材料", "农业", "旅游"])}
    actions = [action("a", "observed"), action("a", "observed"), action("a", "historical"),
               action("b", "historical"), action("b", "unavailable"), action("c", "unavailable"),
               action("x", "observed"), dict(action("d", "observed"), key="a/quality")]
    def event(day, actions, **options):
        return dict(action="native_report", result=dict(day=day, actions=actions, failure=None, **options))

    state = dict(events=[event("2026-01-06", actions[::-1] if reverse else actions),
                         event("2026-01-07", [action("a", "observed", True)]),
                         event("2026-01-08", [action("d", "observed")], live_web=True),
                         event("2026-01-09", [action("d", "observed")], benchmark_scope="private"),
                         event("2026-01-12", [action("d", "observed")])])
    history = native._history(state, dict(day="2026-01-12", sources_enabled=True))
    boards, days = native.source_activity(history, data)
    assert days == {"2026-01-06": {"a": "observed", "b": "reused", "c": "unavailable"},
                    "2026-01-07": {"a": "reused"}}
    assert boards == {"材料": dict(observed=1, reused=2, unavailable=0, subjects=2),
                      "农业": dict(observed=0, reused=0, unavailable=1, subjects=0)}
    assert native.source_activity({}, data) == ({}, {})


@pytest.mark.parametrize("only_directory", [False, True])
def test_disclosure_index_scoped_recall_and_resume(tmp_path, monkeypatch, only_directory):
    service, cfg, args = setup(tmp_path)
    args.native_research = True
    def feed(day, period, **kw):
        data = public_feed(day, period)
        def notice(code, time, *labels):
            return dict(codes=[dict(stock_code=code)], eiTime=time, title="事项",
                        columns=[dict(column_name=x) for x in labels])
        data["notices"] = {
            "AN202601061234567890": notice("000001", str(day), "经营", "采购", "经营"),
            "AN202601061234567891": notice("000002", str(day)),
            "AN202601071234567892": notice("000002", "2026-01-07", "未来"),
            "AN202601061234567893": notice("999999", str(day), "样本外"),
        }
        return data
    monkeypatch.setattr(worker.shadow, "capture", feed)
    attempts = []
    def run(messages, *, execute_tool, **kwargs):
        def use(name, **kw):
            return json.loads(execute_tool(SimpleNamespace(name=name, arguments=json.dumps(kw))))
        assert "样本外" not in messages[0].content and '"未来"' not in messages[0].content
        assert use("read_disclosures", categories="经营")["status"] == "invalid_request"
        if not attempts:
            item = use("read_disclosures", categories=["采购", "经营", "未来"])
            assert item["missing"] == ["未来"]
            assert list(item["entries"]) == ["000001.SZ/pdf/AN202601061234567890"]
            check = use("audit_disclosures", keys=[*item["entries"], "无此原件"])
            assert check["missing"] == ["无此原件"]
            assert check["entries"] == {next(iter(item["entries"])): {"reads": [], "decisions": []}}
            attempts.extend([item, check])
            raise RuntimeError("interrupt after directory")
        assert use("read_disclosures", categories=["经营", "未来", "采购", "经营"])["status"] == "duplicate"
        assert use("recall_action", index="0") == attempts[0]
        assert use("recall_action", index="1") == attempts[1]
        assert use("audit_disclosures", keys=[])["status"] == "invalid_request"
        assert use("audit_disclosures", keys=["无此原件", *attempts[0]["entries"]])["status"] == "duplicate"
        assert len(use("read_disclosures", categories=["未分类"])["entries"]) == 1
        if not only_directory:
            use("read_snapshot", key="000001.SZ")
        return ChatCompletion(provider="codex", model="test", content="完成核对")
    original = worker.BotDiscovery
    class Lane(original):
        def __init__(self, *a):
            super().__init__(*a, factory=lambda _: SimpleNamespace(run_agent=run))
    monkeypatch.setattr(worker, "BotDiscovery", Lane)
    first = worker.run(service, cfg, args)
    assert first["native_progress"]["actions"] == 2
    args.resume_native = True
    result = worker.run(BotService(cfg.data_dir, cfg.memory_dir), cfg, args)
    report, = result["native_reports"]
    assert report["actions"][0]["count"] == 1
    assert report["failure"] == ("no_evidence" if only_directory else None)


def test_disclosure_audit_only_matching_document_and_current_decision():
    a, b = "000002.SZ/pdf/A", "000002.SZ/pdf/B"
    catalog = {"经营": {a: [], b: []}}
    actions = [dict(tool="research_data", status=status, key=key, receipt=dict(same_version=same))
               for key, status, same in [(a, "historical", False), ("fresh/"+a, "observed", True),
                                         (a+"/2", "execution_failed", False), (b, "unavailable", False)]]
    before = native._disclosure_audit(catalog, [a, b], actions)
    assert [x["status"] for x in before["entries"][a]["reads"]] == ["historical", "observed", "execution_failed"]
    assert before["entries"][a]["reads"][1]["same_version"]
    assert before["entries"][b]["reads"][0]["status"] == "unavailable"
    for source in [b, a+"/2"]:
        actions.append(dict(tool="record_review", status="staged", decision=dict(
            subject="000002.SZ", hypothesis="新订单", source=source, action="watch")))
    after = native._disclosure_audit(catalog, [a, b], actions)
    assert after["entries"][b]["decisions"] == []
    assert after["entries"][a]["decisions"] == [dict(action="watch", hypothesis="新订单")]
    assert native._disclosure_audit(catalog, ["outside"], actions)["status"] == "unavailable"


@pytest.mark.parametrize("status", ["observed", "historical", "unavailable", "execution_failed"])
def test_audit_older_filing_requires_matching_scoped_receipt(status):
    tool = "pdf/AN202601061234567890"
    key = "000002.SZ/" + tool
    action = dict(tool="research_data", key=key, status=status,
                  receipt=dict(subject="000002.SZ", tool=tool, status=status))
    assert native._disclosure_audit({}, [key], [action], include_receipts=False)["missing"] == [key]
    result = native._disclosure_audit({}, [key], [action])
    assert result["missing"] == []
    assert result["entries"][key]["outside_directory"]
    assert result["entries"][key]["reads"][0]["status"] == status
    action["receipt"]["subject"] = "000003.SZ"
    assert native._disclosure_audit({}, [key], [action])["missing"] == [key]


@pytest.mark.parametrize("phrase,quoted,expected", [
    ("库存风险", "库存风险", "mismatch"),
    ("库存风险", None, "mismatch"),
    ("库存风险", "盈利分歧", "mismatch"),
    ("盈利分歧", "盈利分歧", "takeover"),
    ("盈利分歧", None, "mismatch"),
    ("", None, "takeover"),
])
def test_validate_explicit_topic_on_single_security(phrase, quoted, expected):
    from trade_compass_agent.bots.discovery_chat import classify

    payload = dict(content=f"接管 000001.SZ 的{phrase}跟踪",
                   followup_target=dict(subject="000001.SZ", hypothesis="盈利分歧"))
    def review(config, value, *args, **kwargs):
        assert value == {"用户本轮": payload["content"]}
        return dict(kind="takeover", hypothesis=quoted)
    assert classify(review, None, payload, lambda: False) == expected


def test_wrong_topic_does_not_take_over_unique_code(tmp_path, monkeypatch):
    from trade_compass_agent.bots.discovery_review import inbox
    from trade_compass_agent.bots.models import MessageInput
    from trade_compass_agent.bots.runtime import BotExecutor

    svc, cfg, bot = _delivered_history(tmp_path, monkeypatch, parallel=False)
    before = inbox(svc, bot)["native_reviews"]
    svc.send(bot, MessageInput(request_id="wrong-topic", content="接管 000001.SZ 的库存风险跟踪"))
    claim = svc.claim("coordinate", config=cfg)
    assert claim["event"]["payload"]["followup_target"]["subject"] == "000001.SZ"
    executor = BotExecutor(cfg, svc)
    monkeypatch.setattr(executor, "_review_user_request",
                        lambda *a, **kw: dict(kind="takeover", hypothesis="库存风险"))
    executor.execute(claim)
    assert "请核对" in svc.snapshot(bot)["messages"][-1]["content"]
    assert inbox(svc, bot)["native_reviews"] == before
