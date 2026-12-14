from datetime import datetime, timedelta
from decimal import Decimal
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from bot_contract_helpers import report_facts, report_reply
from test_mobile_pwa import HEADERS, pair_browser, pwa as pwa

from trade_compass_agent.bots.context import BotRuntimeContext
from trade_compass_agent.bots.labs import create_lab, lab_ledger_path, read_labs, trade_lab
from trade_compass_agent.bots.models import Action, ControlInput, MessageInput
from trade_compass_agent.bots.runtime import BotExecutor
from trade_compass_agent.bots.store import BotError, BotService, encode
from trade_compass_agent.config import AppConfig
from trade_compass_agent.data.suspensions import SuspensionListing, SuspensionNotice
from trade_compass_agent.domain import Bar
from trade_compass_agent.llm.providers import ChatCompletion
from trade_compass_agent.portfolio.simulator import JsonPaperPortfolio
from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog
from trade_compass_agent.runtime.tools import portfolio


def test_lab_trading_isolated_and_archived_at_commit(tmp_path, monkeypatch):
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    service = BotService(config.data_dir, config.memory_dir)
    bot_id = service.ensure_primary_bot()
    service.send(bot_id, MessageInput(request_id=uuid4().hex, content="用独立模拟仓验证假设"))
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="验证假设", objective="用独立模拟仓验证假设"))
    claim = service.claim("work")
    args = {"name": "研究仓", "hypothesis": "模拟验证", "initial_capital": 1100}
    clock = SimpleNamespace(value=datetime(2030, 6, 3, 10, 5), source="fixture")
    monkeypatch.setattr(portfolio, "_market_now", lambda: clock.value)

    def bars(symbol, timeframe, **_):
        stamp = clock.value if timeframe == "1m" else clock.value - timedelta(days=3)
        return [Bar(symbol, stamp, 10, 10, 10, 10, 100, source=clock.source)]

    stack = SimpleNamespace(config=config, provider=SimpleNamespace(get_bars=bars))
    assert "bot_trade_lab" in BotRuntimeContext(service, claim).allowed_tools
    external = {**claim, "taint": "external"}
    assert "bot_trade_lab" not in BotRuntimeContext(service, external).allowed_tools
    with pytest.raises(BotError):
        create_lab(service, external, args)
    created = create_lab(service, claim, args)
    other = create_lab(service, claim, {**args, "name": "对照仓"})
    lab_id = created["lab_id"]
    tx = {"lab_id": lab_id, "symbol": "000001", "side": "buy", "quantity": 100, "reason": "验收固定情景"}

    def trading_status(venue, day, *, symbol, **_kwargs):
        from zoneinfo import ZoneInfo

        start = datetime.combine(day, datetime.strptime("09:30", "%H:%M").time(), ZoneInfo("Asia/Shanghai"))
        url = "https://www.szse.cn/disclosure/memo/index.html"
        return SuspensionListing(venue, day, url, (SuspensionNotice(venue, symbol, start, None, day, url),), ())

    stack.suspension_reader = trading_status
    halted = trade_lab(service, claim, stack, tx)
    assert halted["trade_rejected"] and halted["code"] == "security_suspended"
    assert halted["suspension"]["symbol"] == "000001" and read_labs(service, bot_id, lab_id=lab_id)["trade_count"] == 0
    stack.suspension_reader = None
    bought = trade_lab(service, claim, stack, tx)
    assert bought["status"] == "executed"
    assert 0 < bought["available_cash_after"] < 100
    assert trade_lab(service, claim, stack, tx)["code"] == "insufficient_funds"
    assert trade_lab(service, claim, stack, {**tx, "side": "sell"})["trade_rejected"]
    clock.value += timedelta(days=1)
    sold = trade_lab(service, claim, stack, {**tx, "side": "sell"})
    assert sold["status"] == "executed"
    snapshot = read_labs(service, bot_id, lab_id=lab_id)
    assert snapshot["trade_count"] == 2
    catalog = EvidenceCatalog.build([("bot_read_lab", encode(snapshot))], run_scope="historical-lab")
    for index, (fill, direction) in enumerate(((sold, "卖出"), (bought, "买入"))):
        prefix = f"/recent_trades/{index}/"
        facts = {fact.metric: fact for fact in catalog.facts.values() if fact.pointer.startswith(prefix)}
        assert facts["trade_id"].value == fill["trade_id"]
        assert facts["side"].value == direction
        assert facts["price"].normalize_quantity(Decimal(10), "元/股") == Decimal(10)
        assert facts["price"].normalize_quantity(Decimal(10), "元/份") is None
        assert facts["quantity"].value == "100" and facts["quantity"].unit == "股"
        assert all(fact.observed_at == fill["timestamp"] and json.loads(fact.scope)["trade_id"] == fill["trade_id"]
                   for fact in facts.values())
        assert "fee" not in facts
    assert read_labs(service, bot_id, lab_id=other["lab_id"])["trade_count"] == 0
    assert not (config.data_dir / "paper_trades.jsonl").exists()
    assert not (config.data_dir / "accounts.json").exists()

    service.control(bot_id, ControlInput(request_id=uuid4().hex, expected_revision=1,
                                         action="archive_lab", target_id=lab_id))
    reopened = BotService(config.data_dir, config.memory_dir)
    assert read_labs(reopened, bot_id, lab_id=lab_id)["state"] == "archived"
    with pytest.raises(BotError, match="已归档"):
        trade_lab(reopened, claim, stack, tx)


