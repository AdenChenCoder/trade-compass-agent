"""Original receipts, changed facts and unchanged owner controls at the daily publication boundary."""
import hashlib
import json
from types import SimpleNamespace

import pytest

from test_discovery_resident import at
from test_discovery_settings import change, cycle, mock_research
from test_discovery_worker import setup
from trade_compass_agent.bots import discovery as worker, discovery_review, discovery_settings as daily
from trade_compass_agent.bots import discovery_delivery as delivery
from trade_compass_agent.bots.runtime import BotSupervisor
from trade_compass_agent.evaluation import discovery_followup as followup, discovery_sources
from trade_compass_agent.evaluation.discovery_claims import conflict, same_observation

OBSERVED = "本期预收货款 260 万元，上期预收货款 80 万元。"
CLAIM = "本期预收货款 260 万元，高于上期 80 万元。"
CODE = "000002.SZ"
KEY = CODE + "/pdf/AN202601061000000002"
DAY = "2026-01-06"


def filing(text, day=DAY, key=KEY):
    code, tool = key.split("/", 1)
    body = dict(excerpt=text, sha256=hashlib.sha256(text.encode()).hexdigest(), page=1, through=1)
    return dict(tool=tool, subject=code, status="observed", result=body, as_of=day, digest=worker.shadow._hash(body))


def note(finding=CLAIM, **extras):
    return dict(dict(subject=CODE, hypothesis="预收进度", finding=finding, action="alert", source=KEY,
                     invalidate="合同解除", method="核对原文", revisit="2026-01-12"), **extras)


def command(execute, name, **arguments):
    return json.loads(execute(SimpleNamespace(name=name, arguments=json.dumps(arguments))))


def run_day(service, cfg, args, monkeypatch, data, day, publish):
    at(monkeypatch, day)
    monkeypatch.setattr(delivery, "_today", lambda: str(day))
    monkeypatch.setattr(discovery_sources, "fetch", lambda key, _, d, actions: filing(data, d, key))
    results = []

    def process(execute):
        opened = set()
        for item in publish:
            if item.get("source") and item["source"] not in opened:
                result = command(execute, "research_data", key=item["source"])
                assert result["status"] == "observed"
                opened.add(item["source"])
            results.append(command(execute, "record_review", note=json.dumps(item))["status"])

    with monkeypatch.context() as patcher:
        calls = mock_research(patcher, process)
        sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            cycle(sup)
        finally:
            sup.stop()
    assert len(calls) == 1 and len(results) == len(publish)
    delivery.drain(service, args.bot_id, notify=False)
    reports = discovery_review.inbox(service, args.bot_id)["native_reviews"]
    messages = service.snapshot(args.bot_id, config=cfg)["messages"]
    return results, reports, messages


@pytest.mark.parametrize("data,claim,blocked", [
    (OBSERVED, CLAIM, False),
    ("半年预收货款 260 万元，上一同期预收货款 80 万元。", CLAIM, False),
    ("半年预收货款 160 万元，上一同期预收货款 80 万元。", CLAIM, True),
    ("半年预收货款 260 万元，上一同期预收货款 90 万元。", CLAIM, True),
    ("本期预收货款 30 万元，上期预收货款 80 万元。", CLAIM, True),
    ("上期预收货款 80 万元，本期预收货款 2,600,000 元。", CLAIM, False),
    ("交易进展。上期预收货款 ８０ 万元，本期预收货款 ２６０ 万元。", CLAIM, False),
    ("交易进展。上期预收货款 ８０ 万元，本期预收货款 ２６１ 万元。", CLAIM, True),
    ("本期预收货款 80 万元，上期预收货款 260 万元。", CLAIM, True),
    ("本期预收货款 260 元，上期预收货款 80 万元。", CLAIM, True),
    ("本期预收货款 30 万元，上期预收货款 80 万元。另签订 260 万元采购合同。", CLAIM, True),
    (OBSERVED, "预收货款由上期 80 万元增至本期 260 万元。", False),
    (OBSERVED, "本期预收货款 260 万元，低于上期 80 万元。", True),
    (OBSERVED, "本期预收货款同比增加 180 万元。", False),
    (OBSERVED, "本期预收货款同比减少 180 万元。", True),
    (OBSERVED, "预收货款同比增加 225%。", False),
    (OBSERVED, "预收货款同比增加 180%。", True),
    (OBSERVED, "本期预收货款 250 万元，若持续改善需要更新。", True),
    ("2025年上半年研发费用 235,432.78 元。", "2025年上半年研发费用约 23.54 万元。", False),
    ("报告期工程支出 130 万元。", "本期工程支出 150 万元。", True),
    ("报告期工程支出 130 万元。", "本期材料支出 150 万元。", False),
    ("报告期回收净额负 130 万元。", "本期回收净额 130 万元。", True),
    ("二级市场持股比例低于 5% 需要披露。", "报告期持股比例 4%，后续需复查。", False),
    ("9/16 已发生支出 30 万元，与订单不等同。", "9/16 订单增长 9%。", False),
    (OBSERVED, "假设预收货款降至 18 万元，需重新测算。", False),
    ("本期设备利用率 42%，上期 49%。", "本期设备利用率 52%，高于上期 49%。", True),
    ("本期设备利用率 52%，上期 49%。", "本期设备利用率 52%，高于上期 49%。", False),
])
def test_daily_receipt_is_not_itself_support(tmp_path, monkeypatch, data, claim, blocked):
    service, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    daily.configure(service, cfg, args.bot_id, change(local_updates=True))
    statuses, reports, messages = run_day(service, cfg, args, monkeypatch, data, args.start, [note(claim)])
    assert statuses == ["staged"]
    item = reports[0]["decisions"][0]
    assert item["finding"] == claim and item["evidence"]["excerpt"] == data
    assert item["evidence"]["status"] == "observed" and reports[0]["report"]
    assert len(messages) == (0 if blocked else 1)
    if blocked:
        assert item["delivery"] == "withheld" and item["delivery_reason"] == "conflict"
    else:
        assert item["delivery"] == "local" and claim in messages[0]["content"]


