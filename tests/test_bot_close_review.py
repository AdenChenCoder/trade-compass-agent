"""Verify an approved close review through the actual clock, worker and conversation."""
from datetime import date, datetime, timedelta
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from bot_contract_helpers import report_reply
from trade_compass_agent.bots import close_review, premarket_activity, runtime, store
from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.models import Action, CloseJudgment, ControlInput, MessageInput, ResolveAttentionInput
from trade_compass_agent.bots.runtime import BotExecutor
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.config import AppConfig, LLMConfig, NotificationConfig
from trade_compass_agent.data import LocalBarCacheProvider, providers
from trade_compass_agent.domain import Bar
from trade_compass_agent.llm.providers import ChatCompletion
from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog
from trade_compass_agent.runtime.tools.market import tool_get_bars


MANDATE = "复查 600519 收盘价是否站在 31 元以上，并保留本日行情依据。"


def market(day, hour=15, minute=16):
    return datetime.fromisoformat(day).replace(hour=hour, minute=minute, tzinfo=close_review.SHANGHAI)


@pytest.fixture
def scene(tmp_path, monkeypatch):
    at = [market("2026-11-27", 14)]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at[0].astimezone(tz) if tz else at[0].replace(tzinfo=None)

    monkeypatch.setattr(store, "datetime", Clock)
    monkeypatch.setattr(runtime, "datetime", Clock)
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       llm=LLMConfig(provider="disabled"), notifications=NotificationConfig(enabled=False))
    service = BotService(config.data_dir, config.memory_dir)
    return service, service.ensure_primary_bot(), config, at


def ask(service, bot):
    service.send(bot, MessageInput(request_id=uuid4().hex, content=MANDATE))
    claim = service.claim("coordinate")
    service.finish(claim, Action(kind="create_responsibility", responsibility={
        "objective": MANDATE, "trigger": {"kind": "close_review"},
    }))
    card, = [a for a in service.snapshot(bot)["attentions"] if a["state"] == "open"]
    return card


def approve(service, bot, card):
    return service.resolve(bot, card["id"], ResolveAttentionInput(
        decision="approve", request_id=uuid4().hex, expected_revision=card["revision"],
    ))


def bars(day, price=32., *, source="baostock", hour=0, volume=1000, timeframe="1d"):
    bar = Bar("600519", market(day, hour, 0), price, price, price, price, volume, source=source)
    provider = SimpleNamespace(name=source, get_bars=lambda *a, **k: [bar])
    return [("get_bars", tool_get_bars(SimpleNamespace(provider=provider), symbol=bar.symbol, timeframe=timeframe))]


def model_receipts(refuse=False, disagree=False):
    def complete(messages, **kwargs):
        assert kwargs["tools"] is None
        payload = json.loads(messages[-1].content)
        if "close_judgment_review" in payload:
            observed, = payload["已核验的观察"]
            assert observed["metric"] == "close"
            assert observed["market_day"] == payload["交易日"] and "observed_at" not in observed
            assessment = "supported" if float(observed["value"]) > 31 and not disagree else "contradicted"
            if refuse:
                assessment = "insufficient"
            return ChatCompletion(content=json.dumps({"assessment": assessment}))
        assert "coverage_schema" not in payload
        reply = report_reply(messages)
        assert reply is not None, payload.keys()
        return reply
    return SimpleNamespace(stream_complete=complete)


