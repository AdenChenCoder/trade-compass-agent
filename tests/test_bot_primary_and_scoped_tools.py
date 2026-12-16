from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from trade_compass_agent.bots.models import ControlInput, CreateBot, MessageInput
from trade_compass_agent.bots.scoped_tools import read_watchlists_and_catalysts
from trade_compass_agent.bots.store import BotService
from trade_compass_agent.config import AppConfig
from trade_compass_agent.runtime.market_stack import MarketStack


def test_web_provisions_primary_and_preserves_specialist_history(client, tmp_path):
    svc = BotService(tmp_path / "data", tmp_path / "memory")
    specialist = svc.create(CreateBot(name="研究专员", instructions="研究财报", request_id=uuid4().hex))
    svc.send(specialist["id"], MessageInput(request_id=uuid4().hex, content="既有对话"))
    first = client.get("/api/bots").json()
    primary = first["primary_bot_id"]
    assert primary != specialist["id"]
    assert client.get(f"/api/bots/{primary}").json()["bot"]["spec"]["name"] == "罗盘幕僚"
    assert client.get(f"/api/bots/{specialist['id']}").json()["messages"][0]["content"] == "既有对话"
    svc.control(specialist["id"], ControlInput(action="set_primary", expected_revision=1, request_id=uuid4().hex))
    reopened = client.get("/api/bots").json()
    assert reopened["primary_bot_id"] == specialist["id"]
    assert len(reopened["bots"]) == 2


