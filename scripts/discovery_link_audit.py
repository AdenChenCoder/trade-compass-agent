"""Offline review of public two-sided research. Never infer an account or send alerts."""
from datetime import date
from itertools import combinations
import re

from trade_compass_agent.evaluation.agent_research import _hash


def _bound(code, first):
    if not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", code):
        return False
    header = first[:500]
    ids = re.findall(r"(?:证券|股票)代码\s*[:：]?\s*([0-9]{6})(?![0-9])", header)
    covers = re.findall(r"公司代码\s*[:：]?\s*([0-9]{6})(?![0-9])", header)
    if covers and not re.search(r"公司代码\s*[:：]?\s*[0-9]{6}\s*公司简称\s*[:：]", header):
        return False
    return set(ids + covers) == {code[:6]}


def assess(day, documents, result):
    """Bind proposals to independently captured issuer pages before local comparison."""
    if result["issuers"].keys() != documents.keys():
        raise ValueError("issuer coverage mismatch")
    sources = {}
    for code, doc in documents.items():
        note = result["issuers"][code]
        article, _, timestamp = doc["article"]
        pages = {p["page"]: p["text"] for p in doc["doc"]["pages"]}
        quote = "".join(note["quote"].split())
        if (len(pages) != len(doc["doc"]["pages"]) or note["source"] != article
                or not re.fullmatch(r"AN[0-9]{18}", article)
                or date.fromisoformat(timestamp[:10]) > day
                or not _bound(code, pages[1])
                or type(note["page"]) is not int or len(quote) < 6
                or quote not in "".join(pages.get(note["page"], "").split())
                or not all(note[k].strip() for k in ("driver", "pricing", "test"))):
            raise ValueError("invalid issuer evidence")
        sources[code] = _hash(doc)
    links = {}
    for link in result["links"]:
        key = tuple(sorted((link["a"], link["b"])))
        if (key[0] == key[1] or not set(key) <= sources.keys() or key in links
                or not link["reason"].strip() or not link["invalidate"].strip()):
            raise ValueError("invalid comparison")
        links[key] = link
    return dict(day=day.isoformat(), sources=sources, result_hash=_hash(result), pairs=[
        dict(subjects=[a, b], status="hypothesis" if (a, b) in links else "unestablished",
             tests=[result["issuers"][k]["test"] for k in (a, b)], proposal=links.get((a, b)))
        for a, b in combinations(sorted(sources), 2)])


def revisit(record, original, result, day, current):
    """Recompute from frozen inputs. New or missing evidence never validates the old thesis."""
    origin = date.fromisoformat(record["day"])
    if day <= origin or record != assess(origin, original, result):
        raise ValueError("unverified history")
    rows = []
    for pair in record["pairs"]:
        if pair["status"] != "hypothesis":
            continue
        missing, changed = [], []
        for code in pair["subjects"]:
            if code not in current:
                missing.append(code)
                continue
            doc = current[code]
            if _hash(doc) == record["sources"][code]:
                continue
            first = [p["text"] for p in doc["doc"]["pages"] if p["page"] == 1]
            if len(first) != 1 or not _bound(code, first[0]):
                raise ValueError("wrong issuer")
            stamp = date.fromisoformat(doc["article"][2][:10])
            if stamp > day or stamp < date.fromisoformat(original[code]["article"][2][:10]):
                raise ValueError("outside observation")
            changed.append(code)
        rows.append(dict(pair=pair, missing=missing, changed=changed,
                         state="gap" if missing else "review" if changed else "unchanged"))
    return rows


def challenge(record, original, result, review, library):
    """Require a second, bilateral reading. Keep every dependency, including ancillary reports."""
    origin = date.fromisoformat(record["day"])
    if record != assess(origin, original, result):
        raise ValueError("unverified proposal")
    expected = {tuple(p["subjects"]) for p in record["pairs"] if p["status"] == "hypothesis"}
    rows = []
    for item in review:
        key = tuple(sorted((item["a"], item["b"])))
        if key not in expected or item["finding"] not in {"limited", "unsupported"}:
            raise ValueError("unbound review")
        expected.remove(key)
        receipts = {}
        for citation in item["sources"]:
            code, article, page = (citation[k] for k in ("code", "article", "page"))
            doc = library[code][article]
            pages = {p["page"]: p["text"] for p in doc["doc"]["pages"]}
            quote = "".join(citation["quote"].split())
            if (code not in key or doc["article"][0] != article or not _bound(code, pages[1])
                    or len(pages) != len(doc["doc"]["pages"]) or type(page) is not int
                    or date.fromisoformat(doc["article"][2][:10]) > origin or len(quote) < 6
                    or quote not in "".join(pages.get(page, "").split())):
                raise ValueError("unbound challenge")
            receipts.setdefault(code, {})[article] = _hash(doc)
        if not item["next"].strip() or not item["reason"].strip():
            raise ValueError("missing falsification")
        status = item["finding"] if set(receipts) == set(key) else "gap"
        rows.append(dict(subjects=list(key), status=status, sources=receipts, review=item))
    if expected:
        raise ValueError("unreviewed proposal")
    return dict(origin=_hash(record), rows=rows)


def review_due(record, original, result, review, library, saved, day, current, current_library):
    """Reconstruct both sides before evaluating an updated report catalogue."""
    if saved != challenge(record, original, result, review, library):
        raise ValueError("unverified review")
    history = revisit(record, original, result, day, current)
    proposals = {tuple(r["pair"]["subjects"]): r for r in history}
    rows = []
    for row in saved["rows"]:
        old = proposals[tuple(row["subjects"])]
        missing, changed = set(old["missing"]), set(old["changed"])
        for code, refs in row["sources"].items():
            for article, digest in refs.items():
                doc = current_library.get(code, {}).get(article)
                if doc is None:
                    missing.add(code)
                elif _hash(doc) != digest:
                    stamp = date.fromisoformat(doc["article"][2][:10])
                    prior = date.fromisoformat(library[code][article]["article"][2][:10])
                    if (doc["article"][0] != article or not prior <= stamp <= day
                            or not _bound(code, doc["doc"]["pages"][0]["text"])):
                        raise ValueError("unbound revision")
                    changed.add(code)
        if missing or row["status"] == "gap":
            state = "gap"
        else:
            state = "review" if changed else "unchanged"
        rows.append(dict(subjects=row["subjects"], state=state, changed=sorted(changed),
                         missing=sorted(missing), invalidate=old["pair"]["proposal"]["invalidate"],
                         next_test=row["review"]["next"]))
    return rows