@pytest.mark.parametrize("interrupted_at", ["before_append", "after_append", "after_receipt"])
def test_reopening_an_interrupted_lab_trade_does_not_queue_another_trade(pwa, monkeypatch, interrupted_at):
    config, _, _, phone, web = pwa
    bot = web.get("/api/bots").json()["primary_bot_id"]
    route = f"/bots/{bot}"
    pair_browser(pwa)
    prompt = "只在独立实验仓买入一次 510300 的100份。"
    assert web.post(f"/api{route}/messages", json={"request_id": uuid4().hex, "content": prompt}).status_code == 202
    service = BotService(config.data_dir, config.memory_dir)
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="实验仓拟单", objective=prompt))
    claim = service.claim("work")
    work = claim["work"]
    lab = create_lab(service, claim, {"name": "实验仓", "hypothesis": "只核对一次成交"})
    args = {"lab_id": lab["lab_id"], "symbol": "510300", "side": "buy", "quantity": 100, "reason": prompt}
    stamp = datetime(2030, 6, 3, 10, 5)
    monkeypatch.setattr(portfolio, "_market_now", lambda: stamp)

    def bars(symbol, timeframe, **_):
        at = stamp if timeframe == "1m" else stamp - timedelta(days=3)
        return [Bar(symbol, at, 1.311, 1.311, 1.311, 1.311, 1000, source="frozen-test")]

    stack = SimpleNamespace(config=config, provider=SimpleNamespace(get_bars=bars))
    original_record = JsonPaperPortfolio.record

    def interrupt(self, *args, **kwargs):
        if interrupted_at == "after_append":
            original_record(self, *args, **kwargs)
        raise SystemExit(interrupted_at)

    if interrupted_at == "after_receipt":
        assert trade_lab(service, claim, stack, args)["status"] == "executed"
    else:
        with monkeypatch.context() as fault:
            fault.setattr(JsonPaperPortfolio, "record", interrupt)
            with pytest.raises(SystemExit, match=interrupted_at):
                trade_lab(service, claim, stack, args)
    ledger = lab_ledger_path(config.data_dir, bot, lab["lab_id"])
    committed = ledger.read_bytes() if ledger.exists() else None
    fills = JsonPaperPortfolio(ledger).trades
    count = 0 if interrupted_at == "before_append" else 1
    assert len(fills) == count
    with service.connect(write=True) as db:
        db.execute("UPDATE bot_runs SET lease_until=? WHERE run_id=?", ("2000-01-01T00:00:00+00:00", claim["run_id"]))
        operation, = db.execute("SELECT * FROM bot_operations WHERE run_id=? AND tool='bot_trade_lab'", (claim["run_id"],))
        identity = json.loads(operation["receipt"])
    assert operation["state"] == ("completed" if interrupted_at == "after_receipt" else "unknown")
    assert identity["lab_id"] == lab["lab_id"]
    if fills:
        assert identity["trade_id"] == fills[0].trade_id
    restarted = BotService(config.data_dir, config.memory_dir)
    restarted.maintain(automatic=False, config=config)
    for action in ("pause_all", "resume_all"):
        revision = web.get(f"/api{route}").json()["bot"]["revision"]
        response = web.post(f"/api{route}/control", json={
            "action": action, "expected_revision": revision, "request_id": uuid4().hex,
        })
        assert response.status_code == 200, response.text
    desktop = web.get(f"/api{route}").json()
    mobile = phone.get(f"/mobile/v1{route}", headers=HEADERS).json()
    assert desktop["work"] == mobile["work"]
    assert desktop["labs"][0]["trade_count"] == mobile["labs"][0]["trade_count"] == count
    assert desktop["work"][0]["state"] == "paused"
    assert "核对原流水" in desktop["work"][0]["outcome"]
    assert restarted.claim("work", work_id=work["id"]) is None
    response = phone.post(f"/mobile/v1{route}/control", headers=HEADERS, json={
        "action": "resume_work", "target_id": work["id"], "expected_revision": mobile["bot"]["revision"],
        "request_id": uuid4().hex,
    })
    assert response.status_code == 200
    resumed = restarted.claim("work", work_id=work["id"])
    context = BotRuntimeContext(restarted, resumed)
    assert context.allowed_tools == {"bot_read_lab", "bot_decide"}
    with pytest.raises(BotError, match="核对原实验仓流水"):
        trade_lab(restarted, resumed, stack, args)
    with pytest.raises(BotError, match="所属的实验仓"):
        context.execute("bot_read_lab", {}, stack)
    snapshot = json.loads(context.execute("bot_read_lab", {"lab_id": lab["lab_id"]}, stack))
    assert len(snapshot["recent_trades"]) == count
    assert snapshot["unconfirmed_trade_ids"] == ([] if count else [identity["trade_id"]])
    if count:
        assert snapshot["recent_trades"][0]["trade_id"] == identity["trade_id"]
    restarted.checkpoint(resumed, [("bot_read_lab", encode(snapshot))])
    continuation = restarted.claim("work", work_id=work["id"])
    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client",
                        lambda *_: SimpleNamespace(stream_complete=lambda messages, **_: report_reply(messages)))
    monkeypatch.setattr(BotRuntimeContext, "execute", lambda *_: pytest.fail("应直接使用已保存的只读回执"))
    BotExecutor(config, restarted).execute(continuation)
    desktop = web.get(f"/api{route}").json()
    mobile = phone.get(f"/mobile/v1{route}", headers=HEADERS).json()
    assert desktop["work"] == mobile["work"] and desktop["messages"] == mobile["messages"]
    final, = desktop["work"]
    assert final["state"] == "completed" and identity["trade_id"] in final["outcome"]
    run = next(row for row in desktop["runs"] if row["run_id"] == continuation["run_id"])
    assert run["status"] == ("completed" if count else "degraded")
    if count:
        assert "100份" in final["outcome"] and "1.311元/份" in final["outcome"]
    else:
        assert "未能从原实验仓流水核实" in final["outcome"] and "1.311元/份" not in final["outcome"]
    assert (ledger.read_bytes() if ledger.exists() else None) == committed
    assert not (config.data_dir / "paper_trades.jsonl").exists()
    assert not (config.data_dir / "accounts.json").exists()


