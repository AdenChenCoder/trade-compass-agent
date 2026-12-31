"""Provider-bound index evidence in autonomous research, including issuer and calendar errors."""
from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest
import requests

from test_discovery_groups import A, B, FIRST, decide, observed, proposal
from trade_compass_agent.data import network
from trade_compass_agent.evaluation import discovery_sources as sources, discovery_followup as followup
from trade_compass_agent.evaluation.agent_research import _hash

SYMBOL = "CSI:123456"
WINDOW = SYMBOL + "/returns/2026-01-05/" + FIRST


@pytest.fixture
def provider(monkeypatch):
    calls = []
    payload = {"total": "876543CNY01"}
    monkeypatch.setattr(network, "rate_limit_domain", lambda u: None)
    monkeypatch.setattr(sources, "latest_close", lambda: date.fromisoformat(FIRST))

    def get(url, *, params=None, timeout, allow_redirects):
        assert not allow_redirects and url.startswith("https://www.csindex.com.cn/csindex-home/")
        calls.append((url, params))
        if payload.get("timeout"):
            raise requests.Timeout("private")
        if url.endswith("/tag-list"):
            rows = dict(shareIndexList=[dict(tagId="91", tagName="风格指数", conditionType="index_classify")])
        elif "/index-basic-info/" in url:
            code = url.split("/")[-1]
            aux = code != "123456"
            rows = dict(indexCode=code, indexType="stock", currencyEn="CNY",
                        publishDate="2021-04-09", indexFullNameCn="示例全收益指数" if aux else "示例指数",
                        indexShortNameEn="Example TRI" if aux else "Example")
            if aux:
                rows.update(payload.get("supplement", {}))
        elif url.endswith("/get-derivative-index"):
            assert params == {"indexCode": "123456"}
            rows = [dict(indexCode="N12345", indexNameEn="Example NTRI"),
                    dict(indexCode="H30303", indexNameEn="Example TRI(USD)")]
            if payload["total"]:
                rows.append(dict(indexCode=payload["total"], indexNameEn="Example TRI"))
            if payload.get("duplicate"):
                rows.append(dict(indexCode="H66789", indexNameEn="Example TRI"))
        else:
            assert url.endswith("/index-perf")
            assert params["startDate"] == "20260105" and params["endDate"] == "20260106"
            code = params["indexCode"]
            aux = code == payload["total"]
            rows = [dict(indexCode=code, tradeDate=d, close=p, open=None, low=None, high=None)
                    for d, p in zip(["20260106", "20260105"], [150, 150] if aux else [90, 100], strict=True)]
            if aux:
                rows[0].update(payload.get("last", {}))
                if payload.get("gap"):
                    rows.pop()
        return SimpleNamespace(status_code=200, json=lambda: {"code": "200", "success": True, "data": rows})

    def post(url, *, json, timeout, allow_redirects):
        assert url.endswith("/query-index-item") and not allow_redirects
        assert json["indexFilter"]["indexClassify"] == ["91"]
        calls.append((url, json))
        sample = dict(indexName="示例", indexCode="123456", indexClassify="风格", publishDate="2020-11-02",
                      assetsClassifyEn="Equity", regionEn="China Mainland", currencyEn="CNY", monthlyReturn=3421)
        rows = [sample, dict(sample, indexCode="123457", publishDate="2026-01-07", indexName="新发"),
                dict(sample, indexCode="H41234"), dict(sample, indexCode="932984", regionEn="Others")]
        return SimpleNamespace(status_code=200, json=lambda: dict(
            success=True, code="200", data=rows, total=len(rows), currentPage=1, pageSize=json["pager"]["pageSize"]))

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "post", post)
    return calls, payload


def query(key=WINDOW, day=FIRST, actions=None):
    return sources.fetch(key, {}, day, actions or [])


def test_current_catalog_has_no_lookahead_or_ranked_returns(provider):
    calls, _ = provider
    assert "CSI" in sources.catalog()
    categories = query("CSI/catalog")
    assert categories["status"] == "observed" and "风格指数" in str(categories["result"])
    detail = query("CSI/list/91/1")
    assert detail["status"] == "observed" and SYMBOL in str(detail["result"])
    assert all(name not in str(detail) for name in ["新发", "H41234", "932984", "3421"])
    calls.clear()
    for key in ["CSI/catalog", "CSI/list/91/1", SYMBOL + "/members", SYMBOL + "/weights"]:
        assert query(key, "2026-01-05")["status"] == "unavailable"
    assert not calls


