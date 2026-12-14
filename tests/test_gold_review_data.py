from datetime import date, datetime
import json
from types import SimpleNamespace

import pytest

from trade_compass_agent.runtime.tools import gold_review


FIRST = date(2026, 11, 4)
LAST = date(2026, 12, 4)
SOURCE = "https://example.com/fixture"


def test_exchange_matches_exact_contract_and_partitions_request(monkeypatch):
    requests = []

    def read(url):
        requests.append(url)
        day = "2026-11-04" if "start_date=2026-11-04" in url else "2026-12-04"
        return f"""
        <table><tr><td>{day}</td><td>iAu99.99</td><td>1</td><td>1</td><td>1</td><td>781.97</td></tr>
        <tr><td>{day}</td><td>Au99.99</td><td>1</td><td>1</td><td>1</td><td>782.49</td></tr></table>
        """

    monkeypatch.setattr(gold_review, "_read_public", read)
    observations = gold_review.read_sge(FIRST, LAST)
    assert [(row.day, row.value) for row in observations] == [(FIRST, 782.49), (LAST, 782.49)]
    assert len(requests) == 3


@pytest.mark.parametrize(("aligned", "nav_complete"), [(True, False), (False, False), (True, True)])
def test_gold_receipt_reports_only_matched_inputs(tmp_path, monkeypatch, aligned, nav_complete):
    def rows(first, last):
        return [
            gold_review.Observation(day, value, SOURCE, datetime.fromisoformat(f"{day}T15:30:00+08:00"))
            for day, value in zip((FIRST, LAST), (first, last), strict=True)
        ]

    monkeypatch.setattr(gold_review, "read_etf_close", lambda start, end: rows(10, 11))
    monkeypatch.setattr(gold_review, "read_sge", lambda start, end: rows(700, 740))
    monkeypatch.setattr(gold_review, "read_fred", lambda series, start, end: rows(10, 20))
    monkeypatch.setattr(gold_review, "read_cfets_reference", lambda start, end: rows(6.67, 6.66))
    monkeypatch.setattr(gold_review, "_read_nav", lambda start, end: rows(10, 10)[0 if nav_complete else 1:])
    root = tmp_path / "market_reference" / "518880"
    root.mkdir(parents=True)
    for name, values in {"international_gold": (100, 110), "aligned_fx": (5, 5.1),
                         "etf_total_return_nav": (100, 111), "official_benchmark_total_return": (100, 110)}.items():
        hour = "16:30" if name == "aligned_fx" and not aligned else "15:30"
        (root / f"{name}.csv").write_text("date,value,source_url,observed_at\n" + "".join(
            f"{day},{value},{SOURCE},{day}T{hour}:00+08:00\n"
            for day, value in zip((FIRST, LAST), values, strict=True)
        ))
    result = json.loads(gold_review.tool_gold_etf_review_data(
        SimpleNamespace(config=SimpleNamespace(data_dir=tmp_path)), symbol="518880",
        start_date=FIRST.isoformat(), end_date=LAST.isoformat(),
    ))
    metrics = {entry["metric"]: entry for entry in result["calculations"]}
    assert result["data_status"] == ("available" if nav_complete and aligned else "partial")
    assert metrics["fund_tracking_difference"]["value"] == pytest.approx(1)
    assert metrics["latest_confirmed_close_premium"]["value"] == pytest.approx(10)
    assert metrics["latest_confirmed_close_premium"]["operands"][1][0]["date"] == LAST.isoformat()
    premium_change = metrics["close_premium_change"]
    if nav_complete:
        assert premium_change["value"] == pytest.approx(10)
    else:
        assert premium_change["data_status"] == "unavailable"
    fx = metrics["fx_contribution_to_cny_gold"]
    if aligned:
        assert fx["value"] == pytest.approx(2.2)
    else:
        assert fx["data_status"] == "unavailable"
        assert fx["value"] is None


