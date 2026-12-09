import json
from datetime import timedelta

import pytest

from test_bot_price_analysis import approve as approve_price_analysis, request as request_price_analysis
from test_bot_price_observations import add
from test_bot_work_event_subscriptions import approve, observe, propose, scene as scene, subscribe, work
from trade_compass_agent.bots import announcement_observations, announcement_review, observations, price_analysis, runtime, store
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.data.announcements import AnnouncementGap
from trade_compass_agent.domain import AccountKind, PaperTrade
from trade_compass_agent.portfolio import JsonPaperPortfolio
from trade_compass_agent.runtime.exceptions import ModelRateLimited


def setup(scene, monkeypatch, *, symbol="000001", subscribed=False):
    service, bot, market, config = scene
    ledger = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    ledger.record(PaperTrade(symbol=symbol, account=AccountKind.MIXED, side="buy", quantity=100, price=10,
                            reason="固定验收持仓", timestamp=market.at - timedelta(days=1)))
    approve(service, bot, propose(service, bot, {"kind": "holding_announcements", "review_documents": True}))
    rule = add(service, bot)["id"]
    observe(service, config)
    market.at += timedelta(days=7)
    observe(service, config)
    approve_price_analysis(service, bot, request_price_analysis(service, bot, rule)["attention_id"])
    if subscribed:
        work_id, _ = work(service, bot)
        subscribe(service, bot, work_id, symbols=[symbol])
    else:
        work_id = None
    monkeypatch.setattr(price_analysis, "read_verified_minute_bar", observations.read_verified_minute_bar)
    for module in (runtime, announcement_review):
        monkeypatch.setattr(module, "datetime", store.datetime)
    return rule, work_id


def hits(scene, *, announce_symbol="000001", lead=20):
    service, _, market, config = scene
    market.at += timedelta(minutes=15)
    market.price = 10.4
    observations.maintain_price_observers(service, config=config)
    market.at += timedelta(seconds=lead)
    market.announcements[announce_symbol].insert(0, 301)
    announcement_observations.maintain_announcement_observers(service, config=config)
    market.at += timedelta(minutes=1)
    return service, config


def evidence(monkeypatch, *, first_pdf_missing=False, on_call=lambda _: None):
    calls = []
    quote = "本次董事会仅确认股东大会开会时间与例行表决流程。"

    def read_pdf(article, **_):
        calls.append("pdf")
        if first_pdf_missing and calls.count("pdf") == 1:
            raise AnnouncementGap("document_unavailable")
        return quote

    def model(config, data, instructions, cancelled):
        assert not cancelled()
        calls.append("price" if isinstance(data, str) else "announcement")
        on_call(calls[-1])
        if isinstance(data, str):
            assert json.loads(data)["symbol"] == "000001"
            return {"focus": "repeat_quote"}
        assert set(data) == {"1"}
        return {"1": {"tag": "routine", "page": 1, "first_line": 1, "last_line": 1} if "连续原文" in instructions else "routine"}

    monkeypatch.setattr(announcement_review, "read_announcement_pdf", read_pdf)
    monkeypatch.setattr(announcement_review, "extract_pdf", lambda body, **_: {
        "status": "extracted", "sha256": "d" * 64, "pages": [{"page": 1, "text": body}],
    })
    monkeypatch.setattr(runtime.BotExecutor, "_review_user_request", staticmethod(model))
    return calls


def reviews(service, bot):
    records = service.why(bot)["records"]
    price, = (record for record in records if record.get("price_analysis"))
    notice, = (item for record in records for item in record["evidence"].get("announcements", []) if item.get("review"))
    return price, notice


def test_both_paths_point_to_the_same_run_and_share_the_existing_budget(scene, monkeypatch, client):
    setup(scene, monkeypatch)
    service, bot, market, config = scene
    hits(scene)
    # The price batch is ready, and a known same-symbol notice closes its window shortly.
    market.at -= timedelta(seconds=10)
    assert service.claim("assessment") is None
    market.at += timedelta(seconds=10)
    before = service.snapshot(bot)
    calls = evidence(monkeypatch)
    claim = service.claim("assessment")
    assert claim["event"]["kind"] == "market_assessment" and claim["taint"] == "external"
    assert service.claim("assessment") is None
    runtime.BotExecutor(config, service).execute(claim)
    price, notice = reviews(service, bot)
    assert price["price_analysis"]["state"] == "analyzed" and notice["review"]["status"] == "routine"
    assert price["analyzed_at"] and notice["review"]["quote"]
    for event_id in (price["event_id"], notice["event_id"], claim["event"]["id"]):
        response = client.get(f"/api/bots/{bot}/why", params={"event": event_id})
        response.raise_for_status()
        trace = response.json()["trace"]
        assert len(trace["dispositions"]) == 2
        assert [run["run_id"] for run in trace["runs"]] == [claim["run_id"]]
        assert trace["runs"][0]["status"] == "completed"
        assert any(event["kind"] == "market_assessment" and event["taint"] == "external" for event in trace["events"])
    assert calls == ["price", "pdf", "announcement", "announcement"]
    assert service.snapshot(bot)["attentions"] == before["attentions"]
    assert service.snapshot(bot)["messages"] == before["messages"]
    assert service.claim("assessment") is None


