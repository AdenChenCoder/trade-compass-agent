"""The next excerpt is a local read of the same PDF, not a second public filing."""
from hashlib import sha256
import json

import httpx
import pytest

from trade_compass_agent.bots.discovery_review import inbox
from trade_compass_agent.bots.store import BotError
from trade_compass_agent.data import announcements
from trade_compass_agent.evaluation import discovery_sections as sections
from trade_compass_agent.evaluation.discovery_bot import BotDiscovery
from trade_compass_agent.runtime import pdf_evidence
from test_discovery_frontier import CODE, DAYS, advance, lane_at, marginal_study, pick, sc, step

ARTICLE = "AN" + "1"*18
HEADER = "公司代码：000000     公司简称：样本"
QUOTE = "应收票据到期仍未收回"


@pytest.mark.parametrize("header,expected", [(HEADER, True), ("公司代码：000000", False),
                                            ("公司代码 000001 公司简称：不同", False),
                                            (HEADER+" 证券代码:000001", False),
                                            ("证券代码：000000 证券简称：样本", True),
                                            ("本公司及股东持有000000", False)])
def test_issuer_cover_bound(header, expected):
    assert sections.issuer(header, CODE) is expected


def test_bounded_reader_preserves_default_limit_and_does_not_follow_redirects(monkeypatch):
    real = httpx.Client
    payload = b"%PDF-" + b"!"*1_110_000
    def request(req):
        assert str(req.url) == announcements.document_url(ARTICLE)
        return httpx.Response(200, content=payload)
    def create(**kw):
        assert not kw["follow_redirects"] and not kw["trust_env"]
        return real(transport=httpx.MockTransport(request), **kw)
    monkeypatch.setattr(announcements, "rate_limit_domain", lambda _: None)
    monkeypatch.setattr(httpx, "Client", create)
    with pytest.raises(announcements.AnnouncementGap, match="document_too_large"):
        announcements.read_announcement_pdf(ARTICLE)
    assert announcements.read_announcement_pdf(ARTICLE, for_bounded_parser=True) == payload
    payload = b"%PDF-" + b"x"*pdf_evidence.MAX_PDF_INPUT_BYTES
    with pytest.raises(announcements.AnnouncementGap, match="document_too_large"):
        announcements.read_announcement_pdf(ARTICLE, for_bounded_parser=True)


def setup_index(root, mock):
    lane = lane_at(root, sc.PagedPlan)
    path = lane.service.data_dir/"discovery"/lane.bot_id/f"{DAYS[1]}.json"
    source = json.loads(path.read_text())["data"]
    source["notices"][ARTICLE] = dict(title="财报", codes=[dict(stock_code=CODE[:6])], eiTime=str(DAYS[1]))
    path.write_text(json.dumps(dict(data=source, digest=sc._hash(source))))
    advance(lane, 1)
    step(lane, pick("A"))
    step(lane, sc.MemberStudy(selection=dict(subject=CODE, question="票据"), reason="分辨兑现"))
    seen = []
    def read(identifier, **kw):
        assert not seen and identifier == ARTICLE and kw["for_bounded_parser"]
        seen.append(identifier)
        return b"source"
    def extract(raw, **kw):
        return dict(page_count=2, pages=[dict(page=1, text=HEADER+"\n"+"首段\n"*722),
                                        dict(page=2, text="草稿\n"*160+QUOTE)],
                    limitations=[], sha256=sha256(raw).hexdigest())
    mock.setattr(announcements, "read_announcement_pdf", read)
    mock.setattr(pdf_evidence, "extract_pdf", extract)
    return lane, seen


def request(tool, evidence):
    return sc.GapStudy(**marginal_study(action="fetch", evidence=evidence, tool=tool,
                                        needs={tool: dict(field="excerpt", decision="是否回收")}).model_dump())


def test_full_research_path_with_restart_dedup_and_bound_quote(tmp_path, monkeypatch):
    lane, seen = setup_index(tmp_path, monkeypatch)
    base = f"{DAYS[1]}/{CODE}"
    first = "pdf/"+ARTICLE
    second = first+"/2"
    step(lane, request(first, [base]))
    assert sc.online.fulfill(lane)
    lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
    primary = base+"/online/"+first
    sub = base+"/online/"+second
    packet = step(lane, request(second, [primary]))
    assert QUOTE not in json.dumps(packet, ensure_ascii=False) and second in packet["online"]["tools"]
    assert first not in packet["online"]["tools"] and seen == [ARTICLE]
    assert sc.online.fulfill(lane) and seen == [ARTICLE]
    fields = marginal_study(evidence=[sub], abstain="现金兑现未知", quote=QUOTE,
                            method="risk", signal="risk", attention="review").model_dump()
    final = sc.GapStudy(**fields, expectation=dict(verdict="risk", implied="回款", variant="逾期",
                                                   catalyst="年报", invalidate="到款"))
    packet = step(lane, final)
    assert second not in packet["online"]["tools"]
    assert QUOTE in packet["disclosures"][sub]["text"] and QUOTE not in packet["disclosures"][primary]["text"]
    item, = inbox(lane.service, lane.bot_id)["items"]
    ref = item["evidence"][-1]
    assert item["review"] and ref["article"] == ARTICLE and ref["quote"] == QUOTE and ref["through"] == 2
    with lane.service.connect(write=True) as db:
        with lane._book(db)._transaction() as state:
            state["filing_sections"][primary][0]["text"] = "changed"
    with pytest.raises(BotError, match="核对"):
        inbox(lane.service, lane.bot_id)