@pytest.mark.parametrize("second,distinct", [
    (CLAIM, False), ("预收货款由上期 80 万元增至本期 260 万元。", False),
    ("客户预收货款从 800000 元增加到 2600000 元。", False),
    ("采购协议延迟，已付定金 80 万元。", True),
    ("本期物流开支 260 万元，高于上期 80 万元。", True),
])
def test_one_filing_can_contain_independent_facts(tmp_path, monkeypatch, second, distinct):
    service, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    daily.configure(service, cfg, args.bot_id, change(local_updates=True))
    data = OBSERVED + "采购协议延迟，已付定金 80 万元。本期物流开支 260 万元，上期物流开支 80 万元。"
    statuses, reports, messages = run_day(service, cfg, args, monkeypatch, data, args.start,
                                          [note(), note(second, hypothesis="另一个标题")])
    assert statuses == ["staged", "staged" if distinct else "unchanged"]
    assert len(reports[0]["decisions"]) == len(messages) == (2 if distinct else 1)


@pytest.mark.parametrize("action", ["pause", "takeover"])
def test_rename_does_not_escape_existing_control(tmp_path, monkeypatch, action):
    service, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    daily.configure(service, cfg, args.bot_id, change(local_updates=True))
    observation = note("上半年产能利用率同比下降待核实。", action="watch", source=None, revisit=str(args.end))
    _, reports, _ = run_day(service, cfg, args, monkeypatch, OBSERVED, args.start, [observation])
    original = reports[0]["decisions"][0]
    discovery_review.control_research(service, args.bot_id, discovery_review.ResearchControl(
        request_id="intervene-1", expected_revision=0, study_id=original["id"], action=action))
    statuses, reports, messages = run_day(service, cfg, args, monkeypatch,
        "上半年产能利用率同比下降。部分交货延期。", args.end, [
            note("上半年产能利用率同比下降。", hypothesis="设备效率"),
            note("部分交货延期。", hypothesis="履约")])
    assert statuses == ["inactive", "staged"] and len(messages) == 1
    assert len(reports[0]["decisions"]) == 1 and "交货延期" in messages[0]["content"]
    assert reports[1]["decisions"][0]["control"]["state"] == ("paused" if action == "pause" else "taken_over")


def test_only_a_new_source_can_reopen_closed_case_and_its_identity_survives():
    data = {CODE: dict(today=dict(CLOSE_PRICE=10))}
    def choose(day, raw, history, source=None):
        actions = [] if not source else [dict(tool="research_data", status="observed", key=KEY, receipt=filing(source, day))]
        return followup.decide(json.dumps(raw), data, day, history, actions)
    original = choose(DAY, note(), {}, OBSERVED)["decision"]
    history = {DAY: dict(decisions=[original])}
    closed = choose("2026-01-07", note("已完成", action="close", parent=DAY, source=None, revisit=None),
                    history)["decision"]
    history["2026-01-07"] = dict(decisions=[closed])
    watch = note("重新审视", action="watch", parent="2026-01-07", source=None)
    assert choose("2026-01-08", watch, history)["status"] == "unchanged"
    watch["source"] = KEY
    assert choose("2026-01-08", watch, history, OBSERVED)["status"] == "unchanged"
    watch.update(case_id=followup.owner_key(original), hypothesis="预收更新")
    updated = choose("2026-01-08", watch, history, "预收合同发生变更。")
    assert updated["status"] == "staged" and updated["decision"]["hypothesis"] == "预收进度"
    assert followup.owner_key(updated["decision"]) == followup.owner_key(original)
    assert choose("2026-01-08", dict(watch, case_id="a"*64), history, OBSERVED)["status"] == "invalid"