@pytest.mark.parametrize("scene", ["trading", "premarket", "old_close", "stale", "sample", "adjusted"])
def test_primary_concentration_preserves_account_price_and_coverage(client, tmp_path, monkeypatch, scene):
    from bot_contract_helpers import report_reply
    from trade_compass_agent.bots.context import BotRuntimeContext
    from trade_compass_agent.bots.models import Action
    from trade_compass_agent.bots.runtime import BotExecutor
    from trade_compass_agent.domain import AccountKind, Bar, PaperTrade
    from trade_compass_agent.llm.providers import ChatCompletion
    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    ledger_path = config.data_dir / "paper_trades.jsonl"
    ledger = JsonPaperPortfolio(ledger_path, costs=config.trading_costs)
    for account, symbol, quantity in ((AccountKind.SHORT_STOCK, "000001", 100),
                                      (AccountKind.MID_TERM, "000001", 100),
                                      (AccountKind.MID_TERM, "000002", 100)):
        ledger.record(PaperTrade(symbol=symbol, account=account, side="buy", price=9, quantity=quantity,
                                 timestamp=datetime(2026, 12, 2, 10), reason="验收夹具", trade_id=uuid4().hex))
    original_ledger = ledger_path.read_bytes()
    before_open = scene in {"premarket", "old_close"}
    at = datetime(2026, 12, 3, 8, 50) if before_open else datetime(2026, 12, 3, 10, 5)
    calls = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.replace(tzinfo=tz)

    def get_bars(symbol, *, timeframe, limit):
        calls.append((symbol, timeframe))
        stamp = at - (timedelta(days=2 if scene == "old_close" else 1)
                      if timeframe == "1d" else timedelta(minutes=10 if scene == "stale" else 0))
        source = "sample" if scene == "sample" else "verified-fixture"
        return [Bar(symbol, stamp, 20, 20, 20, 20, 100, adjusted=scene == "adjusted", source=source)]

    monkeypatch.setattr("trade_compass_agent.bots.scoped_tools.datetime", Clock)
    stack = SimpleNamespace(config=config, provider=SimpleNamespace(get_bars=get_bars))
    service = BotService(config.data_dir, config.memory_dir)
    bot = client.get("/api/bots").json()["primary_bot_id"]
    route = f"/api/bots/{bot}"
    prompt = "核对短线账户的平安银行持仓集中度与可用现金。"
    posted = client.post(f"{route}/messages", json={"request_id": uuid4().hex, "content": prompt})
    assert posted.status_code == 202
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="集中度核对", objective=prompt))
    claim = service.claim("work")
    context = BotRuntimeContext(service, claim)
    tool = "bot_read_portfolio_snapshot"
    args = {"account": "short_stock"}
    baseline = json.loads(context.execute(tool, args, stack))
    assert not calls and "concentration" not in baseline
    raw = context.execute(tool, {**args, "include_concentration": True}, stack)
    payload = json.loads(raw)
    assert payload["positions"] == baseline["positions"] and payload["account_balances"] == baseline["account_balances"]
    assert calls == [("000001", "1d" if before_open else "1m")]
    row, = payload["concentration"]
    assert (row["symbol"], row["account"]) == ("000001", "short_stock")
    receipt = (tool, raw)
    catalog = EvidenceCatalog.build([receipt], run_scope=claim["session_id"])
    metrics = [fact for fact in catalog.facts.values() if fact.metric == "account_capital_pct"]
    available = scene in {"trading", "premarket"}
    if available:
        assert row["account_capital_pct"] == 0.67 and row["basis_account_capital"] == 300_000
        metric, = metrics
        assert metric.account == "short_stock" and metric.entity == "000001" and metric.source == "verified-fixture"
        assert metric.observed_at.startswith("2026-12-02" if scene == "premarket" else "2026-12-03")
        assert ("收盘参考价" in metric.display()) == (scene == "premarket")
        calls.clear()
        all_accounts = context.execute(tool, {"include_concentration": True}, stack)
        combined = json.loads(all_accounts)
        assert {item["account"]: item["account_capital_pct"] for item in combined["concentration"]
                if item["symbol"] == "000001"} == {"short_stock": 0.67, "mid_term": 0.5}
        assert len(calls) == 2 and {call[0] for call in calls} == {"000001", "000002"}
        held_count, = [fact for fact in EvidenceCatalog.build([(tool, all_accounts)], run_scope=claim["session_id"]).facts.values()
                       if fact.metric == "position_count"]
        assert (held_count.account, held_count.value, held_count.unit) == ("全部模拟账户", "3", "条")
    else:
        assert row["unavailable"] and not metrics
    service.checkpoint(claim, [receipt], Action(kind="finish_work", text="按回执核对。"))
    coverage_inputs = []

    def review(messages, *, tools, **_kwargs):
        assert tools is None
        request = json.loads(messages[-1].content)
        if scene == "stale" and "audit_items" in request:
            raise ValueError("模拟事实审阅没有返回结构化内容")
        if "coverage_schema" in request:
            coverage_inputs.append(request["report"])
            if not available and scene != "stale":
                return ChatCompletion(content=json.dumps({"missing": [
                    {"kind": "content", "requirement": "短线账户集中度", "reason": row["reason"]},
                ]}))
        return report_reply(messages, metrics={"available_cash", "account_capital_pct"},
                            gap="当前集中度无法核实" if scene == "stale" else None)

    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client",
                        lambda *_: SimpleNamespace(stream_complete=review))
    reopened = BotService(config.data_dir, config.memory_dir)
    BotExecutor(config, reopened).execute(reopened.claim("work"))
    work, = client.get(route).json()["work"]
    if available:
        assert work["state"] == "completed" and "0.67%" in work["outcome"]
    else:
        assert work["state"] != "completed" and row["reason"] in work["outcome"]
        assert coverage_inputs and row["reason"] in coverage_inputs[-1]
    assert "可用现金" in work["outcome"] and "mid_term" not in work["outcome"]
    assert ledger_path.read_bytes() == original_ledger


def test_legacy_tool_choices_do_not_restrict_new_bots(tmp_path):
    from trade_compass_agent.bots.context import BotRuntimeContext
    from trade_compass_agent.bots.models import Action, Capabilities

    service = BotService(tmp_path / "data", tmp_path / "memory")
    bot = service.create(CreateBot(name="账本查阅", instructions="读取模拟账户", request_id=uuid4().hex,
                                   capabilities=Capabilities(portfolio_readonly=True, market_data=False)))["id"]
    service.send(bot, MessageInput(request_id=uuid4().hex, content="请检查账户集中度"))
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="账本查询", objective="核对账户集中度"))
    context = BotRuntimeContext(service, service.claim("work"))
    tool = "bot_read_portfolio_snapshot"
    entry = next(item["function"] for item in context.schemas if item["function"]["name"] == tool)
    assert "include_concentration" in entry["parameters"]["properties"]
    assert "get_bars" in context.allowed_tools