def test_report_catalog_preserves_calculated_gold_period_and_ignores_missing_value():
    from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog

    data = {"symbol": "SH:518880", "calculations": [
        {"metric": "etf_price_return", "unit": "%", "data_status": "available", "value": 2.12345678,
         "operands": [[{"date": FIRST.isoformat(), "source_url": SOURCE, "value": 10},
                       {"date": LAST.isoformat(), "source_url": SOURCE, "value": 10.212345678}]]},
        {"metric": "fund_tracking_difference", "unit": "pp", "data_status": "unavailable", "value": None},
    ]}
    catalog = EvidenceCatalog.build([(gold_review.TOOL, json.dumps(data))], run_scope="fixture")
    fact, = catalog.facts.values()
    assert fact.observed_at == LAST.isoformat()
    assert FIRST.isoformat() in fact.label
    assert fact.kind == "percentage" and fact.unit == "%"
    assert json.loads(fact.scope)["operands"][0][0]["source_url"] == SOURCE


def test_public_gold_and_fund_returns_preserve_attribution_gaps(tmp_path, monkeypatch):
    def observations(a, b):
        return [gold_review.Observation(FIRST, a, SOURCE), gold_review.Observation(LAST, b, SOURCE)]

    def stamp(day):
        return int(datetime(day.year, day.month, day.day, tzinfo=gold_review.SHANGHAI).timestamp() * 1000)

    spot = {
        "source": "Standard Bullion", "metal": "XAU", "unit": "USD per troy ounce", "grain": "daily",
        "range": "1y", "points": [
            {"t": "2026-11-03T00:00:00Z", "price": 4300},
            {"t": f"{FIRST}T00:00:00Z", "price": 4000},
            {"t": f"{LAST}T00:00:00Z", "price": 3800},
            {"t": "2026-12-05T00:00:00Z", "price": 4200},
        ],
    }
    chart = [
        {"name": "沪深300", "data": [[stamp(FIRST), 0], [stamp(LAST), 20]]},
        {"name": "黄金ETF华安", "data": [[stamp(FIRST), 25], [stamp(LAST), 10]]},
    ]

    def read(url):
        if url.startswith(gold_review.INTERNATIONAL_SPOT_HISTORY + "?"):
            assert url.endswith("metal=XAU&range=1y")
            return json.dumps(spot)
        if url == gold_review.HUAAN:
            raise ValueError("issuer unavailable")
        assert url == gold_review.FUND_RETURN_CHART
        return 'var fS_code="518880";var fS_name="黄金ETF华安";var Data_grandTotal=' + json.dumps(chart) + ";"

    monkeypatch.setattr(gold_review, "_read_public", read)
    monkeypatch.setattr(gold_review, "read_etf_close", lambda *_: observations(10, 11))
    monkeypatch.setattr(gold_review, "read_sge", lambda *_: observations(700, 740))
    monkeypatch.setattr(gold_review, "read_fred", lambda *_: observations(10, 20))
    monkeypatch.setattr(gold_review, "read_cfets_reference", lambda *_: observations(6.67, 6.66))
    monkeypatch.setattr(gold_review, "_read_nav", lambda *_: observations(10, 10))
    stack = SimpleNamespace(config=SimpleNamespace(data_dir=tmp_path))

    def replay():
        raw = gold_review.tool_gold_etf_review_data(
            stack, symbol="518880", start_date=FIRST.isoformat(), end_date=LAST.isoformat(),
        )
        return raw, {row["metric"]: row for row in json.loads(raw)["calculations"]}

    raw, metrics = replay()
    spot_metric = metrics["international_gold_return"]
    assert spot_metric["value"] == pytest.approx(-5)
    assert spot_metric["operands"][0][1]["observed_at"] is None
    assert metrics["fund_total_return"]["value"] == -12
    assert metrics["fund_tracking_difference"]["value"] is None
    assert metrics["fx_contribution_to_cny_gold"]["value"] is None

    from trade_compass_agent.bots.gold_report import finish_gold_review

    report, gaps = finish_gold_review("", [(gold_review.TOOL, raw)], lambda *_: "", lambda: None)
    assert gaps and "基金区间总回报" in report
    assert "汇率归因 · 缺少 15:30 国际现货金价" in report
    assert "已核实的 518880 总回报输入" in report and "华安正式基准" in report
    assert "Data by Standard Bullion" in report

    spot["metal"] = "XAG"
    chart[1]["data"].pop()
    _, metrics = replay()
    assert metrics["international_gold_return"]["value"] is None
    assert metrics["fund_total_return"]["value"] is None
    assert metrics["fund_tracking_difference"]["value"] is None