@pytest.mark.parametrize("lost", ["deleted", "damaged", "empty", "content", "reference", "malformed_id"])
def test_missing_conversation_is_visible_and_never_republished(tmp_path, monkeypatch, lost):
    from trade_compass_agent.bots.store import BotError, MessageInput

    service, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    bot = args.bot_id
    daily.configure(service, cfg, bot, change(local_updates=True))
    _, reports, messages = run_day(service, cfg, args, monkeypatch, OBSERVED, args.start, [note()])
    assert len(messages) == 1
    message = service.sessions.path / (service.get(bot)["main_session_id"]+".jsonl")
    original = message.read_bytes()
    if lost == "damaged":
        message.write_bytes(b"{incomplete")
    elif lost == "empty":
        message.write_bytes(b"")
    elif lost in ("content", "reference", "malformed_id"):
        rows = [json.loads(line) for line in original.splitlines()]
        record, = [r for r in rows if r.get("role") == "assistant"]
        if lost == "content":
            record["content"] = "发生了不同的事情。"
        elif lost == "reference":
            record["metadata"]["discovery_study"] = "c" * 64
        else:
            record["message_id"] = ["invalid"]
        message.write_text("".join(json.dumps(r) + "\n" for r in rows))
    else:
        message.unlink()
    before = message.read_bytes() if message.exists() else None
    issue = "missing_message" if lost in ("deleted", "empty") else "unreadable_message"
    delivery.drain(service, bot, notify=True)
    for view in (discovery_review.inbox(service, bot), worker.history(service, bot)):
        saved = view["native_reviews"][0]
        assert saved["id"] == reports[0]["id"] and saved["report"] == reports[0]["report"]
        assert saved["decisions"][0]["delivery"] == issue
        assert saved["decisions"][0]["recorded_delivery"] == "local"
    snapshot = service.snapshot(bot, config=cfg)
    assert snapshot["conversation_issue"] == issue and snapshot["messages"] == [] and snapshot["has_discovery"]
    request = MessageInput(request_id="during-history-repair", content="这条判断的依据是什么？")
    with pytest.raises(BotError) as caught:
        service.send(bot, request)
    assert caught.value.code == "history_unavailable" and caught.value.status == 409
    assert (message.read_bytes() if message.exists() else None) == before
    message.write_bytes(original)
    assert discovery_review.inbox(service, bot)["native_reviews"] == reports
    assert not service.snapshot(bot).get("conversation_issue")
    service.send(bot, request)
    assert [row["content"] for row in service.snapshot(bot)["messages"]] == [messages[0]["content"], request.content]


def test_only_comparable_issuer_period_and_units_can_establish_a_conflict():
    def held(claim, *texts):
        return conflict(note(claim), dict(status="observed", observations=[
            dict(subject=CODE, tool="pdf", excerpt=text) for text in texts]))

    now = "2025年上半年研发费用 30 万元。"
    past = "2024年上半年研发费用 40 万元。"
    assert held(now, past, now) is None
    assert held("2025年上半年研发费用 40 万元。", past, now) == "conflict"
    assert held(now, "2025年上半年研发费用 40 万元。", now) == "ambiguous"
    assert held("本期研发费用 30 万元。", "本期研发费用 40 万美元。") == "ambiguous"
    assert held("本期研发费用 30 万元。", "本期研发费用 120 万元。", "本期营销费用 30 万元。") == "conflict"
    assert held("本期研发费用 30 万。", "本期研发费用 120 万元。") == "conflict"
    assert held("本期研发费用 1.2 亿。", "本期研发费用 12000 万元。") is None
    assert held("本期研发费用 1.2 亿。", "本期研发费用 120 万元。") == "conflict"
    assert held("本期出货量 30 万件。", "本期出货量 120 万件。") is None
    assert held("本期设备利用率同比增长 3 个百分点。", "本期设备利用率 52%，上期 49%。") is None
    assert held("本期设备利用率同比增长 4 个百分点。", "本期设备利用率 52%，上期 49%。") == "conflict"