def run(scene, *, day, verdict, price, source="baostock", evidence_day=None, hour=0, timeframe="1d",
        wrong_reference=False, unknown=None, receipts=None):
    service, bot, config, at = scene
    at[0] = market(day)
    service.maintain(config=config)
    claim = service.claim("work")
    assert claim and claim["close_review"]["day"] == day
    context = BotRuntimeContext(service, claim)
    assert not {"bot_trade_lab", "bot_create_lab", "bot_run_experiment", "place_paper_trade"} & context.allowed_tools
    offered = {tool["function"]["name"] for tool in context.schemas}
    assert {"get_bars", "bot_decide", "bot_close_observations"} <= offered
    assert not {"bot_use_tool", "bot_trade_lab", "place_paper_trade"} & offered
    with pytest.raises(BotError, match="结构化核对"):
        context.execute("bot_decide", {"kind": "ask_user", "question": "越权动议"}, None)
    evidence = receipts if receipts is not None else bars(evidence_day or day, price, source=source, hour=hour, timeframe=timeframe)
    context.close_receipts.extend(evidence)
    choices = json.loads(context.execute("bot_close_observations", {}, None))
    ref = next((ref for ref, row in choices.items() if row["metric"] == "close"), None)
    if wrong_reference:
        ref = None
    judgment = {
        "assessment": verdict,
        "supporting" if verdict == "supported" else "counterevidence": [ref or "observation-0000000000000000"],
    }
    if unknown:
        judgment["unknowns"] = [unknown]
    context.execute("bot_decide", {"kind": "finish_work", "judgment": judgment}, None)
    service.checkpoint(claim, evidence, context.action)
    reopened = BotService(config.data_dir, config.memory_dir)
    next_claim = reopened.claim("work")
    assert next_claim["work"]["id"] == claim["work"]["id"]
    BotExecutor(config, reopened).execute(next_claim)
    reopened.flush_outbox()
    return reopened, bot


def updates(service, bot):
    return [m for m in service.snapshot(bot)["messages"] if (m.get("metadata") or {}).get("close_review_day")]


def test_close_review_keeps_version_and_only_delivers_a_verified_change(scene, monkeypatch):
    service, bot, config, at = scene
    card = ask(service, bot)
    assert "15:15" in card["question"]
    at[0] = market("2026-11-27", 15, 14)
    service.maintain(config=config)
    assert service.claim("work") is None
    approve(service, bot, card)
    service.maintain(config=config)
    assert service.claim("work") is None
    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client", lambda *_: model_receipts())
    service, bot = run(scene, day="2026-11-27", verdict="supported", price=32.)
    assert not updates(service, bot)
    at[0] = market("2026-11-28")
    service.maintain(config=config)
    assert service.claim("work") is None
    service, bot = run(scene, day="2026-11-30", verdict="supported", price=32.5)
    assert not updates(service, bot)
    service, bot = run(scene, day="2026-12-01", verdict="contradicted", price=29., evidence_day="2026-11-30")
    assert not updates(service, bot)
    service, bot = run(scene, day="2026-12-02", verdict="contradicted", price=29.)
    message, = updates(service, bot)
    assert "有支持证据（第 1 版）" in message["content"]
    assert "→ 存在反证（第 2 版）" in message["content"] and r"收盘价 29\.0元\/股" in message["content"]
    with service.connect() as db:
        history = db.execute("SELECT state,version,artifact_id FROM bot_close_checks ORDER BY day").fetchall()
    assert [(row["state"], row["version"]) for row in history] == [
        ("baseline", 1), ("unchanged", 1), ("incomplete", None), ("changed", 2),
    ]
    original = service.read_artifact(bot, history[0]["artifact_id"])
    assert original["can_delegate"]
    assert "有支持证据" in original["content"] and "observation-" not in original["content"]
    assert "复查交易日：2026-11-27（上海）" in original["content"] and "收盘价 32.0元/股" in original["content"]
    assert f"#bot-artifact-{original['id']}" in message["content"]
    assert message["metadata"]["artifact_id"] == history[-1]["artifact_id"]
    reopened = BotService(config.data_dir, config.memory_dir)
    reopened.maintain(config=config)
    reopened.flush_outbox()
    assert reopened.claim("work") is None and updates(reopened, bot) == [message]
    assert not (config.data_dir / "paper_trades.jsonl").exists()

    def morning(day):
        with reopened.connect() as db:
            return premarket_activity.render(reopened, db, bot, day)

    previous_link = f"[有支持证据（第 1 版）](#bot-artifact-{original['id']})"
    current_link = f"(#bot-artifact-{history[-1]['artifact_id']})"
    assert "第 1 版" not in morning(date(2026, 12, 2))
    summary = morning(date(2026, 12, 3))
    assert f"{previous_link} → 存在反证（第 2 版）" in summary
    assert current_link in summary and "核验完成 1 项" in summary

    with reopened.connect() as db:
        results = db.execute("SELECT verification FROM bot_close_checks WHERE state IN ('baseline','changed') ORDER BY day").fetchall()
    previous_receipt, current_receipt = (
        config.data_dir / "report_artifacts" / f"{json.loads(row['verification'])['artifact_id']}.json"
        for row in results
    )
    previous_receipt.unlink()
    summary = morning(date(2026, 12, 3))
    assert "上版收盘依据待核实，两版暂无法比较。" in summary
    assert "→" not in summary and previous_link not in summary
    assert current_link in summary and "核验完成 1 项" in summary

    current_receipt.unlink()
    summary = morning(date(2026, 12, 3))
    assert "核验完成 0 项，另有 1 项待核实" in summary
    assert current_link not in summary and "→" not in summary
    assert updates(reopened, bot) == [message]