@pytest.mark.parametrize("symbol,lead", [("600519", 20), ("000001", 61)])
def test_different_symbols_or_distant_events_keep_their_normal_paths(scene, monkeypatch, symbol, lead):
    setup(scene, monkeypatch, symbol=symbol)
    service, _, _, config = scene
    hits(scene, announce_symbol=symbol, lead=lead)
    evidence(monkeypatch)
    for kind in ("price_analysis", "announcement_review"):
        claim = service.claim("assessment")
        assert claim["event"]["kind"] == kind
        runtime.BotExecutor(config, service).execute(claim)
    assert service.claim("assessment") is None


@pytest.mark.parametrize("lost", ["price", "holding"])
def test_scope_change_preserves_the_other_source(scene, monkeypatch, lost):
    rule, _ = setup(scene, monkeypatch)
    service, bot, market, config = scene
    hits(scene)
    claim = service.claim("assessment")
    calls = evidence(monkeypatch)
    if lost == "price":
        request_price_analysis(service, bot, rule, action="revoke")
    else:
        JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl").record(PaperTrade(
            symbol="000001", account=AccountKind.MIXED, side="sell", quantity=100, price=10,
            reason="固定验收清仓", timestamp=market.at,
        ))
    runtime.BotExecutor(config, service).execute(claim)
    if lost == "holding":
        market.at += timedelta(minutes=15)
        announcement_observations.maintain_announcement_observers(service, config=config)
        assert service.claim("assessment") is None
    price, notice = reviews(service, bot)
    if lost == "price":
        assert price["price_analysis"]["state"] == "withdrawn" and notice["review"]["status"] == "routine"
        assert "price" not in calls
    else:
        assert price["price_analysis"]["state"] == "analyzed" and notice["review"]["status"] == "withdrawn"
        assert calls == ["price"]


@pytest.mark.parametrize("failure", ["document_gap", "model_limited", "lease"])
def test_restart_only_continues_the_unfinished_source(scene, monkeypatch, failure):
    setup(scene, monkeypatch)
    service, bot, market, config = scene
    hits(scene)
    claim = service.claim("assessment", config=config)
    interrupted = False

    def interrupt(kind):
        nonlocal interrupted
        if kind != "announcement" or interrupted:
            return
        interrupted = True
        if failure == "model_limited":
            raise ModelRateLimited(market.at + timedelta(minutes=1), provider=config.llm.provider, model=config.llm.model)
        if failure == "lease":
            market.at += timedelta(seconds=31)
            service.maintain(config=config)

    calls = evidence(monkeypatch, first_pdf_missing=failure == "document_gap", on_call=interrupt)
    runtime.BotExecutor(config, service).execute(claim)
    price, notice = reviews(service, bot)
    assert price["price_analysis"]["state"] == "analyzed"
    if failure == "document_gap":
        assert notice["review"]["status"] == "document_gap" and notice["review"]["retry_pending"]
    assert service.claim("assessment", config=config) is None
    market.at += timedelta(minutes=2)
    reopened = BotService(config.data_dir, config.memory_dir)
    retry = reopened.claim("assessment", config=config)
    assert retry["event"]["id"] == claim["event"]["id"]
    assert [part["kind"] for part, _ in retry["assessment_parts"]] == ["announcement_review"]
    runtime.BotExecutor(config, reopened).execute(retry)
    later_price, notice = reviews(reopened, bot)
    assert later_price == price and notice["review"]["status"] == "routine"
    assert calls.count("price") == 1
    assert reopened.claim("assessment", config=config) is None


def test_existing_subscription_receives_both_observations_without_extra_run(scene, monkeypatch):
    _, work_id = setup(scene, monkeypatch, subscribed=True)
    service, _, _, config = scene
    hits(scene)
    assert service.claim("assessment") is None
    service.maintain(config=config)
    assert service.claim("assessment") is None
    claim = service.claim("work")
    assert claim["work"]["id"] == work_id
    assert {event["kind"] for event in service.read_work_events(claim)["events"]} == {"announcement", "price_observation"}