@pytest.mark.parametrize("issue", [None, "distribution", "notice_date"])
def test_fund_total_return_uses_pcf_valuation_day_and_checks_distributions(monkeypatch, tmp_path, issue):
    issuer_nav = f"""
      <div class="fund_infos_bx_t"><ul>
      <li class="li1"><span class="f_333">日期</span><br><span>{LAST}</span></li>
      <li class="li2"><span class="f_333">单位净值</span><br><span>7.4325</span></li></ul></div>
    """
    ex_date = "2026-11-20" if issue == "distribution" else "2013-07-24"
    issuer_actions = f"""
      <script>fundCode = "518880";</script><table class="table_fh">
      <tr><th>年份</th><th>分配方案</th><th>登记日</th><th>除息日</th><th>分配方式</th></tr>
      <tr><td>{ex_date[:4]}</td><td>1折0.37761358</td><td>{ex_date}</td><td>{ex_date}</td><td>拆分</td></tr></table>
    """
    notice = """
      <table><tr><td>7</td><td>2026-11-05</td><td>上海证券交易所</td><td>518880</td>
      <td><button class="detailButton" name="384">详情</button></td></tr></table>
    """
    valuation_date = "2026-11-05" if issue == "notice_date" else FIRST.isoformat()
    detail = f"""
      <table><tr><td>基金代码</td><td>518880</td></tr>
      <tr><td>最新公告日期</td><td>2026-11-05</td></tr>
      <tr><td>上市证券交易所</td><td>上海证券交易所</td></tr>
      <tr><td>{valuation_date}信息内容</td><td></td></tr>
      <tr><td>基金份额净值（单位：元）</td><td>8.2086</td></tr>
      <tr><td>2026-11-05信息内容</td><td></td></tr></table>
    """
    detail_url = gold_review.SGE_ETF_NOTICE + "Detail?id=384"
    def read(url):
        if url == gold_review.HUAAN:
            return issuer_nav + issuer_actions
        if url == detail_url:
            return detail
        assert url == gold_review.SGE_ETF_NOTICE + "?start_date=2026-11-05&end_date=2026-11-05"
        return notice

    def observations(*_):
        return [gold_review.Observation(FIRST, 8.2086, SOURCE), gold_review.Observation(LAST, 7.4325, SOURCE)]

    monkeypatch.setattr(gold_review, "_read_public", read)
    for name in ("read_etf_close", "read_sge", "read_fred", "read_cfets_reference", "_read_nav",
                 "read_international_spot"):
        monkeypatch.setattr(gold_review, name, observations)
    monkeypatch.setattr(gold_review, "read_fund_return_chart", lambda *_: [
        gold_review.Observation(FIRST, 100, gold_review.FUND_RETURN_CHART),
        gold_review.Observation(LAST, 90.54, gold_review.FUND_RETURN_CHART),
    ])
    result = json.loads(gold_review.tool_gold_etf_review_data(
        SimpleNamespace(config=SimpleNamespace(data_dir=tmp_path)), symbol="518880",
        start_date=FIRST.isoformat(), end_date=LAST.isoformat(),
    ))
    metrics = {entry["metric"]: entry for entry in result["calculations"]}
    fund = metrics["fund_total_return"]
    tracking = metrics["fund_tracking_difference"]
    assert tracking["value"] is None and "华安正式基准" in tracking["reason"]
    if issue is None:
        assert fund["value"] == pytest.approx(100 * (7.4325 / 8.2086 - 1))
        first, last = fund["operands"][0]
        assert first["source_url"] == detail_url and last["source_url"] == gold_review.HUAAN
        assert first["supporting_source_urls"] == [gold_review.HUAAN]
        assert "已核实的 518880 总回报输入" not in tracking["reason"]
    else:
        assert fund["value"] == -9.46
        assert result["series"]["verified_etf_total_return_nav"]["data_status"] == "unavailable"
        assert "已核实的 518880 总回报输入" in tracking["reason"]


