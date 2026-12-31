"""The native research tool may continue an identified PDF, including after restart."""
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace

import pytest

from trade_compass_agent.data import announcements
from trade_compass_agent.evaluation import discovery_citations as citations, discovery_followup as follow
from trade_compass_agent.evaluation import discovery_sources as sources
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_workspace import Workspace
from trade_compass_agent.runtime import pdf_evidence

DAY = "2026-08-31"
NEXT = "2026-09-01"
CODE = "000000.SZ"
ARTICLE = "AN202608275432199999"
KEY = f"{CODE}/pdf/{ARTICLE}"
PAGE = KEY + "/page/41"
DOCUMENT = b"%PDF-same filing"
DATA = {CODE: {}}
QUOTE = "已终止原采购合同"


def action(key, receipt):
    return dict(key=key, status=receipt["status"], tool="research_data", receipt=receipt,
                request_hash=_hash(["research_data", dict(key=key), None]))


def primary(body=DOCUMENT, day=DAY):
    result = dict(page=1, through=4, indexed_through=20, page_count=42, excerpt="公司公告",
                  sha256=hashlib.sha256(body).hexdigest(), limitations=["page_limit"])
    return dict(status="observed", subject=CODE, as_of=day, source="pdf/"+ARTICLE,
                tool="pdf/"+ARTICLE, result=result, digest=_hash(result))


@pytest.fixture
def pdf(monkeypatch):
    seen = []

    def fetch(article, **kwargs):
        assert article == ARTICLE
        assert kwargs["for_bounded_parser"] is kwargs["public_filing"] is True
        seen.append(article)
        return DOCUMENT

    def parse(body, *, public_filing, page_number):
        assert body == DOCUMENT and public_filing is True
        return dict(status="partial", sha256=hashlib.sha256(body).hexdigest(), limitations=["page_limit"],
                    page_count=42, pages=[dict(page=page_number, text=QUOTE+"，未确认回款。")])

    monkeypatch.setattr(announcements, "read_announcement_pdf", fetch)
    monkeypatch.setattr(pdf_evidence, "extract_pdf", parse)
    return seen


def cited(actions, key=PAGE, day=DAY):
    return citations.bind(citations.Citation(key=key, claim="核对订单", quote=QUOTE), day, actions)


def decision(actions, key=PAGE, day=DAY):
    return follow.decision_receipt(dict(subject=CODE, source=key), day, actions)


def test_physical_pages_keep_issuer_date_and_one_evidence_basis_across_restart(pdf):
    space = Workspace({})
    first = action(KEY, primary())
    assert space.resolve(PAGE, DATA, DAY, [])["gap"] == "unseen_filing"
    assert space.resolve(PAGE, {}, DAY, [first])["status"] != "observed"
    for end in ("0", "01", "43", "4.1", "../../", "4" * 5000):
        assert space.resolve(KEY+"/page/"+end, DATA, DAY, [first])["status"] != "observed"
    assert space.resolve(PAGE.replace(CODE, "000001.SZ"), {**DATA, "000001.SZ": {}}, DAY, [first])["status"] != "observed"
    assert space.resolve("fresh/"+PAGE, DATA, DAY, [first])["status"] != "observed"
    assert not pdf
    receipt = space.resolve(PAGE, DATA, DAY, [first])
    actions = [first, action(PAGE, receipt)]
    assert receipt["status"] == "observed" and receipt["result"]["page"] == receipt["result"]["through"] == 41
    assert receipt["result"]["page_count"] == 42 and receipt["result"]["parent_digest"] == first["receipt"]["digest"]
    assert receipt["result"]["excerpt"].startswith("[第41页] ")
    assert decision(actions) == receipt and follow._basis(receipt) == follow._basis(first["receipt"])
    ref = cited(actions)
    assert ref["index"] == 1 and not ref["reused"]
    report = dict(day=DAY, actions=json.loads(json.dumps(actions)))
    assert citations.verified(dict(citations=[ref]), report)[0]["page"] == 41
    assert space.resolve(KEY+"/page/42", DATA, DAY, actions)["status"] == "observed" and pdf == [ARTICLE]
    restored = Workspace({})
    restored.validate(DATA, report["actions"], day=DAY)
    assert pdf == [ARTICLE]  # recovery does not perform I/O
    assert restored.resolve(KEY+"/page/42", DATA, DAY, actions)["status"] == "observed"
    assert pdf == [ARTICLE, ARTICLE]