@pytest.mark.parametrize("variant", ["sample", "preclose", "denied_by_review", "citation_without_fact", "disagreement", "unresolved"])
def test_close_review_preserves_unavailable_evidence_as_incomplete(scene, monkeypatch, variant):
    service, bot, config, _ = scene
    approve(service, bot, ask(service, bot))
    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client",
                        lambda *_: model_receipts(refuse=variant == "denied_by_review", disagree=variant == "disagreement"))
    service, bot = run(scene, day="2026-11-27", verdict="supported", price=32., wrong_reference=variant == "citation_without_fact",
                       unknown="本次委托所需的成交量仍待确认。" if variant == "unresolved" else None,
                       source="sample" if variant == "sample" else "baostock",
                       hour=14 if variant == "preclose" else 0, timeframe="5m" if variant == "preclose" else "1d")
    assert not updates(service, bot)
    with service.connect() as db:
        row, = db.execute("SELECT state,version,verification FROM bot_close_checks").fetchall()
    assert (row["state"], row["version"]) == ("incomplete", None)
    if variant == "sample":
        verification = json.loads(row["verification"])
        assert verification["data"] == "insufficient"
        assert verification["findings"][0]["code"] == "close_sample_evidence"
        assert "样本或模拟行情" in service.snapshot(bot)["work"][0]["outcome"]


def test_close_observation_cannot_be_rebound_after_receipt_order_changes(tmp_path):
    day = "2026-11-27"
    first = bars(day, 32.)
    second = bars(day, 29.)
    choices = close_review.observation_choices(first + second, "scope", day, tmp_path)
    ref = next(ref for ref, fact in choices.items() if fact.metric == "close" and fact.value == "32.0")
    judgment = CloseJudgment(assessment="supported", supporting=[ref])
    reordered = close_review.observation_choices(second + first, "scope", day, tmp_path)
    document, basis = close_review.review_document(judgment, reordered, day)
    assert reordered[ref].value == "32.0"
    assert {f["value"] for f in basis} == {"32.0", "29.0"}
    assert {item.ref for item in document.items} == {f["id"] for f in basis}
    remaining = close_review.observation_choices(second, "scope", day, tmp_path)
    assert close_review.review_document(judgment, remaining, day) == (None, [])


def test_repeated_unavailable_receipts_end_in_incomplete_without_a_message(scene):
    service, bot, config, at = scene
    approve(service, bot, ask(service, bot))
    day = "2026-11-27"
    at[0] = market(day)
    service.maintain(config=config)
    claim = service.claim("work")
    evidence = bars(day, 29., source="sample")
    context = BotRuntimeContext(service, claim)
    context.close_receipts.extend(evidence)
    assert '"已尝试的读取":["get_bars"]' in runtime.build_prompt(context)
    assert '"本次可引用的观察":{}' in runtime.build_prompt(context)
    for _ in range(claim["bot"]["spec"]["budget"]["continuation_limit"] + 1):
        service.checkpoint(claim, evidence)
        claim = service.claim("work")
        assert claim is not None
    service.checkpoint(claim, evidence)
    at[0] = market("2026-11-30", 9, 0)
    reopened = BotService(config.data_dir, config.memory_dir)
    reopened.maintain(config=config)
    reopened.flush_outbox()
    work, = reopened.snapshot(bot)["work"]
    assert work["close_review"]["state"] == "incomplete" and work["close_review"]["version"] is None
    assert not updates(reopened, bot)