def test_prices_and_total_returns_can_diverge_without_manufacturing_ohlc(provider):
    calls, params = provider
    receipt = query()
    assert receipt["status"] == "observed" and receipt["subject"] == SYMBOL
    panel = receipt["result"]
    assert panel["price_code"] == "123456" and panel["total_code"] == params["total"]
    assert panel["rows"] == [["2026-01-05", 100, 150], [FIRST, 90, 150]]
    assert "open" not in panel and receipt["digest"] == _hash(panel)
    assert len([u for u, _ in calls if u.endswith("/index-perf")]) == 2


@pytest.mark.parametrize("params", [
    {"total": None}, {"duplicate": True}, {"supplement": {"indexCode": "foreign"}},
    {"supplement": {"currencyEn": "USD"}}, {"supplement": {"indexFullNameCn": "示例净收益指数"}},
    {"supplement": {"publishDate": "2026-01-06"}}, {"supplement": {"indexType": "bond"}},
    {"last": {"indexCode": "123456"}}, {"last": {"tradeDate": "20260107"}},
    {"last": {"tradeDate": "20260105"}}, {"last": {"close": False}}, {"last": {"close": 0}},
    {"last": {"close": float("inf")}}, {"gap": True}])
def test_bad_pair_never_publishes(provider, params):
    provider[1].update(params)
    result = query()
    assert result["status"] == "unavailable" and result.get("gap") != "outside_catalog"


def test_network_failure_is_not_a_data_gap_or_permission(provider):
    calls, params = provider
    params["timeout"] = True
    for key in ["CSI:123456/returns/2026-01-05/2026-01-07", "CSI:123456/returns/2025-11-31/2026-01-06",
                "CSI:../returns/2026-01-05/2026-01-06", "CSI/list/../../etc", "CSI:123456/quote",
                "CSI:123456/returns/2026-01-06/2026-01-05", "123456/returns/2026-01-05/2026-01-06"]:
        assert query(key)["status"] == "unavailable"
    assert not calls
    failed = query()
    assert failed["status"] == "execution_failed" and "private" not in str(failed)


def test_indices_only_supplement_the_original_member_facts(provider):
    acts = observed(FIRST, A+"/financials", B+"/quality")
    index = dict(tool="research_data", key=WINDOW, status="observed", receipt=query())
    with_index = acts + [index]
    assert decide(proposal(support=[WINDOW]), actions=with_index)["status"] == "invalid"
    note = proposal(support=[B+"/quality", WINDOW])
    saved = decide(note, actions=with_index)["decision"]
    report = dict(day=FIRST, actions=with_index)
    proof = followup.evidence(saved, report)
    assert len(proof["observations"]) == 2
    label, = proof["indices"]
    assert "2026-01-05" in label and "价格" in label and "全收益" in label and "876543CNY01" in label
    assert "-10.00%" in label and "0.00%" in label
    broken = deepcopy(report)
    receipt = broken["actions"][-1]["receipt"]
    receipt["result"]["rows"][0][1] = 75
    receipt["digest"] = _hash(receipt["result"])
    assert followup.evidence(saved, broken)["status"] == "unavailable"


@pytest.mark.parametrize("fault", [None, "host", "foreign", "future", "stale", "mixed", "count", "sum",
                                    "exchange", "mislabeled", "http_error", "corrupt"])