def test_shared_tools_upgrade_keeps_bot_history_and_old_revision(client, monkeypatch, tmp_path):
    from trade_compass_agent.bots.models import Capabilities, primary_capabilities
    from trade_compass_agent.bots.store import encode
    from trade_compass_agent.web import bots_api

    service = BotService(tmp_path / "data", tmp_path / "memory")
    bot = service.create(CreateBot(name="旧 Bot", instructions="跟踪公告", request_id=uuid4().hex))
    bot_id = bot["id"]
    service.send(bot_id, MessageInput(request_id=uuid4().hex, content="保留这条消息"))
    history = service.snapshot(bot_id)["messages"]
    old_spec = {**bot["spec"], "capabilities": Capabilities(market_data=False).model_dump()}
    with service.connect(write=True) as db:
        db.execute("UPDATE bots SET spec=? WHERE id=?", (encode(old_spec), bot_id))
        db.execute("UPDATE bot_revisions SET snapshot=? WHERE bot_id=? AND revision=1", (encode({**bot, "spec": old_spec}), bot_id))
        db.execute("DELETE FROM bot_schema WHERE version=4")

    reopened = BotService(service.data_dir, service.memory_dir)
    monkeypatch.setattr(bots_api, "service", lambda: reopened)
    route = f"/api/bots/{bot_id}"
    view = client.get(route).json()
    assert view["messages"] == history
    assert view["bot"]["spec"]["capabilities"] == primary_capabilities().model_dump()
    assert view["bot"]["revision"] == 2
    with reopened.connect() as db:
        assert json.loads(db.execute("SELECT snapshot FROM bot_revisions WHERE bot_id=? AND revision=1", (bot_id,)).fetchone()[0])["spec"] == old_spec
    saved = client.patch(route, json={**old_spec, "expected_revision": 2, "request_id": uuid4().hex})
    assert saved.status_code == 200
    assert saved.json()["spec"]["capabilities"] == primary_capabilities().model_dump()
    assert BotService(service.data_dir, service.memory_dir).get(bot_id)["revision"] == 3