def test_duplicate_sample_detection_keeps_new_instruments_and_real_reads_available():
    day = "2026-11-27"
    sample = bars(day, source="sample")
    tool, raw = sample[0]
    new_symbol = [(tool, raw.replace("600519", "000001"))]
    assert close_review.repeated_sample_bars(sample, sample)
    assert not close_review.repeated_sample_bars(sample, sample + new_symbol)
    assert not close_review.repeated_sample_bars(sample, bars(day))


def test_close_review_records_missed_dates_and_fences_ended_responsibility(scene):
    service, bot, config, at = scene
    approve(service, bot, ask(service, bot))
    at[0] = market("2026-11-28")
    service.maintain(config=config)
    assert service.claim("work") is None
    at[0] = market("2026-11-30")
    service.maintain(config=config)
    claim = service.claim("work")
    assert claim
    service.control(bot, ControlInput(action="end_responsibility", target_id=claim["close_review"]["responsibility_id"],
                                      request_id=uuid4().hex, expected_revision=service.get(bot)["revision"]))
    assert not service.valid(claim)
    with pytest.raises(BotError, match="旧结果"):
        service.finish(claim, Action(kind="finish_work", judgment={"assessment": "insufficient", "unknowns": ["无行情"]}))
    at[0] += timedelta(days=1)
    service.maintain(config=config)
    assert service.claim("work") is None
    with service.connect() as db:
        assert db.execute("SELECT state FROM bot_close_checks WHERE day='2026-11-27'").fetchone()[0] == "missed"


def test_close_approval_after_the_cutoff_applies_to_the_next_session(scene):
    service, bot, config, at = scene
    card = ask(service, bot)
    at[0] = market("2026-11-27")
    service.maintain(config=config)
    assert service.claim("work") is None
    approve(service, bot, card)
    service.maintain(config=config)
    assert service.claim("work") is None
    at[0] = market("2026-11-30")
    service.maintain(config=config)
    assert service.claim("work")["close_review"]["day"] == "2026-11-30"


def test_close_threshold_keeps_original_time_and_strict_operator(scene, monkeypatch):
    service, bot, config, _ = scene
    text = "请每个交易日收盘后核对：600519 收盘价严格高于 31 元。判断变化才通知。"
    service.send(bot, MessageInput(request_id=uuid4().hex, content=text))

    monkeypatch.setattr(runtime.AgentLoop, "from_config",
                        classmethod(lambda *_a, **_kw: pytest.fail("已确认范围的复查无需猜测其他触发类型")))
    monkeypatch.setattr(BotExecutor, "_review_user_request", staticmethod(
        lambda _cfg, original, _instructions, _cancelled: {"kind": "close_review"} if original == text else {},
    ))
    BotExecutor(config, service).execute(service.claim("coordinate"))
    pending, = service.snapshot(bot)["attentions"]
    assert pending["payload"]["trigger"] == {"kind": "close_review"}
    assert pending["payload"]["objective"] == text
    with service.connect() as db:
        assert not db.execute("SELECT 1 FROM bot_close_plans").fetchone()