@pytest.mark.parametrize("agrees", [True, False])
def test_vendor_nav_extends_official_values_only_after_overlap(monkeypatch, agrees):
    official = gold_review.Observation(LAST, 7.4325, gold_review.HUAAN)
    first = gold_review.Observation(FIRST, 8.2, gold_review.NAV_HISTORY)
    last = gold_review.Observation(LAST, 7.4325 if agrees else 7.4, gold_review.NAV_HISTORY)
    monkeypatch.setattr(gold_review, "_issuer_nav", lambda start, end: [official])
    monkeypatch.setattr(gold_review, "_sse_pcf_nav", lambda start, end: [])
    monkeypatch.setattr(gold_review, "_vendor_nav", lambda start, end: [first, last])
    assert gold_review._read_nav(FIRST, LAST) == ([first, official] if agrees else [official])


def test_cfets_rate_is_1500_and_never_an_approximate_1530_benchmark(monkeypatch):
    response = {
        "head": {"rep_code": "200"},
        "data": {"message": "", "startDateTool": "04 Nov 2026", "endDateTool": "04 Dec 2026"},
        "records": [
            {"dealDate": FIRST.isoformat(), "ccyPair": "USD/CNY", "rateOf15hour": "6.6773", "rateOf16hour": "6.6780"},
            {"dealDate": LAST.isoformat(), "ccyPair": "USD/CNY", "rateOf15hour": "6.6686", "rateOf16hour": "6.6711"},
        ],
    }
    monkeypatch.setattr(gold_review, "_read_public", lambda _: json.dumps(response))
    early, late = gold_review.read_cfets_reference(FIRST, LAST)
    assert early.value == 6.6773 and late.value == 6.6686
    assert early.observed_at.isoformat() == "2026-11-04T15:00:00+08:00"
    close = [gold_review.Observation(row.day, 100, SOURCE, row.observed_at.replace(minute=30))
             for row in (early, late)]
    assert gold_review._aligned_fx_contribution([close, [early, late], close]) is None
    response["records"][1]["ccyPair"] = "USD/CNH"
    with pytest.raises(ValueError, match="币对"):
        gold_review.read_cfets_reference(FIRST, LAST)


def test_bot_research_composition_uses_null_receipt_and_keeps_supported_values():
    from trade_compass_agent.bots.gold_report import finish_gold_review

    receipt = {
        "symbol": "SH:518880", "start_date": FIRST.isoformat(), "end_date": LAST.isoformat(),
        "calculations": [
            {"metric": "fx_contribution_to_cny_gold", "unit": "pp", "data_status": "unavailable", "value": None},
            {"metric": "latest_confirmed_close_premium", "unit": "%", "data_status": "available", "value": -0.25,
             "operands": [[{"date": LAST.isoformat(), "source_url": SOURCE, "value": 10}]]},
        ],
    }
    evidence = [(gold_review.TOOL, json.dumps(receipt))]
    draft = "纽约参考汇率只到11月23日，整月最多解释 2%。12月4日折价0.25%。"

    def correct(system, user):
        assert "上限" in system
        packet = json.loads(user)
        assert packet["草稿"] == draft
        assert receipt["calculations"][0]["value"] is None
        assert "fx_contribution_to_cny_gold" not in user and "null" not in user
        assert len(packet["核实数据"]) == 1 and float(packet["核实数据"][0]["数值"]) == -0.25
        assert "汇率归因" in packet["缺项"][0]
        return "12月4日折价0.25%。汇率归因缺少同时点数据。"

    revised, gaps = finish_gold_review(draft, evidence, correct, lambda: None)
    assert gaps and "0.25%" in revised and "2%" not in revised
    assert "汇率归因缺少可核实的输入" in revised
    fallback, gaps = finish_gold_review(draft, evidence, lambda *_: "", lambda: None)
    assert gaps and "-0.2500%" in fallback and "2%" not in fallback
    assert "汇率归因缺少可核实的输入" in fallback