def test_membership_and_weight_dates_are_independent(monkeypatch, fault):
    from trade_compass_agent.data import csi_research as issuer

    monkeypatch.setattr(network, "rate_limit_domain", lambda _: None)
    monkeypatch.setattr(sources, "latest_close", lambda: date.fromisoformat(FIRST))
    weighted = fault != "stale"
    stamp = "20260107" if fault == "future" else "20260105"
    files = []

    def get(url, *, params, timeout, allow_redirects):
        assert timeout and not allow_redirects
        if "index-basic-info" in url:
            result = dict(indexCode="123456", indexType="stock", currencyEn="CNY", publishDate="2010-10-10")
        elif "index-details-data" in url:
            assert params == {"indexCode": "123456", "fileLang": 2}
            if fault == "http_error":
                return SimpleNamespace(status_code=200, json=lambda: {"code": "500", "data": None, "success": False})
            path = issuer._FILES + f"closeweightlintiao/{stamp}/123456closeweight.xls?cache"
            if fault == "host":
                path = path.replace("oss-ch.csindex.com.cn", "example.org")
            result = {"样本权重": [{"filePath": path}]}
        elif "index-perf" in url:
            assert params["startDate"] == params["endDate"] == stamp
            result = [{"indexCode": "123456", "tradeDate": stamp, "consNumber": 3 if fault == "count" else 2}]
        else:
            assert url.startswith(issuer._FILES) and "?" not in url
            files.append(url)
            return SimpleNamespace(status_code=200, content=b"sheet")
        return SimpleNamespace(status_code=200, json=lambda: dict(code="200", data=result))

    def table(data):
        assert data == b"sheet"
        return [["日期Date", "指数代码 Index Code", "成份券代码Constituent Code", "交易所英文名称Exchange(Eng)",
                 "总额" if fault == "mislabeled" else "权重(%)weight"],
                [stamp, "123456", "000001", "Shenzhen Stock Exchange", 52.3],
                ["20260106" if fault == "mixed" else stamp, "012345" if fault == "foreign" else "123456",
                 "600001", "unknown" if fault == "exchange" else "Shanghai Stock Exchange",
                 23 if fault == "sum" else 47.7]]

    if fault != "corrupt":
        monkeypatch.setattr(issuer, "_table", table)
    monkeypatch.setattr(requests, "get", get)
    q = query(SYMBOL + ("/weights" if weighted else "/members"))
    if fault is None:
        assert q["status"] == "observed" and q["as_of"] == FIRST
        assert q["result"]["observed"] == "2026-01-05" and q["result"]["weights_pct"] == {A: 52.3, "600001.SH": 47.7}
    elif fault == "http_error":
        assert q["status"] == "execution_failed"
    else:
        assert q["status"] == "unavailable"
    if fault in {"host", "future", "http_error"}:
        assert not files


def test_index_comparison_survives_review_and_handoff(tmp_path, monkeypatch, provider):
    from test_discovery_groups import read
    from test_discovery_resident import at
    from test_discovery_settings import change, client, cycle, mock_research
    from test_discovery_worker import setup
    from trade_compass_agent.bots import discovery_delivery as delivery, discovery_settings as daily
    from trade_compass_agent.bots.context import BotRuntimeContext
    from trade_compass_agent.bots.runtime import BotSupervisor
    from trade_compass_agent.bots.store import BotService
    import json

    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    bid = args.bot_id
    daily.configure(svc, cfg, bid, change(local_updates=True))
    monkeypatch.setattr(delivery, "_today", lambda: FIRST)
    original = sources.fetch
    monkeypatch.setattr(sources, "fetch", lambda key, *a: (original if key.startswith("CSI") else read)(key, *a))

    def act(execute):
        def use(name, **params):
            return json.loads(execute(SimpleNamespace(name=name, arguments=json.dumps(params))))
        note = proposal(support=[B + "/quality", WINDOW])
        for key in [note["source"], *note["support"]]:
            assert use("research_data", key=key)["status"] == "observed"
        assert use("record_review", note=json.dumps(note))["status"] == "staged"

    mock_research(monkeypatch, act)
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        cycle(sup)
    finally:
        sup.stop()
    restored = BotService(cfg.data_dir, cfg.memory_dir)
    for _ in range(2):
        delivery.drain(restored, bid, notify=False)
    message, = restored.snapshot(bid)["messages"]
    web = client(monkeypatch, cfg)
    path = f"/bots/{bid}/discovery"
    item, = web.get(path).json()["native_reviews"][0]["decisions"]
    label, = item["evidence"]["indices"]
    assert "2 家公司的 2 项" in item["source_name"]
    assert "价格 -10.00%" in label and "全收益 +0.00%" in label and label in message["content"]
    body = dict(request_id="read-index", study_id=item["id"], bot_revision=1, settings_revision=1,
                expected_revision=0, objective="核对所选参照与样本依据。")
    assert web.post(path + "/work", json=body).is_success
    claim = restored.claim("work", config=cfg)
    sid, = claim["discovery_inputs"][0]["source_ids"]
    text = BotRuntimeContext(restored, claim).read_source(sid)["content"]
    assert label in text and "total_return_close" in text and "revenue: 920" in text