@pytest.mark.parametrize("replaced_account", [False, True])
@pytest.mark.parametrize("explicit_finish", [False, True])
def test_scoped_empty_positions_are_distinct_from_other_accounts_and_unreadable_ledgers(
    client, tmp_path, monkeypatch, replaced_account, explicit_finish,
):
    from bot_contract_helpers import report_reply
    from trade_compass_agent.bots.context import BotRuntimeContext
    from trade_compass_agent.bots.models import Action
    from trade_compass_agent.bots.runtime import BotExecutor
    from trade_compass_agent.domain import AccountKind, PaperTrade
    from trade_compass_agent.llm.providers import ChatCompletion
    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.portfolio.accounts import AccountStore
    from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    ledger_path = config.data_dir / "paper_trades.jsonl"
    accounts = AccountStore(config.data_dir / "accounts.json")
    accounts.update("short_stock", name="短线[稳健]")
    accounts.update("mid_term", name="中长线策略")
    paper = JsonPaperPortfolio(ledger_path, costs=config.trading_costs)
    paper.record(PaperTrade(symbol="000001", account=AccountKind.MID_TERM, side="buy", price=10, quantity=100,
                            timestamp=datetime(2026, 12, 2, 10), reason="中线持仓", trade_id=uuid4().hex))
    original = ledger_path.read_bytes()
    service = BotService(config.data_dir, config.memory_dir)
    bot = client.get("/api/bots").json()["primary_bot_id"]
    route = f"/api/bots/{bot}"
    prompt = "只核对短线模拟账户的持仓记录数和可用现金。"
    assert client.post(f"{route}/messages", json={"request_id": uuid4().hex, "content": prompt}).status_code == 202
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="核对短线持仓", objective=prompt))
    claim = service.claim("work")
    context = BotRuntimeContext(service, claim)
    stack = SimpleNamespace(config=config)
    tool = "bot_read_portfolio_snapshot"
    scoped = context.execute(tool, {"account": "short_stock"}, stack)
    assert json.loads(scoped)["positions"] == []
    combined = context.execute(tool, {}, stack)
    assert len(json.loads(combined)["positions"]) == 1

    def count(receipt):
        return [f for f in EvidenceCatalog.build([(tool, receipt)], run_scope=claim["session_id"]).facts.values()
                if f.metric == "position_count"]

    short, = count(scoped)
    total, = count(combined)
    assert (short.account, short.value, short.unit) == ("short_stock", "0", "条")
    assert (total.account, total.value) == ("全部模拟账户", "1")
    assert short.display().startswith("short_stock：持仓记录数 0条")
    assert "（上海）；本机模拟账本" in short.display()
    assert total.display().startswith("全部模拟账户：持仓记录数 1条")
    combined_facts = EvidenceCatalog.build([(tool, combined)], run_scope=claim["session_id"]).facts.values()
    mid_qty, = [fact for fact in combined_facts if fact.account == "mid_term" and fact.metric == "quantity"]
    assert mid_qty.display().startswith("000001 · mid_term：数量 100股")
    cash, = [fact for fact in combined_facts if fact.account == "short_stock" and fact.metric == "available_cash"]
    assert cash.display().startswith("short_stock：可用现金")
    assert "（上海）；本机模拟账本" in cash.display()
    assert all(name not in scoped and name not in combined for name in ("短线[稳健]", "中长线策略"))
    legacy = json.loads(scoped)
    legacy.pop("position_count")
    old, = count(json.dumps(legacy))
    assert (old.account, old.value, old.pointer) == (short.account, short.value, "/positions")
    assert count(json.dumps({**legacy, "filtered_account": "short_stock", "positions": json.loads(combined)["positions"]})) == []
    assert count(json.dumps({**legacy, "position_count": 1})) == []
    assert count(json.dumps({**legacy, "positions": None})) == []
    assert count(json.dumps({**legacy, "data_status": "unavailable"})) == []

    if replaced_account:
        saved = json.loads(scoped)
        saved["account_balances"][0]["id"] = "previous-account-id"
        scoped = json.dumps(saved)
    draft = "已核对短线持仓与现金。"
    action = Action(kind="finish_work", text=draft) if explicit_finish else None
    service.checkpoint(claim, [(tool, scoped)], action)
    tasks = []

    def review(messages, **_):
        assert all(name not in str(message.content) for message in messages for name in ("短线[稳健]", "中长线策略"))
        try:
            payload = json.loads(messages[-1].content)
        except (TypeError, ValueError):
            return ChatCompletion(content=draft)
        if "schema" in payload or "coverage_schema" in payload:
            tasks.append(payload["task"])
        return report_reply(messages, metrics={"available_cash", "position_count"})

    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client",
                        lambda *_: SimpleNamespace(stream_complete=review))
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client",
                        lambda *_: SimpleNamespace(stream_complete=review))
    reopened = BotService(config.data_dir, config.memory_dir)
    BotExecutor(config, reopened).execute(reopened.claim("work"))
    view = client.get(route).json()
    work, = view["work"]
    assert work["state"] == "completed" and "持仓记录数 0条" in work["outcome"] and "可用现金" in work["outcome"]
    assert any(row["content"] == work["outcome"] for row in view["messages"])
    assert (r"短线\[稳健\]" in work["outcome"]) is not replaced_account
    assert ("short_stock" in work["outcome"]) is replaced_account
    assert "本机模拟账本" in work["outcome"]
    assert all(term not in work["outcome"] for term in ("mid_term", tool))
    assert ledger_path.read_bytes() == original
    assert tasks and all([row["content"] for row in json.loads(task)["instructions"]] == [prompt] for task in tasks)

    ledger_path.write_bytes(original + b"{broken}\n")
    with pytest.raises(ValueError):
        context.execute(tool, {"account": "short_stock"}, stack)


def test_catalyst_adapter_reads_real_artifact_path_with_time_and_symbol_scope(tmp_path):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    stack = MarketStack.from_config(config)
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    root = config.data_dir / "catalysts"
    root.mkdir(parents=True)
    events = [
        {"event_date": today.isoformat(), "symbol": "000001", "event_id": "target",
         "name": "平安银行", "summary": "定期报告登记"},
        {"event_date": today.isoformat(), "symbol": "000002", "event_id": "another"},
        {"event_date": (today + timedelta(days=4)).isoformat(), "symbol": "000001", "event_id": "too-late"},
    ]
    (root / f"{today}.jsonl").write_text(json.dumps({"as_of": today.isoformat(), "events": events}) + "\n")
    value = json.loads(read_watchlists_and_catalysts(stack, symbols=["000001"], horizon_days=2))
    assert value["catalyst_calendar_available"]
    event, = value["catalysts"]
    assert event["event_id"] == "target" and event["summary"] == "定期报告登记"
    assert event["security_name"] == "平安银行" and "name" not in event