def test_bot_publishes_revised_gold_answer_in_original_conversation(tmp_path, monkeypatch):
    from uuid import uuid4

    from trade_compass_agent.bots.models import MessageInput
    from trade_compass_agent.bots.runtime import BotExecutor
    from trade_compass_agent.bots.store import BotService
    from trade_compass_agent.config import AppConfig
    from trade_compass_agent.llm.providers import ChatCompletion, ToolCall

    model_draft = "15:04 至 12-04，收在 7.417 元。整段汇率贡献至多 2%。"
    reviewed = "起点 {{日期:1}}，终点 {{日期:2}}。上方收盘数据可用于趋势分析。汇率归因缺项。关注 12 月 10 日 CPI。"
    receipt = {
        "symbol": "SH:518880", "start_date": FIRST.isoformat(), "end_date": "2026-12-06",
        "series": {"etf_close_cny_per_share": {
            "data_status": "available", "last": {"date": LAST.isoformat(), "value": 7.428},
        }},
        "data_status": "partial", "calculations": [
            {"metric": "fx_contribution_to_cny_gold", "unit": "pp", "data_status": "unavailable", "value": None},
            {"metric": "etf_price_return", "unit": "%", "data_status": "available", "value": -7.15,
             "operands": [[{"date": FIRST.isoformat(), "source_url": SOURCE, "value": 8},
                           {"date": LAST.isoformat(), "source_url": SOURCE, "value": 7.428}]]},
        ],
    }
    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    service = BotService(config.data_dir, config.memory_dir)
    bot_id = service.ensure_primary_bot()
    service.send(bot_id, MessageInput(request_id=uuid4().hex, content="整理黄金归因样表。"))

    class Model:
        name = model = "fixture"
        calls = 0

        def stream_complete(self, messages, *, tools=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                assert any(t["function"]["name"] == gold_review.TOOL for t in tools)
                return ChatCompletion(None, tool_calls=[ToolCall("data", gold_review.TOOL, json.dumps(
                    {"symbol": "518880", "start_date": FIRST.isoformat(), "end_date": LAST.isoformat()},
                ))])
            if self.calls == 2:
                return ChatCompletion(model_draft)
            assert self.calls == 3
            assert tools is None and "上限" in messages[0].content
            packet = json.loads(messages[-1].content)
            assert packet["草稿"] == model_draft.replace("15:04", "未核实的时点")
            assert len(packet["核实数据"]) == 1 and float(packet["核实数据"][0]["数值"]) == -7.15
            assert "汇率归因" in packet["缺项"][0]
            assert "fx_contribution_to_cny_gold" not in messages[-1].content
            assert packet["日期引用"] == {"{{日期:1}}": FIRST.isoformat(), "{{日期:2}}": LAST.isoformat()}
            return ChatCompletion(packet["程序收盘栏"] + "\n\n" + reviewed)

    model = Model()
    monkeypatch.setattr(gold_review, "tool_gold_etf_review_data", lambda *a, **kw: json.dumps(receipt))
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda _: model)
    claim = service.claim("coordinate", config=config)
    BotExecutor(config, service).execute(claim)
    replies = [m for m in service.snapshot(bot_id)["messages"] if m["role"] == "assistant"]
    assert len(replies) == 1
    assert replies[0]["content"].count("2026-12-04 · 7.428 元/份") == 1
    body = replies[0]["content"]
    assert "**复盘区间** · 2026-11-04 至 2026-12-04" in body
    assert "起点 2026-11-04，终点 2026-12-04" in body and "12 月 10 日 CPI" in body
    assert "2026-11-04 至 2026-12-04 · 汇率归因" in body
    assert all(fragment not in body for fragment in ("7.417", "15:04", "{{日期", "2026-12-06"))
    with service.connect() as db:
        state = db.execute("SELECT status FROM job_runs WHERE id=?", (claim["run_id"],)).fetchone()[0]
    assert state == "degraded"
    assert model.calls == 3


