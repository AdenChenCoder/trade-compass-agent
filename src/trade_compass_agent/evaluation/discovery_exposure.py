"""Public earnings-guidance explanations. Discovery hints only, never model citations."""
from collections import defaultdict
from datetime import date, datetime, timedelta
import requests

from trade_compass_agent.evaluation import discovery_survey as survey
from trade_compass_agent.llm.providers import check_execution_active


def capture(day, market):
    first = day - timedelta(days=365)
    try:
        rows = survey._rows(
            survey.ex.GUIDANCE, "SECUCODE,REPORT_DATE,NOTICE_DATE,CHANGE_REASON_EXPLAIN",
            f"""(NOTICE_DATE>='{first}')(PREDICT_FINANCE_CODE="004")(NOTICE_DATE<'{day}')""",
            "SECURITY_CODE,REPORT_DATE,NOTICE_DATE", ("SECUCODE", "REPORT_DATE", "NOTICE_DATE"))
        records = {}
        for row in rows:
            code = row["SECUCODE"]
            if code not in market:
                continue
            issued = date.fromisoformat(row["NOTICE_DATE"][:10])
            period = date.fromisoformat(row["REPORT_DATE"][:10])
            if not first <= issued < day or market[code]["SECUCODE"] != code:
                raise ValueError("unbound explanation")
            text = row["CHANGE_REASON_EXPLAIN"]
            if text is None:
                continue
            if not isinstance(text, str):
                raise ValueError("invalid explanation")
            if text.strip():
                records.setdefault(code, []).append(dict(issued=str(issued), period=str(period), text=text))
    except (requests.RequestException, ValueError, KeyError, TypeError, ArithmeticError) as exc:
        check_execution_active()
        return dict(status="unavailable" if isinstance(exc, survey.Unavailable) else "execution_failed",
                    cause=type(exc).__name__)
    return dict(status="observed" if records else "unavailable", first=str(first), before=str(day),
                captured=datetime.now(survey.shadow.ZONE).isoformat(), records=records)


def _excerpt(text, term):
    # Context is a display excerpt, never an additional source or a filing quote.
    word = "".join(term.split())
    start = text.index(word)
    left, right = max(0, start - 36), start + len(word) + 36
    return ("…" if left else "") + text[left:right] + ("…" if right < len(text) else "")


def attach(current, pools, leads, excluded, existing, *, focus=None):
    source = current.get("public_explanations", {})
    if source.get("status") != "observed":
        return dict(status=source.get("status", "not_captured"))
    day = date.fromisoformat(current["day"])
    if source["before"] != str(day):
        raise ValueError("经营线索与行情日期不一致。")
    first = day - timedelta(days=365)
    if source["first"] != str(first):
        raise ValueError("经营线索的观察范围不一致。")
    boards = {code: name for name, pool in pools.items() for code in pool if code not in excluded}
    coverage = set()
    fresh = set()
    issuers = defaultdict(set)
    contexts = []
    for code, entries in source["records"].items():
        if code not in boards:
            continue
        check_execution_active()
        for entry in entries:
            if not first <= date.fromisoformat(entry["issued"]) < day:
                raise ValueError("经营线索超出观察日。")
            coverage.add(code)
            text = "".join(entry["text"].split())
            for lead in leads.values():
                terms = [t for t in lead["terms"] if "".join(t.split()) in text]
                if not terms:
                    continue
                if code not in existing:
                    fresh.add(code)
                row = lead["candidates"].setdefault(code, dict(board=boards[code], notices={}))
                for term in terms:
                    issuers[term].add(code)
                evidence = dict(issued=entry["issued"], period=entry["period"], terms=terms)
                row.setdefault("guidance", []).append(evidence)
                contexts.append((code, evidence, text))
    counts = {term: len(codes) for term, codes in issuers.items()}
    # All candidates remain eligible. Outside the selected sector expand the most
    # specific hits first; a broad term is still visible when inspecting its sector.
    minimum = min(counts.values(), default=0)
    for code, evidence, text in contexts:
        previews = {term: _excerpt(text, term) for term in evidence["terms"]
                    if boards[code] == focus or counts[term] == minimum}
        if previews:
            evidence["contexts"] = previews
    return dict(status="observed", issuers=len(coverage), new_matches=len(fresh), term_issuers=counts, captured=source["captured"])


def unmatched_context(current, pools, leads, excluded, packet):
    """After attach validates the frozen survey, show unranked business descriptions to Codex."""
    if "online" in packet or current.get("public_explanations", {}).get("status") != "observed":
        return {}
    members = set(packet.get("summaries", {})) if "direction" in packet else set()
    boards = set(packet.get("summaries", {}) if "market" in packet else packet.get("outside", {}))
    if not members and not boards:
        return {}
    matched = {code for lead in leads.values() for code in lead["candidates"]}
    records = current["public_explanations"]["records"]
    sector_examples, company_examples = {}, {}
    for board, pool in pools.items():
        check_execution_active()
        for code in pool:
            if (code in excluded or code in matched or not records.get(code)
                    or (board not in boards and code not in members)):
                continue
            # Recency chooses a preview, never eligibility or a causal ranking.
            entry = max(records[code], key=lambda r: (r["issued"], r["period"], r["text"]))
            text = " ".join(entry["text"].split())
            width = 200 if code in members else 96
            row = dict(code=code, issued=entry["issued"], period=entry["period"],
                       excerpt=text if len(text) <= width else text[:width] + "…")
            if code in members:
                company_examples[code] = row
            elif board not in sector_examples or (row["issued"], code) > (
                    sector_examples[board]["issued"], sector_examples[board]["code"]):
                sector_examples[board] = row
    return dict(sectors=sector_examples, members=company_examples) if sector_examples or company_examples else {}