@pytest.mark.parametrize("case", ["missing", "request", "subject", "date", "version", "moved", "same", "changed"])
def test_restored_review_rejects_orphan_relabelled_and_rehashed_pages(pdf, case):
    space = Workspace({})
    root = action(KEY, primary())
    page = action(PAGE, space.resolve(PAGE, DATA, DAY, [root]))
    actions = [root, page]
    if case == "missing":
        actions.pop(0)
    elif case == "request":
        root["request_hash"] = "a"*64
    elif case == "subject":
        root["receipt"]["subject"] = "000001.SZ"
    elif case == "date":
        page["receipt"]["as_of"] = NEXT
    elif case == "version":
        root["receipt"] = primary(b"new")
    elif case == "moved":
        page["receipt"]["result"]["page"] = 13
        page["receipt"]["digest"] = _hash(page["receipt"]["result"])
    elif case == "same":
        root["receipt"]["same_version"] = True
    elif case == "changed":
        page["receipt"]["result"]["excerpt"] = QUOTE
    assert not decision(actions) and not cited(actions)
    with pytest.raises(ValueError):
        Workspace({}).validate(DATA, actions, day=DAY)
    assert pdf == [ARTICLE]


def test_historical_and_refreshed_pages_cannot_become_today_evidence(pdf, monkeypatch):
    original = action(KEY, primary())
    history = {DAY: dict(day=DAY, actions=[original])}
    space = Workspace(history)
    old = action(KEY, space.resolve(KEY, DATA, NEXT, []))
    same = action(PAGE, space.resolve(PAGE, DATA, NEXT, [old]))
    actions = [old, same]
    assert same["status"] == "historical" and same["receipt"]["origin"] == DAY+"/0"
    assert same["receipt"]["as_of"] == DAY and same["receipt"]["original_digest"] == original["receipt"]["digest"]
    assert not decision(actions, day=NEXT) and cited(actions, day=NEXT)["reused"]
    Workspace(history).validate(DATA, actions, day=NEXT)
    monkeypatch.setattr(sources, "fetch", lambda *a: primary(day=NEXT))
    fresh = action("fresh/"+KEY, space.resolve("fresh/"+KEY, DATA, NEXT, actions))
    assert fresh["receipt"]["same_version"]
    current = [old, fresh]
    key = "fresh/"+PAGE
    receipt = space.resolve(key, DATA, NEXT, current)
    assert receipt["same_version"] and receipt["compared_with"] == DAY+"/0"
    current.append(action(key, receipt))
    assert not decision(current, key, NEXT) and cited(current, key, NEXT)["reused"]
    Workspace(history).validate(DATA, current, day=NEXT)
    other = deepcopy(history)
    other[DAY]["actions"][0]["receipt"] = primary(b"changed")
    with pytest.raises(ValueError):
        Workspace(other).validate(DATA, actions, day=NEXT)
    failed = action("fresh/"+KEY, dict(status="execution_failed", cause="document_timeout"))
    assert space.resolve(PAGE, DATA, NEXT, [old, failed])["status"] != "historical"