@pytest.mark.parametrize("scenario", ["ordinary", "receipt", "unmet", "attachment", "mixed_sources", "unconfirmed", "etf"])
def test_lab_report_keeps_the_original_receipt_and_source_contract(pwa, monkeypatch, scenario):
    config, _, _, phone, web = pwa
    bot = web.get("/api/bots").json()["primary_bot_id"]
    route = f"/bots/{bot}"
    symbol, unit = ("510300", "份") if scenario == "etf" else ("000001", "股")
    prompt = f"只在独立实验仓买入 {symbol} 的 100 {unit}，报告成交数量和价格。"
    if scenario == "unmet":
        prompt += "一并提供上月每个交易日的净值。"
    body = {"request_id": uuid4().hex, "content": prompt}
    if scenario == "attachment":
        body["sources"] = [{"name": "策略原件", "content": "这份原件要求复核试验结论。"}]
        body["content"] += " 结合策略原件形成结构化研究。"
    posted = web.post(f"/api{route}/messages", json=body)
    assert posted.status_code == 202
    service = BotService(config.data_dir, config.memory_dir)
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="实验仓验证", objective=prompt))
    claim = service.claim("work")
    assert claim
    work = claim["work"]
    stamp = datetime(2030, 6, 3, 10, 5)
    monkeypatch.setattr(portfolio, "_market_now", lambda: stamp)

    def bars(symbol, timeframe, **_):
        at = stamp if timeframe == "1m" else stamp - timedelta(days=3)
        return [Bar(symbol, at, 10, 10, 10, 10, 1000, source="frozen-test")]

    stack = SimpleNamespace(config=config, provider=SimpleNamespace(get_bars=bars))
    lab = create_lab(service, claim, {"name": "独立实验仓", "hypothesis": "账本隔离验证"})
    fill = trade_lab(service, claim, stack, {
        "lab_id": lab["lab_id"], "symbol": symbol, "side": "buy", "quantity": 100, "reason": "核对独立账本",
    })
    assert fill["status"] == "executed"
    ledger = lab_ledger_path(config.data_dir, bot, lab["lab_id"])
    original = ledger.read_bytes()
    claims = [{"id": "proposal", "source_id": "invented-receipt-id", "quote": "未登记的研究引文",
               "statement": "未登记的研究引文", "reason": "需要查验原件",
               "assessment": "insufficient", "testability": "needs_definition"}]
    if scenario == "mixed_sources":
        claims.append({**claims[0], "id": "authorized-claim", "source_id": posted.json()["source_ids"][0], "quote": prompt})
    draft = Action(kind="finish_work", work_id=work["id"], text=f"实验仓成交价10元，成交100{unit}。",
                   study={"title": "实验仓资料草稿", "claims": claims} if scenario not in {"ordinary", "etf"} else None)
    evidence = [("bot_create_lab", encode(lab)), ("bot_trade_lab", encode(fill))]
    if scenario == "unconfirmed":
        evidence[1] = ("bot_trade_lab", encode({**fill, "quantity": 200}))
    service.checkpoint(claim, evidence, draft)
    pair_browser(pwa)
    restarted = BotService(config.data_dir, config.memory_dir)
    if scenario not in {"ordinary", "etf"}:
        for _ in range(2):
            attempt = service.claim("work", work_id=work["id"])
            assert attempt and service.execution_checkpoint(attempt)["stage"] == "review"
            service.fail(attempt, "旧版报告缺少资料原件", cause="BotError:not_found", stage="review")
            with service.connect(write=True) as db:
                db.execute("UPDATE bot_runs SET retry_after=? WHERE run_id=? AND retry_after IS NOT NULL",
                           ("2000-01-01T00:00:00+00:00", attempt["run_id"]))
        assert service.snapshot(bot)["work"][0]["state"] == "failed"
        outcome = phone.post(f"/mobile/v1{route}/control", headers=HEADERS, json={
            "action": "resume_work", "target_id": work["id"], "expected_revision": work["revision"], "request_id": uuid4().hex,
        })
        assert outcome.status_code == 200
    resumed = restarted.claim("work", work_id=work["id"])
    assert resumed and restarted.execution_checkpoint(resumed)["stage"] == "review"
    requests = []
    audit_observation = scenario in {"ordinary", "receipt", "etf"}
    malformed_value = "100" if scenario == "etf" else "[成交数量]"
    malformed_inference = f"该回执显示已成交{malformed_value}股。"

    def read_only_review(messages, *, tools, **_kwargs):
        assert tools is None
        payload = json.loads(messages[-1].content)
        requests.append(payload)
        if "coverage_schema" in payload and scenario == "unmet":
            return ChatCompletion(content=json.dumps({"missing": [{"kind": "content", "requirement": "上月每日净值",
                                                                   "reason": "缺少上月每日净值"}]}))
        if audit_observation and "extraction_items" in payload:
            return ChatCompletion(content=json.dumps({"rows": [
                {"id": item["id"], "numbers": [{"statement": item["text"], "value": malformed_value,
                                                 "unit": "股", "assertion": {"type": "value"}}]}
                for item in payload["extraction_items"]
            ]}))
        if audit_observation and "audit_items" in payload:
            quantity_ref = next(fact["id"] for fact in report_facts(payload) if fact["metric"] == "quantity")
            return ChatCompletion(content=json.dumps({"reviews": [
                {"id": item["id"],
                 "claims": [{"id": "quantity", "statement": item["text"], "kind": "observation",
                             "refs": [quantity_ref], "verdict": "supported", "reason": ""}],
                 "number_checks": [{"number_id": f"{item['id']}/number/0",
                                    "binding": {"type": "fact", "ref": quantity_ref, "field": "value",
                                                "representation": "direct"}}]}
                for item in payload["audit_items"]
            ]}))
        response = report_reply(messages, metrics={"lab_id", "quantity", "price", "side", "trade_id"},
                                inference=malformed_inference if audit_observation else None)
        assert response is not None
        return response

    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client",
                        lambda *_: SimpleNamespace(stream_complete=read_only_review))
    monkeypatch.setattr(BotRuntimeContext, "execute", lambda *_: pytest.fail("报告恢复不得再次执行工具"))
    BotExecutor(config, restarted).execute(resumed)
    desktop = web.get(f"/api{route}").json()
    mobile = phone.get(f"/mobile/v1{route}", headers=HEADERS).json()
    assert desktop["work"] == mobile["work"] and desktop["messages"] == mobile["messages"]
    assert desktop["artifacts"] == []
    assert desktop["labs"][0]["trade_count"] == 1 and ledger.read_bytes() == original
    if scenario == "etf":
        assert fill["quantity_unit"] == "份"
        assert desktop["labs"][0]["positions"][0]["quantity_unit"] == "份"
        assert desktop["labs"][0]["recent_trades"][0]["quantity_unit"] == "份"
        assert mobile["labs"][0]["positions"] == desktop["labs"][0]["positions"]
        legacy_receipt = encode({key: value for key, value in fill.items() if key != "quantity_unit"})
        catalog = EvidenceCatalog.build([("bot_trade_lab", legacy_receipt)], run_scope="old-receipt")
        facts = {fact.metric: fact for fact in catalog.facts.values()}
        assert catalog.receipts[0]["result"] == legacy_receipt
        assert facts["quantity"].normalize_quantity(Decimal(100), "份") == Decimal(100)
        assert facts["quantity"].normalize_quantity(Decimal(100), "股") is None
        assert facts["price"].normalize_quantity(Decimal(10), "元/份") == Decimal(10)
        assert facts["price"].normalize_quantity(Decimal(10), "元/股") is None
    assert not (config.data_dir / "paper_trades.jsonl").exists()
    assert desktop["work"][0]["state"] == ("completed" if audit_observation else "failed")
    with restarted.connect() as db:
        assert db.execute("SELECT count(*) FROM bot_operations WHERE tool='bot_trade_lab'").fetchone()[0] == 1
        saved = db.execute("SELECT checkpoint FROM bot_runs WHERE run_id=?", (claim["run_id"],)).fetchone()[0]
        serialized_study = draft.study.model_dump(mode="json") if draft.study else None
        assert json.loads(saved)["action"]["study"] == serialized_study
    if audit_observation or scenario == "unmet":
        assert requests and prompt in requests[0]["task"]
        text = desktop["work"][0]["outcome"]
        assert f"实验仓成交数量 100{unit}" in text and f"实验仓成交价 10.0元/{unit}" in text
        assert "未登记的研究引文" not in text
        if scenario == "unmet":
            assert "缺少上月每日净值" in text
        else:
            assert any("audit_items" in request for request in requests)
            assert "实验仓成交方向 买入" in text and fill["trade_id"] in text
            if scenario == "etf":
                assert "100股" not in text
            else:
                assert malformed_value not in text
    else:
        assert not requests