def test_new_amount_and_independent_measures_do_not_inherit_an_old_case():
    assert not same_observation("季度履约订单数量达到 260", "季度履约订单数量达到 2600",
                                same_source=False, excerpt="")
    assert not same_observation("本期预收货款 260 万元，上期 80 万元。", "本期交通开支 260 万元，上期 80 万元。",
                                same_source=True, excerpt=OBSERVED)
    assert same_observation("经营现金净流入由上期 100 万元升至本期 300 万元。",
                            "本期净流入 300 万元，高于上期 100 万元。", same_source=True,
                            excerpt="半年度经营现金净流入 300 万元，上一同期净流入 100 万元。")


def test_verified_financials_are_checked_when_staged_and_when_read_again():
    key = CODE + "/financials"
    data = {CODE: dict(today=dict(CLOSE_PRICE=10))}
    rows = [dict(SECUCODE=CODE, REPORTDATE="2025-06-30", PARENT_NETPROFIT=2952151, SJLTZ=-10.2),
            dict(SECUCODE=CODE, REPORTDATE="2024-06-30", PARENT_NETPROFIT=3287473)]
    r = dict(subject=CODE, tool="financials", as_of=DAY, status="observed", result=dict(rows=rows))
    r["digest"] = worker.shadow._hash(r["result"])
    entries = [dict(tool="research_data", key=key, status="observed", receipt=r)]
    for claim, expected in [
        ("2025年上半年归母净利润为 328.75 万元。", "conflict"),
        ("2025年第二季度归母净利润为 295.22 万元。", "ambiguous"),
        ("2025年上半年归母净利润同比增长10.2%。", "conflict"),
        ("2025年上半年归母净利润同比下降10.2%。", None),
        ("2025年上半年归母净利润约 295.22 万元。", None),
    ]:
        result = followup.decide(json.dumps(note(claim, source=key)), data, DAY, {}, entries)
        assert result["status"] == "staged" and result.get("claim_issue") == expected
        original = result["decision"]
        proof = followup.evidence(original, dict(day=DAY, actions=entries))
        assert conflict(original, proof) == expected
    rows[0]["SJLTZ"] = 0
    assert followup.evidence(original, dict(day=DAY, actions=entries))["status"] == "unavailable"


def test_group_with_explicit_issuers_cannot_swap_two_original_figures():
    a, b = "000002.SZ", "600156.SH"
    proof = dict(status="observed", observations=[
        dict(subject=a, excerpt="本期合约金额 600 万元。"), dict(subject=b, excerpt="本期合约金额 900 万元。")])
    assert conflict(note(f"{a} 本期合约金额600万元。{b} 本期合约金额900万元。", members=[a, b]), proof) is None
    assert conflict(note(f"{b} 本期合约金额600万元。{a} 本期合约金额900万元。", members=[a, b]), proof) == "conflict"


def test_due_without_answer_remains_visible_until_the_same_case_is_reviewed(tmp_path, monkeypatch):
    service, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    bot = args.bot_id
    daily.configure(service, cfg, bot, change(local_updates=True))
    watch = note(action="watch", source=None, revisit=str(args.end))

    def run(day, *items):
        statuses, reports, msgs = run_day(service, cfg, args, monkeypatch, OBSERVED, day, items)
        assert statuses == ["staged"] * len(items) and not msgs
        assert reports == worker.history(service, bot)["native_reviews"]
        return reports

    first = run(args.start, watch)[0]["decisions"][0]
    assert not first.get("pending_review")
    later = worker.next_trading_day(args.end)
    other = dict(watch, hypothesis="新建项目", finding="核查工程进度。", revisit=str(later))
    second = run(args.end, other)
    assert second[-1]["decisions"][0]["pending_review"]["since"] == str(args.end)
    third = run(later)
    pending = third[-1]["decisions"][0]["pending_review"]
    assert pending == dict(since=str(args.end), last=str(later), observations=2, reasons=["date"])
    assert third[1]["decisions"][0]["pending_review"]["observations"] == 1
    close = dict(watch, action="close", revisit=None, case_id=first["case_id"], parent=str(args.start))
    done = run(worker.next_trading_day(later), close)
    assert done[-1]["decisions"][0]["id"] == first["id"]
    assert "pending_review" not in done[-1]["decisions"][0]
    assert done[-2]["decisions"][0]["pending_review"]["observations"] == 2