@pytest.mark.parametrize(("failure", "status", "cause"), [
    ("version", "unavailable", "document_version_changed"),
    ("download", "execution_failed", "document_request_failed"),
    ("timeout", "execution_failed", "document_timeout"),
    ("missing", "unavailable", "document_unavailable"),
    ("parser", "execution_failed", "parser_timeout"),
    ("blank", "unavailable", "no_extractable_text"),
    ("wrong_page", "execution_failed", "parser_input_mismatch"),
])
def test_no_excerpt_for_changed_or_failed_source(pdf, monkeypatch, failure, status, cause):
    def download(*a, **kw):
        if failure == "version":
            return b"changed"
        if failure == "timeout":
            raise TimeoutError()
        raise announcements.AnnouncementGap(cause)

    if failure in ("parser", "blank"):
        monkeypatch.setattr(pdf_evidence, "extract_pdf", lambda body, **kw: pdf_evidence.unavailable(cause, body))
    elif failure == "wrong_page":
        parser = pdf_evidence.extract_pdf
        monkeypatch.setattr(pdf_evidence, "extract_pdf",
                            lambda body, **kw: parser(body, public_filing=True, page_number=2))
    else:
        monkeypatch.setattr(announcements, "read_announcement_pdf", download)
    r = Workspace({}).resolve(PAGE, DATA, DAY, [action(KEY, primary())])
    assert r["status"] == status and r["result"]["cause" if status == "execution_failed" else "gap"] == cause
    assert "excerpt" not in r["result"]


def test_native_tool_retry_after_first_page_and_resume_preserve_owner_proof(tmp_path, monkeypatch, pdf):
    from test_discovery_worker import setup, public_feed
    from trade_compass_agent.bots import discovery as worker
    from trade_compass_agent.bots.discovery_review import inbox
    from trade_compass_agent.bots.store import BotService
    from trade_compass_agent.llm.providers import ChatCompletion

    svc, cfg, args = setup(tmp_path)
    args.native_research = True
    monkeypatch.setattr(worker.shadow, "capture", public_feed)

    def first(key, data, day, actions):
        assert key == KEY and not actions
        return primary(day=day)

    monkeypatch.setattr(sources, "fetch", first)
    started = []

    def run(messages, *, tools, execute_tool, **kw):
        def use(name, **arguments):
            return json.loads(execute_tool(SimpleNamespace(name=name, arguments=json.dumps(arguments))))

        assert "/page/" in use("research_data", key="catalog")["pdf"]
        if not started:
            started.append(True)
            assert use("research_data", key=PAGE)["gap"] == "unseen_filing"
            assert use("research_data", key=KEY)["status"] == "observed"
            assert use("research_data", key=PAGE)["status"] == "observed"
            raise RuntimeError("interrupt after continuation")
        assert use("research_data", key=PAGE)["status"] == "duplicate"
        assert use("recall_action", index="1")["result"]["page"] == 41
        note = dict(subject=CODE, finding="合同终止需查回款", method="核对合同公告", invalidate="已完成收款",
                    action="watch", source=PAGE, parent=None, revisit=str(args.end),
                    citations=[dict(key=PAGE, claim="合同变更", quote=QUOTE)])
        assert use("record_review", note=json.dumps(note))["status"] == "staged"
        return ChatCompletion(provider="codex", model="test", content="观察回款变化")

    class Lane(worker.BotDiscovery):
        def __init__(self, *params):
            super().__init__(*params, factory=lambda _: SimpleNamespace(run_agent=run))

    monkeypatch.setattr(worker, "BotDiscovery", Lane)
    progress = worker.run(svc, cfg, args)["native_progress"]
    assert progress["interrupted"] and progress["actions"] == 2
    args.resume_native = True
    after = worker.run(BotService(cfg.data_dir, cfg.memory_dir), cfg, args)
    assert after["status"] == "stopped" and pdf == [ARTICLE]
    reviews = inbox(BotService(cfg.data_dir, cfg.memory_dir), args.bot_id)["native_reviews"]
    assert reviews == after["native_reviews"]
    proof = reviews[0]["decisions"][0]["evidence"]
    assert proof["status"] == "observed" and proof["page"] == proof["through"] == 41
    assert QUOTE in proof["excerpt"]