def test_cached_daily_receipt_must_match_the_finalized_source_row(tmp_path, monkeypatch):
    stamp = [market("2026-12-02", 14, 58)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return stamp[0].astimezone(tz)

    monkeypatch.setattr(providers, "datetime", Clock)
    bar = Bar("600519", market("2026-12-02", 0), 32., 32., 32., 32., 1000, source="baostock")
    payload = tool_get_bars(SimpleNamespace(provider=SimpleNamespace(name="cache", get_bars=lambda *_a, **_kw: [bar])),
                            symbol=bar.symbol)
    evidence = EvidenceCatalog.build([("get_bars", payload)], run_scope="cached-close")
    cache = LocalBarCacheProvider(tmp_path / "market_cache")
    cache.write_bars(bar.symbol, "1d", [bar])
    assert not close_review._current_facts(evidence, "2026-12-02", tmp_path)
    stamp[0] = market("2026-12-02")
    cache.write_bars(bar.symbol, "1d", [bar])
    assert any(f.metric == "close" for f in close_review._current_facts(evidence, "2026-12-02", tmp_path))


def test_close_report_preserves_the_original_provider_of_finalized_cached_bars(scene, monkeypatch):
    from hashlib import sha256

    service, bot, config, _ = scene
    approve(service, bot, ask(service, bot))
    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client", lambda *_: model_receipts())
    service, bot = run(scene, day="2026-11-27", verdict="supported", price=32.)
    day = "2026-11-30"

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return market(day).astimezone(tz)

    monkeypatch.setattr(providers, "datetime", Clock)
    bar = Bar("600519", market(day, 0), 29., 29., 29., 29., 1000, source="tencent")
    LocalBarCacheProvider(config.data_dir / "market_cache").write_bars(bar.symbol, "1d", [bar])
    provider = SimpleNamespace(name="cache", get_bars=lambda *_a, **_kw: [bar])
    payload = tool_get_bars(SimpleNamespace(provider=provider), symbol=bar.symbol)
    evidence = [("get_bars", payload)]

    old_fact, = [f for f in EvidenceCatalog.build(evidence, run_scope="before").facts.values() if f.metric == "close"]
    previous_identity = store.encode([old_fact.subject, old_fact.entity, old_fact.account, old_fact.metric,
                                      old_fact.value, old_fact.unit, old_fact.observed_at, "cache", old_fact.timeframe,
                                      json.dumps({"timeframe": "1d", "adjustment": "unadjusted", "adjusted": False})])
    old_ref = "observation-" + sha256(previous_identity.encode()).hexdigest()[:16]
    observed = close_review.offered_observations(evidence, "after", day, config.data_dir)[old_ref]
    assert observed["source"] == "tencent" and observed["retrieval"] == "cache"

    missing = json.loads(payload)
    missing["bars"][0].pop("source")
    assert close_review.offered_observations([("get_bars", json.dumps(missing))], "after", day, config.data_dir) == {}
    missing["bars"][0]["source"] = "akshare"
    assert close_review.offered_observations([("get_bars", json.dumps(missing))], "after", day, config.data_dir) == {}

    reopened, bot = run(scene, day=day, verdict="contradicted", price=29., receipts=evidence)
    message, = updates(reopened, bot)
    assert "tencent · 缓存" in message["content"]
    report = reopened.read_artifact(bot, message["metadata"]["artifact_id"])["content"]
    assert "tencent · 缓存" in report and "；cache）" not in report


def test_late_holiday_is_never_a_missed_close_after_restart(scene, monkeypatch):
    from trade_compass_agent.ops import trading_calendar as calendar

    svc, bot, cfg, at = scene
    at[0] = market("2026-12-31", 17)
    published = calendar._PUBLISHED_HOLIDAYS[2027]
    monkeypatch.setitem(calendar._PUBLISHED_HOLIDAYS, 2027, set())
    approve(svc, bot, ask(svc, bot))
    with svc.connect() as db:
        assert db.execute("SELECT next_due_at FROM bot_close_plans").fetchone()[0].startswith("2027-01-01")
    monkeypatch.setitem(calendar._PUBLISHED_HOLIDAYS, 2027, published)
    svc = BotService(svc.data_dir, svc.memory_dir)
    at[0] = market("2027-01-04", 14)
    svc.maintain(config=cfg)
    assert svc.claim("work") is None
    at[0] = market("2027-01-04")
    svc.maintain(config=cfg)
    svc.maintain(config=cfg)
    assert svc.claim("work")["close_review"]
    with svc.connect() as db:
        assert [row[0] for row in db.execute("SELECT day FROM bot_close_checks")] == ["2027-01-04"]