@pytest.mark.parametrize(("mode", "expected"), [
    ("available", "2026-12-04 · 7.428 元/份"),
    ("missing", "缺项，本次未取得"),
    ("conflict", "同日未复权收盘回执不一致"),
])
def test_gold_close_is_program_owned_and_low_is_not_a_fallback(mode, expected):
    from trade_compass_agent.bots.gold_report import finish_gold_review

    series = {"data_status": "available", "last": {"date": LAST.isoformat(), "value": 7.428}}
    if mode == "missing":
        series = {"data_status": "unavailable"}
    receipt = {
        "symbol": "SH:518880", "start_date": FIRST.isoformat(), "end_date": LAST.isoformat(),
        "series": {"etf_close_cny_per_share": series}, "calculations": [],
    }
    evidence = [
        (gold_review.TOOL, json.dumps(receipt)),
        ("get_bars", json.dumps({"symbol": "518880", "bars": [{"low": 7.417, "close": 7.428}]})),
    ]
    if mode == "conflict":
        alternate = {**receipt, "series": {
            "etf_close_cny_per_share": {"data_status": "available",
                                        "last": {"date": LAST.isoformat(), "value": 7.431}},
        }}
        evidence.append((gold_review.TOOL, json.dumps(alternate)))

    def compose(system, payload):
        assert "最低价" in system
        assert expected in json.loads(payload)["程序收盘栏"]
        return "低点 7.417 元，收盘见上方数据。"

    body, insufficient = finish_gold_review("收盘是 7.417 元。", evidence, compose, lambda: None)
    assert expected in body and "低点 7.417 元" in body
    assert "收盘是 7.417 元" not in body
    assert insufficient is (mode != "available")
    assert body.count("7.428") == (1 if mode == "available" else 0)