def test_catalyst_evidence_keeps_event_date_and_calendar_coverage_separate(tmp_path):
    from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog
    from trade_compass_agent.runtime.workflows.engine import run_workflow_asset_by_id

    cfg = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    stack = MarketStack.from_config(cfg)
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    due = (today + timedelta(days=2)).isoformat()

    def facts():
        value = read_watchlists_and_catalysts(stack, symbols=["000001"], horizon_days=3)
        catalog = EvidenceCatalog.build([("bot_read_watchlists_and_catalysts", value)], run_scope="catalyst-consumer")
        return list(catalog.facts.values())

    before = facts()
    run_workflow_asset_by_id("catalyst_calendar_cn", {
        "as_of": today.isoformat(), "horizon_days": 3, "events": [
            {"symbol": "000001", "event_date": due, "event_type": "earnings",
             "summary": "定期报告登记", "source_refs": ["本地测试公告"]},
            {"symbol": "000002", "event_date": due, "event_type": "earnings",
             "summary": "定期报告登记", "source_refs": ["另一只证券公告"]},
        ],
    }, config=cfg)
    event, = [fact for fact in facts() if fact.metric == "summary"]
    assert event.observed_at == due and event.entity == "000001" and event.value == "定期报告登记"
    assert json.loads(event.scope)["calendar_as_of"] == today.isoformat()
    assert json.loads(event.scope)["source_refs"] == ["本地测试公告"]
    coverage, = [fact for fact in before if fact.metric == "catalyst_calendar_coverage"]
    assert coverage.kind == "status" and "暂无可查" in coverage.value
    stock, = [fact for fact in before if fact.label == "自选股票代码" and fact.value == "000001"]
    assert "自选设置" in stock.display()


def test_resumed_work_can_see_a_confirmed_missing_calendar_receipt(tmp_path):
    from trade_compass_agent.bots.context import BotRuntimeContext
    from trade_compass_agent.bots.models import Action
    from trade_compass_agent.bots.runtime import _restore_evidence_reads, build_prompt

    cfg = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    service = BotService(cfg.data_dir, cfg.memory_dir)
    bot = service.ensure_primary_bot()
    prompt = "列出自选股票，并核对本地催化日历。没有日历时直接说明。"
    service.send(bot, MessageInput(request_id=uuid4().hex, content=prompt))
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="核对本机资料", objective=prompt))
    work = service.claim("work")
    name = "bot_read_watchlists_and_catalysts"
    read = BotRuntimeContext(service, work).execute(name, {}, MarketStack.from_config(cfg))
    assert not json.loads(read)["catalyst_calendar_available"]
    service.checkpoint(work, [(name, read)])

    reopened = BotService(cfg.data_dir, cfg.memory_dir)
    following = reopened.claim("work")
    assert following["work"]["id"] == work["work"]["id"]
    context = BotRuntimeContext(reopened, following)
    checkpoint = reopened.execution_checkpoint(following)
    checkpoint["evidence"] = _restore_evidence_reads(context, checkpoint["evidence"])
    resumed = build_prompt(context, checkpoint)
    assert "当前尚无已生成的本地催化日历记录" in resumed and "600519" in resumed
    assert following["taint"] == "internal"


def test_worker_reply_enters_the_report_review_checkpoint(tmp_path):
    from trade_compass_agent.bots.context import BotRuntimeContext
    from trade_compass_agent.bots.models import Action

    service = BotService(tmp_path / "data", tmp_path / "memory")
    primary = service.ensure_primary_bot()
    service.send(primary, MessageInput(request_id=uuid4().hex, content="读取持仓"))
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="读取持仓", objective="读取持仓"))
    claim = service.claim("work")
    runtime = BotRuntimeContext(service, claim)
    result = json.loads(runtime.execute("bot_decide", {"kind": "reply", "text": "这是一份待核验的回复。"}, None))
    assert result == {"state": "proposed", "kind": "finish_work"}
    service.checkpoint(claim, [], runtime.action)
    assert not service.snapshot(primary)["artifacts"]
    assert all("待核验的回复" not in message["content"] for message in service.snapshot(primary)["messages"])
    review = service.claim("work")
    checkpoint = service.execution_checkpoint(review)
    assert checkpoint["stage"] == "review"
    assert checkpoint["action"]["kind"] == "finish_work"


