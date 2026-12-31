"""Opt-in watches, settled research feedback and issuer-bound public catalogues."""
from collections import Counter
from datetime import date, timedelta
import json

import requests

from trade_compass_agent.data.providers import ProviderError
from trade_compass_agent.data.announcements import announcement_page, document_url, equity_issuers
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_shadow import _numeric

PROMPT = """
research_history 按研究方法汇总本账本的已结案复核。changed 是唤醒后判断改变次数，不能当胜率。
选题时考虑反证与缺口，勿因样本少就排除新方向。wake 存在时先复核原问题及证伪条件，触发本身不证明机会。
个股复核选 next_observation 必须附 watch，登记后仅命中或指定到期复核才唤醒。无可检验的下一步则 close。
filing_search 仅提供同公司近期公告索引，不证明正文。只在需要时按返回的可用 pdf 键继续核实。
"""


def catalogue(code, day, first=None, *, cutoff=None):
    start = first or day - timedelta(days=89)
    data = announcement_page(code[:6], size=20, page=1, markets="A", first=start, last=day)
    items, dates = {}, {}
    for row in data["list"]:
        article = row["art_code"]
        if not document_url(article) or code[:6] not in equity_issuers(row["codes"]):
            raise ValueError("unbound article")
        if not row["eiTime"] or not start <= date.fromisoformat(row["notice_date"][:10]) <= day:
            raise ValueError("invalid article date")
        if cutoff:
            from trade_compass_agent.evaluation.discovery_notice_window import entry_time
            stamp = entry_time(row)
            if not stamp or stamp > cutoff:
                continue
        if date.fromisoformat(row["eiTime"][:10]) <= day:
            dates[article] = row["notice_date"][:10]
            items[article] = [article, row["title"][:40] if first else row["title"][:120], row["eiTime"][:19]]
    if first:
        return dict(articles=list(items.values()), dates=dates, partial=len(items) < int(data["total_hits"]))
    if not items:
        return dict(gap="no_visible_articles")
    return dict(articles=list(items.values()), partial=len(items) < int(data["total_hits"]), since=str(start))


def menu(state, topic, base, view):
    if not state.get("tracking"):
        return
    view["catalogue_enabled"] = True
    if state.get("marginal"):
        view["estimates_enabled"] = True
        if state.get("gap_mode"):
            view["revisions_enabled"] = True
    view["公告ID标题入库时间节选"].extend((view.get("跟踪") or {}).get("articles", []))
    catalogues = ["filing_search"]
    if state.get("expectations"):
        from trade_compass_agent.evaluation.discovery_sections import enable
        enable(state, topic, base, view)
        if "filing_sections" in state:
            from trade_compass_agent.evaluation.discovery_guidance import options
            view["price_report_scenarios"] = True
            view["prior_reports"] = options(state, topic, base)
            catalogues.extend(view["prior_reports"])
            if state.get("check_distributions"):
                from trade_compass_agent.evaluation.discovery_distribution import eligibility
                view["check_distributions"] = True
                if before := eligibility(state, topic, base):
                    view["distribution_before"] = before
                    catalogues.append("distribution_index")
        view["expectations_enabled"] = True
        catalogues.append("report_index")
    for tool in catalogues:
        key = base + "/online/" + tool
        if key in topic["documents"]:
            doc = state["docs"][key]
            receipt = json.loads(doc["text"])
            if (doc["id"] != key or receipt["digest"] != _hash(receipt["result"]) or receipt["tool"] != tool
                    or base != f"{receipt['as_of']}/{receipt['subject']}" or base != f"{doc['available']}/{doc['subject']}"):
                raise ValueError("unbound announcement catalogue")
            if tool in view.get("prior_reports", {}) and receipt["status"] == "observed":
                if receipt["result"]["period"] != view["prior_reports"][tool]:
                    raise ValueError("changed comparison period")
            if receipt["status"] == "observed":
                view["公告ID标题入库时间节选"].extend(receipt["result"]["articles"])