@pytest.mark.parametrize("mismatch", [None, "future_gold", "offshore_fx", "mixed_benchmark"])
def test_attribution_automatically_reads_authorized_feeds(tmp_path, monkeypatch, mismatch):
    from datetime import timedelta
    from urllib.parse import parse_qs, urlsplit

    from trade_compass_agent.data import gold_attribution

    def observations(a, b):
        return [
            gold_review.Observation(day, value, SOURCE, datetime.fromisoformat(f"{day}T15:30:00+08:00"))
            for day, value in zip((FIRST, LAST), (a, b), strict=True)
        ]

    monkeypatch.setattr(gold_review, "read_etf_close", lambda *_: observations(10, 11))
    monkeypatch.setattr(gold_review, "read_sge", lambda *_: observations(700, 740))
    monkeypatch.setattr(gold_review, "read_fred", lambda *_: observations(10, 20))
    monkeypatch.setattr(gold_review, "read_cfets_reference", lambda *_: observations(6.67, 6.65))
    monkeypatch.setattr(gold_review, "_read_nav", lambda *_: observations(10, 11))
    monkeypatch.setattr(gold_review, "read_international_spot", lambda *_: [
        gold_review.Observation(FIRST, 4000, SOURCE), gold_review.Observation(LAST, 3800, SOURCE),
    ])
    monkeypatch.setattr(gold_review, "_verified_fund_return_endpoints", lambda *_: observations(10, 11))
    for name in ("GOLDPRICE_API_KEY", "LSEG_CLIENT_ID", "LSEG_CLIENT_SECRET", "INVESTODAY_API_KEY"):
        monkeypatch.setenv(name, "fixture-secret")

    def request(method, url, *, allow_redirects, **kwargs):
        assert allow_redirects is False
        assert "fixture-secret" not in url
        query = parse_qs(urlsplit(url).query)
        if url.startswith(gold_attribution.GOLDPRICE):
            assert kwargs["headers"]["X-API-Key"] == "fixture-secret"
            assert query["symbol"] == ["XAU-USD-SPOT"]
            start = datetime.fromisoformat(query["from"][0])
            assert start.hour == 7 and start.minute == 29
            value = 4000 if start.date() == FIRST else 4400
            payload = {"symbol": "XAU-USD-SPOT", "interval": "1m", "bars": [
                {"bar_start": (start + timedelta(minutes=1)).isoformat(), "is_closed": True, "close": "4800"},
            ]}
            if mismatch != "future_gold":
                payload["bars"].append({"bar_start": start.isoformat(), "is_closed": True, "close": value})
        elif url == gold_attribution.LSEG_TOKEN:
            assert method == "POST" and kwargs["data"]["grant_type"] == "client_credentials"
            payload = {"access_token": "fixture-token"}
        elif url.startswith(gold_attribution.LSEG_EVENTS):
            assert kwargs["headers"]["Authorization"] == "Bearer fixture-token"
            cutoff = datetime.fromisoformat(query["end"][0])
            value = 5 if cutoff.date() == FIRST else 5.1
            payload = [{
                "universe": {"ric": "CNH=D3" if mismatch == "offshore_fx" else "CNY=CFXS"},
                "headers": [{"name": name} for name in ("DATE_TIME", "BID", "ASK")],
                "data": [
                    [(cutoff + timedelta(seconds=1)).isoformat(), 10, 11],
                    [cutoff.strftime("%Y-%m-%dT%H:%M:%S") + ".000000001Z", 9, 11],
                    [(cutoff - timedelta(seconds=10)).isoformat(), value - .01, value + .01],
                ],
            }]
        elif url.endswith("performance-benchmarks"):
            assert kwargs["json"]["fundCode"] == "518880"
            payload = {"code": 0, "totalCount": 1, "data": [{
                "fundCode": "518880", "indexCode": "VERIFIED", "startDate": "2020-01-01",
                "benchmarkWeightPct": 95 if mismatch == "mixed_benchmark" else 100,
            }]}
        else:
            assert url.endswith("perf-benchmark-quote") and kwargs["json"]["benchmarkIndexCode"] == "VERIFIED"
            payload = {"code": 0, "totalCount": 2, "data": [
                {"benchmarkIndexCode": "VERIFIED", "date": day.isoformat(), "closePrice": value}
                for day, value in ((FIRST, 100), (LAST, 108))
            ]}
        return SimpleNamespace(status_code=200, json=lambda: payload)

    monkeypatch.setattr(gold_attribution.requests, "request", request)
    result = json.loads(gold_review.tool_gold_etf_review_data(
        SimpleNamespace(config=SimpleNamespace(data_dir=tmp_path)), symbol="518880",
        start_date=FIRST.isoformat(), end_date=LAST.isoformat(),
    ))
    metrics = {row["metric"]: row for row in result["calculations"]}
    assert metrics["international_gold_return"]["value"] == pytest.approx(-5)
    fx = metrics["fx_contribution_to_cny_gold"]
    if mismatch in ("offshore_fx", "future_gold"):
        assert fx["value"] is None
    else:
        assert fx["value"] == pytest.approx(2.2)
        assert fx["operands"][1][0]["quote_time"].endswith("07:29:50+00:00")
        assert fx["operands"][1][0]["observed_at"].endswith("15:30:00+08:00")
    tracking = metrics["fund_tracking_difference"]
    if mismatch == "mixed_benchmark":
        assert tracking["value"] is None
    else:
        assert tracking["value"] == pytest.approx(2)
        first = tracking["operands"][1][0]
        assert "benchmarkIndexCode=VERIFIED" in first["source_url"]
        assert "fundCode=518880" in first["supporting_source_urls"][0]
    assert "fixture-secret" not in json.dumps(result) and "fixture-token" not in json.dumps(result)

def test_gold_draft_times_need_task_context_or_receipts():
    from trade_compass_agent.bots.gold_report import _review_draft

    draft = "提醒 09:31，参考价 15:00，报价 14:22。"
    evidence = [("quote", json.dumps({"as_of": "2026-12-04T15:00:00"}))]
    assert _review_draft(draft, "请在9：31提醒", evidence) == draft.replace("14:22", "未核实的时点")
    assert _review_draft(draft, "提醒 09:31 和 14:22", evidence) == draft