@pytest.mark.parametrize("missing_history", [False, True], ids=["historical-fill", "missing-required-history"])
def test_read_only_lab_report_is_filed_after_verifying_the_original_trade(pwa, monkeypatch, missing_history):
    config, _, _, phone, web = pwa
    bot = web.get("/api/bots").json()["primary_bot_id"]
    route = f"/bots/{bot}"
    service = BotService(config.data_dir, config.memory_dir)
    setup = "建立独立实验仓并买入一笔模拟 ETF。"
    service.send(bot, MessageInput(request_id=uuid4().hex, content=setup))
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="建立实验仓", objective=setup))
    original = service.claim("work")
    stamp = datetime(2030, 6, 3, 10, 5)
    monkeypatch.setattr(portfolio, "_market_now", lambda: stamp)

    def bars(symbol, timeframe, **_):
        at = stamp if timeframe == "1m" else stamp - timedelta(days=3)
        return [Bar(symbol, at, 1.311, 1.311, 1.311, 1.311, 1000, source="frozen-test")]

    stack = SimpleNamespace(config=config, provider=SimpleNamespace(get_bars=bars))
    lab = create_lab(service, original, {"name": "ETF 独立实验仓", "hypothesis": "账本隔离验证"})
    fill = trade_lab(service, original, stack, {"lab_id": lab["lab_id"], "symbol": "510300", "side": "buy",
                                                "quantity": 200, "reason": "核对独立账本"})
    assert fill["status"] == "executed"
    service.finish(original, Action(kind="finish_work", text="模拟成交已记录。"))
    ledger = lab_ledger_path(config.data_dir, bot, lab["lab_id"])
    initial_ledger = ledger.read_bytes()
    prompt = "只读复核实验仓原始成交的方向、数量和每份价格，保存到成果。"
    if missing_history:
        prompt += "还须提供上一笔买入。"
    assert web.post(f"/api{route}/messages", json={"request_id": uuid4().hex, "content": prompt}).status_code == 202
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="复核原成交", objective=prompt))
    claim = service.claim("work")
    work_id = claim["work"]["id"]
    evidence = BotRuntimeContext(service, claim).execute("bot_read_lab", {"lab_id": lab["lab_id"]}, stack)
    draft = Action(kind="finish_work", text="成交依隔离实验账本为准。", study={
        "title": "实验仓复核报告",
        "limitations": ["单笔模拟成交只可核对执行记录。"],
        "claims": [{"id": "old-fill", "source_id": "completed_tool_receipts:bot_read_lab", "quote": "仿造的原文",
                    "statement": "读取了上次成交。", "reason": "引用实验仓回执。",
                    "assessment": "supported", "testability": "quantifiable"}],
    })
    service.checkpoint(claim, [("bot_read_lab", evidence)], draft)
    pair_browser(pwa)
    restarted = BotService(config.data_dir, config.memory_dir)
    drafts = []

    def review(messages, *, tools, **_):
        assert tools is None
        payload = json.loads(messages[-1].content)
        if "draft" in payload:
            drafts.append(payload["draft"])
        if missing_history and "coverage_schema" in payload:
            return ChatCompletion(content=json.dumps({"missing": [
                {"kind": "content", "requirement": "上一笔买入", "reason": "现有实验仓只查到一笔成交"},
            ]}))
        return report_reply(messages, metrics={"lab_id", "trade_id", "side", "quantity", "price"})

    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client", lambda *_: SimpleNamespace(stream_complete=review))
    monkeypatch.setattr(BotRuntimeContext, "execute", lambda *_: pytest.fail("复核报告不能重放实验仓操作"))
    BotExecutor(config, restarted).execute(restarted.claim("work", work_id=work_id))
    view = web.get(f"/api{route}").json()
    work = next(row for row in view["work"] if row["id"] == work_id)
    assert drafts and "单笔模拟成交只可核对执行记录" in drafts[0] and "仿造的原文" not in drafts[0]
    assert ledger.read_bytes() == initial_ledger and not (config.data_dir / "paper_trades.jsonl").exists()
    if missing_history:
        assert view["artifacts"] == [] and "现有实验仓只查到一笔成交" in work["outcome"]
    else:
        assert work["state"] == "completed"
        artifact, = view["artifacts"]
        assert artifact["kind"] == "lab_report" and artifact["work_id"] == work_id
        web_report = web.get(f"/api{route}/artifacts/{artifact['id']}").json()
        phone_report = phone.get(f"/mobile/v1{route}/artifacts/{artifact['id']}", headers=HEADERS).json()
        assert web_report == phone_report and not web_report.get("can_delegate")
        assert all(value in web_report["content"] for value in (fill["trade_id"], "买入", "200份", "1.311元/份"))
        assert "仿造的原文" not in web_report["content"]
