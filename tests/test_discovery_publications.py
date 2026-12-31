"""Date-aware research is open-ended. Only issuer-bound, prior publications may enter an observation."""
from copy import deepcopy
import json

import pytest
import requests

from test_discovery_groups import A, B, FIRST, decide, observed, proposal
from trade_compass_agent.bots import discovery_review
from trade_compass_agent.data import analyst_reports
from trade_compass_agent.evaluation import discovery_followup, discovery_sources
from trade_compass_agent.evaluation.agent_research import _hash


WINDOW = A + "/analyst_reports/2025-01-01/2026-01-05/"
DATA = {code: dict(today=dict(SECUCODE=code, TRADE_DATE=FIRST), financials=None, notices=[]) for code in (A, B)}


def publication(idx, **changes):
    return dict(dict(stockCode=A[:6], market="SHENZHEN", orgCode="8", orgSName="研究机构",
                     infoCode="AP202512" + str(1000 + idx), title="调研记录", publishDate="2025-12-23 00:00:00.000",
                     predictThisYearEps="0", predictNextYearEps="-1.11", predictNextTwoYearEps=None,
                     indvAimPriceL="8", indvAimPriceT="8.00", actualLastYearEps=9), **changes)


def page(n=1, hits=1, **metadata):
    rows = [publication(i) for i in range((n - 1)*20, min(hits, n*20))]
    return dict(dict(pageNo=n, hits=hits, size=len(rows), TotalPage=(hits+19)//20, currentYear=2026, data=rows),
                **metadata)


def query(key=WINDOW + "1", previous=None):
    return discovery_sources.fetch(key, DATA, FIRST, previous or [])


def action(receipt):
    key = receipt["subject"] + "/" + receipt["tool"]
    return dict(tool="research_data", status=receipt["status"], key=key, receipt=receipt)


@pytest.fixture
def provider(monkeypatch):
    calls, answers = [], []

    def fetch(*args, **kwargs):
        calls.append((args, kwargs))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(analyst_reports, "fetch_page", fetch)
    return calls, answers


def test_individual_reports_not_inferred_consensus_or_fiscal_year_from_date(provider):
    calls, answers = provider
    assert "analyst_reports" in discovery_sources.catalog()
    payload = page(hits=2)
    payload["data"][1].update(publishDate="2025-04-01", predictNextYearEps="1", indvAimPriceT="9")
    answers.append(payload)
    receipt = query()
    assert receipt["status"] == "observed" and receipt["subject"] == A
    assert receipt["digest"] == _hash(receipt["result"]) and receipt["as_of"] == FIRST
    assert [str(v) for v in calls[0][0]] == [A, "2025-01-01", "2026-01-05", "1"]
    result = receipt["result"]
    assert result["hits"] == 2 and result["page"] == 1 and result["next_page"] is None
    assert result["start"] == "2025-01-01" and result["through"] == "2026-01-05"
    first, second = result["rows"]
    assert first["org_id"] == second["org_id"] == "8"
    assert first["id"] == "AP2025121000" and first["published"] == "2025-12-23"
    assert first["eps"] == {"2026": 0, "2027": -1.11} and first["target_price"] == "8.00"
    assert second["eps"]["2027"] == 1 and second["target_price"] == ""
    assert "actual" not in json.dumps(result)
    answers.append(page(currentYear=2027))
    old = query()["result"]
    assert not old["rows"][0]["eps"] and old["eps_gap"] == "ambiguous_forecast_year"


def test_gap_failure_and_recovery_are_distinct(provider):
    calls, answers = provider
    answers.extend([page(hits=0), requests.Timeout("private message"), page()])
    empty, failed, ok = [query() for _ in range(3)]
    assert empty["status"] == "unavailable" and empty["result"]["gap"] == "no_reports"
    assert failed["status"] == "execution_failed" and failed["result"] == {"cause": "Timeout"}
    assert ok["status"] == "observed" and len(calls) == 3


@pytest.mark.parametrize("key", [
    WINDOW+"0", WINDOW+"01", WINDOW+"2", WINDOW+"1/x", WINDOW+"1?text=x", WINDOW.replace(A, "999999.SH")+"1",
    WINDOW.replace("2026-01-05", FIRST)+"1", WINDOW.replace("2026-01-05", "2024-01-01")+"1",
    WINDOW.replace("2026-01-05", "2025-02-29")+"1", WINDOW.replace("2026-01-05", "20260102")+"1",
])
def test_invalid_date_or_unseen_page_never_queries_provider(provider, key):
    assert query(key)["status"] == "unavailable"
    assert not provider[0]


@pytest.mark.parametrize("change", [
    dict(stockCode=B[:6]), dict(market="BEIJING"), dict(publishDate=FIRST), dict(publishDate="2024-12-31"),
    dict(infoCode="not-an-id"), dict(orgCode=""), dict(predictNextYearEps=True),
    dict(predictNextYearEps="nan"), dict(predictThisYearEps="Infinity"), dict(predictNextTwoYearEps=[]),
])
def test_non_public_or_malformed_data_fails_closed(provider, change):
    payload = page()
    payload["data"][0].update(change)
    provider[1].append(payload)
    assert query()["status"] == "execution_failed"


@pytest.mark.parametrize("change", [
    dict(size=0), dict(TotalPage=2), dict(hits=2), dict(pageNo=True), dict(pageNo=2), dict(data=[None]),
    dict(data=[publication(1), publication(1)], size=2, hits=2),
    dict(data=[publication(2), publication(1, publishDate="2026-01-04")], size=2, hits=2),
])
def test_incomplete_page_is_not_an_observation(provider, change):
    payload = page()
    payload.update(change)
    provider[1].append(payload)
    assert query()["status"] == "execution_failed"


def test_read_more_binds_prior_pages_without_limiting_window_depth(provider):
    calls, answers = provider
    answers.extend([page(1, 41), page(2, 41), page(3, 41)])
    p = action(query())
    assert p["receipt"]["result"]["next_page"] == 2
    for key in (WINDOW.replace(A, B)+"2", WINDOW+"3", WINDOW.replace("01-05", "01-04")+"2"):
        assert query(key, [p])["status"] == "unavailable"
    assert query(WINDOW+"2", [dict(p, tool="independent")])["status"] == "unavailable"
    assert len(calls) == 1
    q = action(query(WINDOW+"2", [p]))
    assert q["receipt"]["result"]["next_page"] == 3
    last = query(WINDOW+"3", [p, q])
    assert len(last["result"]["rows"]) == 1 and last["result"]["next_page"] is None
    assert query(WINDOW+"4", [p, q, action(last)])["status"] == "unavailable"
    tampered = deepcopy(p)
    tampered["receipt"]["result"]["hits"] = 40
    with pytest.raises(ValueError, match="证据"):
        query(WINDOW+"2", [tampered])
    assert len(calls) == 3


@pytest.mark.parametrize("conflict", ["same_report", "later_date", "shifted_hits", "shifted_year"])
def test_mutating_provider_between_pages_cannot_be_combined(provider, conflict):
    second = page(2, 21)
    if conflict == "same_report":
        second["data"] = [publication(0)]
    elif conflict == "later_date":
        second["data"][0]["publishDate"] = "2026-01-05"
    elif conflict == "shifted_hits":
        second = page(2, 22)
    else:
        second["currentYear"] = 2027
    provider[1].extend([page(1, 21), second])
    assert query(WINDOW+"2", [action(query())])["status"] == "execution_failed"


def test_publications_are_reviewable_support_never_a_new_primary_business_fact(provider):
    provider[1].append(page())
    r = action(query())
    actions = [*observed(FIRST, A+"/financials"), r]
    note = proposal(subject=A, members=None, support=[r["key"]])
    assert decide(dict(note, source=r["key"], support=[]), actions=actions)["status"] == "invalid"
    assert decide(proposal(support=[r["key"]]), actions=actions)["status"] == "invalid"
    note = decide(note, actions=actions)["decision"]
    proof = discovery_followup.evidence(note, dict(day=FIRST, actions=actions))
    row = proof["observations"][1]
    assert row["publications"]["rows"][0]["id"] == "AP2025121000"
    assert "研报" in discovery_review._source_name(row["tool"], row["key"])
    r["receipt"]["result"]["rows"][0]["eps"]["2026"] = 10
    assert discovery_followup.evidence(note, dict(day=FIRST, actions=actions))["status"] == "unavailable"


MARKET = WINDOW.replace(A, "MARKET")


def test_market_publications_allow_screening_without_granting_issuer_evidence(provider):
    from trade_compass_agent.evaluation.discovery_sampling import draw

    calls, answers = provider
    assert "MARKET/analyst_reports/" in discovery_sources.catalog()["analyst_reports"]
    payload = page(hits=4)
    payload["data"][1].update(stockCode=B[:6], predictNextYearEps=2)
    payload["data"][2].update(stockCode="689999", market="SHANGHAI", title="目录外资料")
    payload["data"][3].update(stockCode="920001", market="BEIJING", orgCode="9")
    answers.append(payload)
    data = {**DATA, "920001.BJ": dict(today=dict(SECUCODE="920001.BJ", TRADE_DATE=FIRST))}
    receipt = discovery_sources.fetch(MARKET+"1", data, FIRST, [])
    assert receipt["status"] == "observed" and receipt["subject"] == "MARKET"
    assert [str(v) for v in calls[0][0]] == ["MARKET", "2025-01-01", "2026-01-05", "1"]
    result = receipt["result"]
    assert result["hits"] == 4 and result["outside"] == 1 and result["next_page"] is None
    assert [r["subject"] for r in result["rows"]] == [A, B, "920001.BJ"]
    assert result["rows"][1]["eps"]["2027"] == 2
    assert "目录外资料" not in json.dumps(receipt, ensure_ascii=False)
    assert "689999" not in str(receipt) and "actualLastYearEps" not in str(receipt)
    assert _hash(result) == receipt["digest"]
    listing = action(receipt)
    note = proposal(subject=A, members=None, support=[])
    assert decide(dict(note, source=listing["key"]), actions=[listing])["status"] == "invalid"
    records = [*observed(FIRST, A+"/financials"), listing]
    assert decide(dict(note, support=[listing["key"]]), actions=records)["status"] == "invalid"
    sample = draw({c: dict(today=dict(BOARD_NAME="行业")) for c in data}, [listing], "seed")
    assert {g["access"] for g in sample["strata"]} == {"no_request"}


@pytest.mark.parametrize("conflict", ["none", "duplicate", "later", "shifted", "year"])
def test_market_continuation_across_an_entire_out_of_scope_page(provider, conflict):
    calls, answers = provider
    first, second = page(1, 21), page(2, 21)
    for row in first["data"]:
        row.update(stockCode="689999", market="SHANGHAI")
    if conflict == "duplicate":
        second["data"][0]["infoCode"] = first["data"][1]["infoCode"]
    elif conflict == "later":
        second["data"][0]["publishDate"] = "2026-01-03"
    elif conflict == "shifted":
        second = page(2, 22)
    elif conflict == "year":
        second["currentYear"] = 2027
    answers.extend([first, second])
    prior = action(query(MARKET+"1"))
    result = prior["receipt"]["result"]
    assert result["outside"] == 20 and not result["rows"] and result["next_page"] == 2
    assert query(WINDOW+"2", [prior])["gap"] == "unseen_publication_page"
    assert query(MARKET+"2", [dict(prior, status="unavailable")])["gap"] == "unseen_publication_page"
    assert discovery_sources.fetch(MARKET+"2", {B: DATA[B]}, FIRST, [prior])["gap"] == "unseen_publication_page"
    assert len(calls) == 1
    next_page = query(MARKET+"2", [prior])
    if conflict == "none":
        assert next_page["status"] == "observed"
        assert next_page["result"]["rows"][0]["subject"] == A
    else:
        assert next_page["status"] == "execution_failed"


@pytest.mark.parametrize("change", [
    dict(market="SHANGHAI"), dict(stockCode="broken"), dict(market="unknown"),
    dict(infoCode="missing"), dict(publishDate="2026-01-06"),
])
def test_market_rejects_incoherent_identity_or_time(provider, change):
    payload = page()
    payload["data"][0].update(change)
    provider[1].append(payload)
    assert query(MARKET+"1")["status"] == "execution_failed"


def test_market_respects_publication_window_empty_errors_and_revisions(provider):
    calls, answers = provider
    for key in ("MARKET/quality", "MARKET/pdf/AN1", MARKET+"2", MARKET.replace("01-05", "01-06")+"1"):
        assert query(key)["status"] == "unavailable"
    assert not calls
    answers.extend([page(hits=0), requests.Timeout(), page(currentYear=2027)])
    gap = query(MARKET+"1")
    assert gap["status"] == "unavailable" and gap["result"]["gap"] == "no_reports"
    assert query(MARKET+"1")["status"] == "execution_failed"
    old = query(MARKET+"1")["result"]
    assert old["eps_gap"] == "ambiguous_forecast_year" and not old["rows"][0]["eps"]


def test_daily_agent_can_use_market_pages_before_an_issuer_and_reopen_without_refetch(tmp_path, monkeypatch, provider):
    import sys
    from types import SimpleNamespace
    from test_discovery_resident import at
    from test_discovery_settings import change, cycle, mock_research
    from test_discovery_worker import setup
    from trade_compass_agent.bots import discovery as worker, discovery_settings as daily
    from trade_compass_agent.bots.runtime import BotSupervisor
    from trade_compass_agent.bots.store import BotService
    from trade_compass_agent.evaluation import discovery_method_audit as audit

    service, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    provider[1].extend([page(1, 21), page(2, 21), page()])

    def investigate(execute):
        def use(name, **values):
            return json.loads(execute(SimpleNamespace(name=name, arguments=json.dumps(values))))

        def get(key):
            return use("research_data", key=key)

        assert "MARKET/" in get("catalog")["analyst_reports"]
        assert get(MARKET+"2")["gap"] == "unseen_publication_page"
        first = get(MARKET+"1")
        assert first["result"]["next_page"] == 2
        assert get(MARKET+"1")["status"] == "duplicate"
        assert get(MARKET+"2")["result"]["rows"][0]["subject"] == A
        assert get(WINDOW+"1")["result"]["rows"][0]["id"] == first["result"]["rows"][0]["id"]
        if sys.platform == "darwin":
            source = f"print(evidence['{MARKET}2']['result']['rows'][0]['subject'])"
            assert use("run_python", code=source)["output"] == A+"\n"

    calls = mock_research(monkeypatch, investigate)
    daily.configure(service, cfg, args.bot_id, change(local_updates=True))
    for _ in range(2):
        sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
        try:
            cycle(sup)
        finally:
            sup.stop()
    stored = BotService(cfg.data_dir, cfg.memory_dir)
    report, = worker.history(stored, args.bot_id)["native_reports"]
    assert not report["failure"] and not stored.snapshot(args.bot_id)["messages"]
    assert len(calls) == 1 and len(provider[0]) == 3
    if sys.platform == "darwin":
        root = cfg.data_dir/"discovery"/args.bot_id
        i = len(report["actions"])-1
        _, evidence = audit.original_inputs(root, report, i)
        assert evidence[MARKET+"2"]["result"]["rows"][0]["subject"] == A
        changed = deepcopy(report)
        changed["actions"][1]["receipt"]["result"]["rows"][0]["eps"]["2027"] = 4
        with pytest.raises(ValueError):
            audit.original_inputs(root, changed, i)