def test_ungranted_page_cannot_be_opened_before_filing(tmp_path, monkeypatch):
    lane, seen = setup_index(tmp_path, monkeypatch)
    step(lane, request("pdf/"+ARTICLE+"/2", [f"{DAYS[1]}/{CODE}"]), False)
    assert not seen and not lane.snapshot().get("public_request")


@pytest.mark.parametrize(("mode", "cause", "failed"), [
    (404, "document_unavailable", False), (410, "document_unavailable", False),
    (429, "document_request_failed", True), (502, "document_request_failed", True),
    ("network", "document_request_failed", True), ("timeout", "document_timeout", True),
    ("parser_timeout", "parser_timeout", True), ("parser_failed", "parser_failed", True),
    ("parser_input_mismatch", "parser_input_mismatch", True), ("encrypted_pdf", "encrypted_pdf", False),
])
def test_document_failure_survives_restart_and_reaches_reader(tmp_path, monkeypatch, mode, cause, failed):
    reader = announcements.read_announcement_pdf
    lane, _ = setup_index(tmp_path, monkeypatch)
    monkeypatch.setattr(announcements, "read_announcement_pdf", reader)
    client = httpx.Client

    def load(req):
        if mode == "network":
            raise httpx.ConnectError("private", request=req)
        if mode == "timeout":
            raise TimeoutError("private")
        return httpx.Response(mode if isinstance(mode, int) else 200, content=b"%PDF-data")

    monkeypatch.setattr(announcements, "rate_limit_domain", lambda _: None)
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(load), **kw))
    monkeypatch.setattr(pdf_evidence, "extract_pdf", lambda raw, **kw: pdf_evidence.unavailable(mode, raw))
    base = f"{DAYS[1]}/{CODE}"
    tool = "pdf/"+ARTICLE
    step(lane, request(tool, [base]))
    assert sc.online.fulfill(lane)
    lane = BotDiscovery(lane.service, lane.bot_id, lane.plan)
    key = base+"/online/"+tool
    status = "execution_failed" if failed else "unavailable"
    text = lane.snapshot()["docs"][key]["text"]
    assert "private" not in text and json.loads(text)["status"] == status
    assert json.loads(text)["result"]["cause" if failed else "gap"] == cause
    fields = marginal_study(evidence=[key], abstain="资料不足").model_dump()
    answer = sc.GapStudy(**fields, expectation=dict(verdict="uncertain", implied="未知", variant="未核实",
                                                    catalyst="年报", invalidate="已披露"))
    packet = step(lane, answer)
    assert tool not in packet["online"]["tools"] and not lane.snapshot()["filing_sections"]
    item, = inbox(lane.service, lane.bot_id)["items"]
    assert not item["review"] and item["evidence"][-1]["status"] == status


def test_pdf_keys_are_exact_and_scoped_to_this_request(tmp_path, monkeypatch):
    lane, seen = setup_index(tmp_path, monkeypatch)
    base = f"{DAYS[1]}/{CODE}"
    first = "pdf/"+ARTICLE
    alias = sc._resolve_pdf_keys(request("doc1", [base]), {"doc1": first})
    assert alias.tool == first and list(alias.needs) == [first]
    step(lane, alias)
    assert sc.online.fulfill(lane)
    bad = "pdf/"+ARTICLE[:2]+ARTICLE[5:]+"/2"
    other = sc._resolve_pdf_keys(request(bad, [base+"/online/"+first]), {"doc1": first+"/2"})
    assert other.tool == bad
    step(lane, other, False)
    state = lane.snapshot()
    assert not state.get("public_request") and state["events"][-1]["action"] == "unavailable_tool_key"


@pytest.mark.parametrize("header,expected", [
    ("A 股简称：示例股份  A 股代码：000000 公告编号：2026-001", True),
    ("A股简称:金融样本\nA股代码:000000 H股代码:12345", True),
    ("A股代码：000000", False),
    ("A股简称：A股代码：000000", False),
    ("A股简称：其他公司 A股代码：000001", False),
    ("A股简称：示例 A股代码：0000001", False),
    ("A股简称：示例 A股代码：000000 证券代码：000001", False),
    ("A股简称：示例 A股代码：000000 A股代码：000001", False),
    ("A股简称：示例 A股代码：000000 公司代码：000001 公司简称：另一家", False),
])
def test_explicit_a_share_cover(header, expected):
    assert sections.issuer(header, CODE) is expected