def test_refresh_changed_original_is_read_from_new_record_only(monkeypatch, pdf):
    original = action(KEY, primary(b"%PDF-earlier edition"))
    space = Workspace({DAY: dict(day=DAY, actions=[original])})
    old = action(KEY, space.resolve(KEY, DATA, NEXT, []))
    assert space.resolve(PAGE, DATA, NEXT, [old])["result"]["gap"] == "document_version_changed"
    monkeypatch.setattr(sources, "fetch", lambda *a: primary(day=NEXT))
    current = action("fresh/"+KEY, space.resolve("fresh/"+KEY, DATA, NEXT, [old]))
    actions = [old, current]
    assert space.resolve(PAGE, DATA, NEXT, actions)["gap"] == "unseen_filing"
    key = "fresh/"+PAGE
    r = space.resolve(key, DATA, NEXT, actions)
    assert r["status"] == "observed" and not r["same_version"]
    actions.append(action(key, r))
    assert not cited(actions, key, NEXT)["reused"]
    assert decision(actions, key, NEXT) == r
    space.validate(DATA, actions, day=NEXT)
    assert pdf == [ARTICLE, ARTICLE]


def test_unseen_history_cannot_request_public_document_even_with_well_formed_digest(pdf):
    old = dict(primary(), status="historical", origin=DAY+"/0", original_digest=primary()["digest"])
    with pytest.raises(ValueError):
        Workspace({}).resolve(PAGE, DATA, NEXT, [action(KEY, old)])
    assert not pdf


def test_existing_sections_do_not_start_another_download(pdf):
    assert Workspace({}).resolve(KEY+"/page/10", DATA, DAY, [action(KEY, primary())])["gap"] == "already_indexed"
    assert not pdf


@pytest.mark.parametrize("mode", ["valid", "orphan", "changed", "same", "other"])
def test_portfolio_repair_and_public_pair_apply_same_evidence_rules(pdf, mode):
    from trade_compass_agent.evaluation.discovery_native_comparison import stage, review_pairs

    base = "000001.SZ"
    key = base+"/quality"
    actions = [action(key, dict(tool="quality", subject=base, status="observed", as_of=DAY,
                                result={"n": 1}, digest=_hash({"n": 1}))), action(KEY, primary())]
    actions.append(action(PAGE, Workspace({}).resolve(PAGE, DATA, DAY, actions)))
    if mode == "orphan":
        actions.pop(1)
    elif mode == "changed":
        actions[1] = action(KEY, primary(b"other edition"))
    elif mode == "same":
        for a in actions[1:]:
            a["receipt"]["same_version"] = True
    elif mode == "other":
        actions[1]["receipt"]["subject"] = base
    pair = dict(benchmark=base, candidate=CODE, mechanism="签约情况", judgment="回款不确定", invalidate="收到款项",
                benchmark_key=key, candidate_key=CODE+"/financials",
                citations=[dict(claim="合同已终止", key=PAGE, quote=QUOTE)])

    def submit():
        return stage(json.dumps(pair), [base], {base: {}, **DATA}, DAY, actions)

    retry = submit()
    assert retry["status"] == "missing_evidence"
    assert (PAGE in retry["eligible_keys"][CODE]) == (mode == "valid")
    pair["candidate_key"] = PAGE
    result = submit()
    if mode == "valid":
        assert result["status"] == "staged"
        report = dict(day=DAY, comparisons=[result["comparison"]], actions=actions)
        proof = review_pairs(report)[0]
        assert proof["evidence_status"] == "observed" and proof["citations"][0]["page"] == 41
        actions[1] = action(KEY, primary(b"new version"))
        invalid = review_pairs(report)[0]
        assert invalid["evidence_status"] == "unavailable" and invalid["unavailable"] == 1
    else:
        assert result["status"] == "missing_evidence"