def supplement(state, current):
    """Freeze supplemental inputs inside the same immutable daily receipt."""
    from trade_compass_agent.evaluation.discovery_online import _load, summarize
    day = date.fromisoformat(current["day"])
    for t in state["topics"].values():
        w = t.get("watch")
        if not w or w["state"] != "waiting" or w["kind"] == "close":
            continue
        code = t["subject"]
        try:
            if w["kind"] == "new_report":
                if w.get("version") == 2:
                    result = summarize(_load(code, day, "issued_reports"), code, day, "financials", {}, before_close=True)
                    # A revision to a prior period can prevent a comparison without
                    # obscuring whether a later period was released. Scope this when
                    # freezing the watch so old observations still replay verbatim.
                    if result.get("rows") and result["missing"]:
                        baseline = w["report_after"]
                        result["history_missing"] = [p for p in result["missing"] if p <= baseline]
                        result["missing"] = [p for p in result["missing"] if p > baseline]
                else:
                    result = summarize(_load(code, day, True), code, day, "financials", {})
            else:
                # Overlap the last observation to catch late ingestion, dedup by article ID.
                result = catalogue(code, day, date.fromisoformat(w.get("cursor", w["after"])))
        except (ProviderError, requests.RequestException, TimeoutError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
            result = dict(gap="execution_failed", cause=type(exc).__name__)
        current.setdefault("tracking", {})[code] = result


def evaluate(w, view, day):
    quote = view["本日"]
    if quote["SECUCODE"] != w["subject"] or quote.get("TRADE_DATE", day)[:10] != day:
        raise ValueError("wrong watch observation")
    if w["kind"] == "close":
        prev = view.get("前次") or {}
        price, rate, old = quote.get("CLOSE_PRICE"), quote.get("CHANGE_RATE"), prev.get("CLOSE_PRICE")
        if (not all(_numeric(x) for x in (price, rate, old)) or min(price, old) <= 0
                or abs(100*(price/old-1)-rate) > 0.02):
            return "price_gap"
        hit = price >= w["threshold"] if w["operator"] == "gte" else price <= w["threshold"]
        return "hit" if hit else "unchanged"
    extra = (view.get("跟踪") or {})
    if not extra or extra.get("gap"):
        return extra.get("gap", "incomplete")
    if w["kind"] == "comparison":
        return "hit" if (w["after"] < day == w["until"] and extra.get("comparisons")
                         and w.get("comparison_hash") == _hash(extra["comparisons"])) else "incomplete"
    if w["kind"] == "new_filing":
        for article, _, stamp in extra["articles"]:
            visible = max(stamp[:10], extra["dates"][article])
            if article not in w["known"] and w["after"] < visible <= min(day, w["until"]):
                return "hit"
        if extra["partial"]:
            return "incomplete"
    else:
        row = extra["rows"][0]
        if row["SECUCODE"] != w["subject"] or not all(
                row["REPORTDATE"][:10] <= row[k][:10] <= min(day, w["until"])
                for k in ("UPDATE_DATE", "NOTICE_DATE", "EITIME")) or row["EITIME"][:10] >= day:
            return "report_gap"
        if w.get("version") == 2:
            end = date.fromisoformat(row["REPORTDATE"][:10])
            visible = max(row[k][:10] for k in ("UPDATE_DATE", "NOTICE_DATE", "EITIME"))
            if visible >= day or (end.month, end.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}:
                return "report_gap"
            if visible <= w["after"]:
                return "report_gap" if extra["missing"] else "unchanged"
        if row["REPORTDATE"][:10] > w["report_after"]:
            return "hit"
        if extra["missing"]:
            return "report_gap"
    return "unchanged"


def observation(w, view, day):
    """The worker and a later reader of its wake receipt must agree on what prompted a review."""
    outcome = evaluate(w, view, day) if view is not None else "missing"
    if day > w["until"] and w["kind"] == "close":
        outcome = "outside_window"
    if outcome == "hit":
        return outcome, "hit"
    if day >= w["until"] and w["on_expiry"] == "review" and view is not None:
        return outcome, "expiry"
    return outcome, None


def observe(t, doc, day):
    w = t["watch"]
    if doc and (doc.available.isoformat() != day or doc.id != f"{day}/{t['subject']}"):
        raise ValueError("invalid watch source")
    outcome, cause = observation(w, json.loads(doc.text) if doc else None, day)
    record = dict(day=day, outcome=outcome, digest=_hash(doc.model_dump(mode="json")) if doc else None)
    w["observations"].append(record)
    if outcome in {"hit", "unchanged"}:
        w["cursor"] = day
    if cause:
        w.update(state="ready", cause=cause, source=doc.id)
        t["reserve"] = 1
    elif day >= w["until"] and w["on_expiry"] == "expire":
        w.update(state="expired")
        t.update(status="closed", reserve=0)
    return record


def settle(s, key, t, result):
    old = t.get("watch")
    if old:
        old.update(state="settled")
    assessment = result["assessment"]
    s.setdefault("research_outcomes", []).append(dict(
        topic=key, index=s["index"], method=result["method"], verdict=result["verdict"],
        changed=bool(old and t["previous"]["verdict"] != result["verdict"]),
        supported=bool(assessment.get("supporting_ids")), gaps=len(result["gain"]["gaps"]),
        wake=old, reason=result["change_reason"]))
    if draft := result.get("proposal"):
        view = json.loads(s["docs"][draft["source_id"]]["text"])
        menu(s, t, draft["source_id"], view)
        known = set(old["known"] if old else [])
        known.update(a[0] for a in view["公告ID标题入库时间节选"])
        t["watch"] = dict(draft, state="waiting", observations=[],
                          known=sorted(known),
                          registration=_hash([s["plan"], key, t["revision"], draft["id"]]))


def context(s, t, packet):
    history = {}
    for item in s.get("research_outcomes", []):
        stats = history.setdefault(item["method"], Counter())
        stats.update([item["verdict"]])
        for name in ("changed", "supported", "gaps"):
            stats[name] += int(item[name])
        if item["verdict"] == "weakens":
            stats["last_counterexample"] = item["reason"]
    packet["research_history"] = history
    if t.get("watch"):
        packet["wake"] = t["watch"]


def maintenance_articles(state, before, current):
    """Only newly visible, same-issuer filings can wake a previously closed judgment."""
    from trade_compass_agent.evaluation.discovery_shadow import _visible
    _, titles = _visible(current)
    day = current["day"]
    result = {}
    for key, topic in state["topics"].items():
        previous = topic.get("previous") or {}
        code = topic["subject"]
        if (topic["status"] != "closed" or topic.get("taken_over") or previous.get("proposal")
                or not previous.get("expectation") or previous.get("action") != "close"
                or (topic.get("watch") or {}).get("state") not in (None, "settled")):
            continue
        known = set(state.get("maintenance_seen", {}).get(key, [])) | before["notices"].keys()
        for source in topic["documents"]:
            if "/online/" not in source:
                known.update(a[0] for a in json.loads(state["docs"][source]["text"]).get("公告ID标题入库时间节选", []))
        fresh = [a for a in titles.get(code[:6], []) if a[0] not in known
                 and current["notices"][a[0]].get("notice_date", "")[:10] == day]
        if fresh:
            result[code] = fresh
    return result


def activate(s, key, topic, doc):
    """Bind a runtime disclosure event separately from the immutable model answer."""
    from types import SimpleNamespace
    from trade_compass_agent.evaluation.discovery_value import Watch, proposal

    view = json.loads(doc.text)
    extra = view.get("跟踪") or {}
    if not extra.get("maintenance"):
        return
    prior = topic["previous"]
    event = next(e for e in reversed(s["events"]) if e["topic"] == key and e["action"] == "reviewed")
    if (prior != event["result"] or prior["action"] != "close" or topic["status"] != "closed"
            or (topic.get("watch") or {}).get("state") not in (None, "settled")):
        raise ValueError("stale maintenance target")
    code = topic["subject"]
    after = max(s["docs"][i]["available"] for i in prior["evidence"])
    base = s["docs"][f"{after}/{code}"]
    comparisons = extra.get("comparisons")
    if comparisons:
        from trade_compass_agent.evaluation.discovery_value import ComparisonWatch
        rule = ComparisonWatch(kind="comparison", until=doc.available, on_expiry="expire",
                               on_hit="独立核实关联前提变化是否影响原比较")
    else:
        rule = Watch(kind="new_filing", until=doc.available, on_expiry="expire", on_hit="核对新增公告是否推翻原判断")
    answer = SimpleNamespace(watch=rule, question=prior["question"], falsifier=prior["expectation"]["invalidate"])
    draft = proposal(topic, answer, base, date.fromisoformat(after))
    known = s.setdefault("maintenance_seen", {}).setdefault(key, [])
    ids = [a[0] for a in extra["articles"]]
    if not draft or not (ids or comparisons) or set(ids).intersection(known) or doc.id != f"{doc.available}/{code}":
        raise ValueError("invalid maintenance disclosure")
    s.setdefault("maintenance", {}).setdefault(key, {})[after] = dict(
        proposal=draft, watch=rule.model_dump(mode="json"), judgment=_hash(prior))
    topic.update(status="open", watch=dict(draft, state="waiting", observations=[], known=list(known),
                                        registration=_hash([s["plan"], key, topic["revision"], draft["id"]])))
    if comparisons:
        topic["watch"]["comparison_hash"] = _hash(comparisons)
    known.extend(ids)


def linked(s, topic, wake):
    prior = topic["previous"]
    if prior.get("proposal"):
        return prior["proposal"]["id"] == wake["id"]
    entry = s.get("maintenance", {}).get(s["lease"]["key"], {}).get(wake["after"])
    return bool(entry and entry["judgment"] == _hash(prior) and entry["proposal"]["id"] == wake["id"])