def test_new_work_uses_store_allocated_identity(tmp_path):
    from trade_compass_agent.bots.models import Action

    service = BotService(tmp_path / "data", tmp_path / "memory")
    primary = service.ensure_primary_bot()
    service.send(primary, MessageInput(request_id=uuid4().hex, content="读取持仓和可用现金"))
    service.finish(service.claim("coordinate"), Action(
        kind="start_work", work_id="null", title="读取持仓与现金", objective="读取账本",
    ))
    work = service.snapshot(primary)["work"]
    assert len(work) == 1
    assert len(work[0]["id"]) == 32
    assert work[0]["objective"] == "读取持仓和可用现金"



def test_primary_coordinator_receives_history_without_research_figures(tmp_path):
    from trade_compass_agent.bots.context import BotRuntimeContext
    from trade_compass_agent.bots.models import Action
    from trade_compass_agent.bots.runtime import build_prompt

    service = BotService(tmp_path / "data", tmp_path / "memory")
    primary = service.ensure_primary_bot()
    service.send(primary, MessageInput(request_id=uuid4().hex, content="查账户"))
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="查账", objective="读取账本"))
    service.finish(service.claim("work"), Action(kind="finish_work", text="旧结果持仓为 432100 股。"),
                   verification={"execution": "completed", "report": "complete"})
    service.send(primary, MessageInput(request_id=uuid4().hex, content="更新当前持仓"))
    coordinator = service.claim("coordinate")
    assert "432100" in str(service.snapshot(primary)["messages"])
    prompt = build_prompt(BotRuntimeContext(service, coordinator))
    assert "432100" not in prompt
    assert "更新当前持仓" in prompt


@pytest.mark.parametrize("structured_reply", [False, True])
def test_coordination_reply_cannot_substitute_for_a_requested_order_card(tmp_path, monkeypatch, structured_reply):
    from types import SimpleNamespace
    from trade_compass_agent.bots.runtime import BotExecutor
    from trade_compass_agent.runtime.loop import AgentLoop
    from trade_compass_agent.runtime.types import TurnResponse

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    service = BotService(config.data_dir, config.memory_dir)
    primary = service.ensure_primary_bot()
    service.send(primary, MessageInput(request_id=uuid4().hex, content="请拟定模拟账户订单卡"))
    def coordinator(*args, bot_context, **kwargs):
        def run_turn(*args, **kwargs):
            text = "已经出卡，请确认"
            if structured_reply:
                bot_context.execute("bot_decide", {"kind": "reply", "text": text}, None)
            return TurnResponse("stub", text)

        return SimpleNamespace(run_turn=run_turn)

    monkeypatch.setattr(AgentLoop, "from_config", coordinator)
    decisions = iter((
        {"kind": "start_work"},
        {"kind": "operation", "quote": "请拟定模拟账户订单卡"},
    ))
    monkeypatch.setattr(BotExecutor, "_review_user_request", staticmethod(lambda *_: next(decisions)))
    BotExecutor(config, service).execute(service.claim("coordinate"))
    snapshot = service.snapshot(primary)
    assert snapshot["attentions"] == []
    work, = snapshot["work"]
    assert work["objective"] == "请拟定模拟账户订单卡" and work["state"] == "queued"
    assert all("已经出卡" not in message["content"] for message in snapshot["messages"])


def test_watch_resume_check_preserves_cross_owner_upgrades(tmp_path):
    from trade_compass_agent.bots.store import BotError

    roots = tmp_path / "data", tmp_path / "memory"
    other = BotService(*roots, owner_id="other")
    bot = other.ensure_primary_bot()
    other.send(bot, MessageInput(request_id=uuid4().hex, content="保留原账户的研究记录"))
    history = other.snapshot(bot)["messages"]
    with other.connect(write=True) as db:
        db.execute("UPDATE bots SET spec=json_set(spec,'$.capabilities.market_data',json('false')) WHERE id=?", (bot,))
        db.execute("DELETE FROM bot_schema WHERE version=4")

    local = BotService(*roots)
    with pytest.raises(BotError) as error:
        local.snapshot(bot)
    assert error.value.code == "not_found"
    reopened = BotService(*roots, owner_id="other")
    assert reopened.snapshot(bot)["messages"] == history
    assert reopened.get(bot)["spec"]["capabilities"]["market_data"]
    assert reopened.get(bot)["revision"] == 2