def profile_document(name="云帆科技股份有限公司", ticker="000000", exchange="深圳证券交易所"):
    rows = [["股票简称", "云帆", "股票代码", ticker],
            ["股票上市证券交易所", exchange, None, None],
            ["公司的中文名称", name, None, None]]
    cover = f"{name}2026年半年度报告全文\n{name}\n2026 年半年度报告"
    return dict(status="partial", sha256=sha256(b"periodic").hexdigest(), limitations=["page_limit"],
                page_count=131, pages=[
                    dict(page=1, text=cover, tables=[]),
                    dict(page=2, text="公司简介\n"+"\n".join(" ".join(c for c in r if c) for r in rows),
                         tables=[dict(context_before="第二节 公司简介和主要财务指标\n一、公司简介", rows=rows)])])


def _obtain_profile(monkeypatch, parsed, code="000000.SZ"):
    from trade_compass_agent.evaluation.discovery_shadow import _excerpt

    monkeypatch.setattr(announcements, "read_announcement_pdf", lambda *a, **kw: b"periodic")
    monkeypatch.setattr(pdf_evidence, "extract_pdf", lambda *a, **kw: parsed)
    return _excerpt(code, ARTICLE, indexed=True, expanded=True, public_filing=True)


@pytest.mark.parametrize("name,code,venue", [
    ("云帆科技股份有限公司", "000000.SZ", "深圳证券交易所"),
    ("百川工程股份有限公司", "600001.SH", "上海证券交易所"),
    ("丰禾（集团）股份有限公司", "920001.BJ", "北京证券交易所"),
])
def test_profile_confirmed_from_same_table_and_full_cover(monkeypatch, name, code, venue):
    doc = profile_document(name=name, ticker=code[:6], exchange=venue)
    table = doc["pages"][1]["tables"][0]
    if venue == "上海证券交易所":
        table["context_before"] = "第二节 公司简介和主要财务指标\n一、公司信息"
        doc["pages"][0]["text"] = doc["pages"][0]["text"].replace("半年度", "年度")
        row = table["rows"][0]
        table["rows"][0] = row[2:]+row[:2]
    table["rows"].reverse()
    table["rows"] = [[c for x in row for c in ("", x)] for row in table["rows"]]
    result = _obtain_profile(monkeypatch, doc, code)
    assert result["issuer_profile"] == dict(page=2, name=name, code=code, exchange=venue)
    assert result["truncated"] and result["limitations"] == ["page_limit"]
    assert result["page_count"] == 131 and result["sha256"] == doc["sha256"]


@pytest.mark.parametrize("case", ["minority", "image", "subsidiary", "code", "conflicting", "venue", "short",
                                  "unlabelled", "confusable", "fragmented", "two_profiles", "unrelated",
                                  "competing_cover", "dual", "not_a_report"])
def test_report_needs_unambiguous_cover_and_company_profile(monkeypatch, case):
    doc = profile_document()
    cover, page = doc["pages"]
    table, = page["tables"]
    rows = table["rows"]
    if case == "minority":
        cover["text"] = "持有云帆科技股份有限公司股权"
    elif case == "image":
        cover["text"] = ""
    elif case == "subsidiary":
        table["context_before"] = "一、关联公司简介"
    elif case == "code":
        rows[0][-1] = "000001"
    elif case == "conflicting":
        cover["text"] += "\n证券代码：000001"
    elif case == "venue":
        rows[1][1] = "上海证券交易所"
    elif case == "short":
        rows[2][1] = "云帆"
    elif case == "unlabelled":
        rows[0][2] = "交易编号"
    elif case == "confusable":
        rows[2][1] = "新云帆科技股份有限公司"
    elif case == "fragmented":
        page["tables"].append(dict(table, rows=[rows.pop()]))
    elif case == "two_profiles":
        page["tables"].append(profile_document(ticker="000001")["pages"][1]["tables"][0])
    elif case == "unrelated":
        rows[0][0] = "标的简称"
    elif case == "competing_cover":
        cover["text"] = "新"+cover["text"]
    elif case == "dual":
        rows[0][-1] = "000000、000001"
    elif case == "not_a_report":
        cover["text"] = "云帆科技股份有限公司\n交易说明"
    result = _obtain_profile(monkeypatch, doc)
    assert result["gap"] == "unconfirmed_issuer" and "excerpt" not in result


def test_additional_public_bytes_only_for_indexed_native_requests(monkeypatch):
    real = httpx.Client
    body = b"%PDF-" + b"!" * pdf_evidence.MAX_PDF_INPUT_BYTES

    def respond(req):
        assert str(req.url) == announcements.document_url(ARTICLE)
        return httpx.Response(200, content=body)

    monkeypatch.setattr(announcements, "rate_limit_domain", lambda _: None)
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(respond), **kw))
    with pytest.raises(announcements.AnnouncementGap, match="document_too_large"):
        announcements.read_announcement_pdf(ARTICLE, for_bounded_parser=True)
    with pytest.raises(ValueError):
        announcements.read_announcement_pdf(ARTICLE, public_filing=True)
    assert announcements.read_announcement_pdf(ARTICLE, for_bounded_parser=True, public_filing=True) == body
    body += b"." * pdf_evidence.PUBLIC_FILING_BYTES
    with pytest.raises(announcements.AnnouncementGap, match="document_too_large"):
        announcements.read_announcement_pdf(ARTICLE, for_bounded_parser=True, public_filing=True)
