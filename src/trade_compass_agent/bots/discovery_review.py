"""Owner-only, local research previews. No delivery, trading or learned preferences."""
from __future__ import annotations

from collections import OrderedDict
from datetime import date, datetime
import json
from math import isclose, isfinite
from statistics import median
from threading import Lock
from types import SimpleNamespace
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator

from trade_compass_agent.bots import discovery_book
from trade_compass_agent.bots.models import Contract
from trade_compass_agent.bots.store import BotError, now
from trade_compass_agent.evaluation.agent_research import _hash

KINDS = {
    "financials": "累计财务数据", "income_yoy": "同期利润表", "quality": "财务质量指标",
    "quality_yoy": "同期财务质量", "cash_yoy": "同期现金流量表", "valuation": "历史估值",
    "analyst_reports": "机构研报明细", "analyst_eps": "机构盈利预测样本", "profit_guidance": "归母利润预告区间",
    "prior_period_index": "上年同期披露目录", "prior_year_index": "上年年报披露目录",
    "filing_search": "公告目录", "report_index": "定期披露目录", "price_path": "价格与股本变化",
    "distribution_index": "权益分派实施公告目录",
}


class Feedback(Contract):
    study_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    reaction: Literal["useful", "not_useful", "clear"]
    expected_revision: int = Field(strict=True, ge=0)
    request_id: str = Field(min_length=8, max_length=128)


def _load(service, db, bot_id):
    # Hold a single read snapshot for the Bot, its decisions and the feedback log.
    if not db.in_transaction:
        db.execute("BEGIN")
    bot = service._bot(db, bot_id)
    try:
        return bot, discovery_book.load(db, bot_id)
    except (TypeError, KeyError, ValueError) as exc:
        raise BotError("book_unavailable", "暂时无法读取研究记录，请检查本地数据。", 409) from exc


def _active(bot, s):
    from trade_compass_agent.evaluation.discovery_bot import BotDiscovery

    return bool(s and s.get("managed_enabled", True) and not (s.get("revoked") or s.get("paused") or s.get("sealed")) and BotDiscovery.authorized(bot))


def _validated_studies(bot_id, s):
    from trade_compass_agent.evaluation import discovery_lessons

    for event in reversed(s["events"]):
        if event["action"] != "reviewed" or not event["result"].get("expectation"):
            continue
        topic = s["topics"][event["topic"]]
        subject = topic["subject"]
        result = event["result"]
        keys = result["evidence"]
        day = max(s["docs"][key]["available"] for key in keys)
        date.fromisoformat(day)
        base = f"{day}/{subject}"
        source = json.loads(s["docs"][base]["text"])
        quote = source["本日"]
        proof = [s["docs"][key] for key in dict.fromkeys([base, *keys])]
        if (quote["SECUCODE"] != subject or quote["TRADE_DATE"][:10] != day
                or (event.get("evidence_hash") and event["evidence_hash"] != _hash(proof))):
            raise BotError("evidence_conflict", "行情与研究记录不一致，请核对原始资料。", 409)
        if not set(result["assessment"]["supporting_ids"]) <= set(keys):
            raise BotError("evidence_conflict", "研究引用缺少对应的资料。", 409)
        if result.get("hypothesis_check"):
            audit = json.loads(event["audit"]["output"])
            verified = discovery_lessons.Check.model_validate(audit["hypothesis_check"])
            if result.get("transfer"):
                transfer = discovery_lessons.Transfer.model_validate(audit["transfer"])
                if transfer.model_dump(mode="json") != result["transfer"]:
                    raise BotError("evidence_conflict", "复核方法与原判断不一致。", 409)
            if (verified.model_dump() != result["hypothesis_check"] or audit["evidence"] != keys
                    or audit.get("quote") != result.get("quote") or event["audit"]["provider"] != "codex"):
                raise BotError("evidence_conflict", "假设复核与原判断不一致。", 409)
        refs = [_reference(key, s, subject, day, result) for key in dict.fromkeys(keys)]
        # Stable across restarts and new market days. Never attach a reaction to a later revision.
        identity = _hash([bot_id, s["plan"], event["topic"], day, event["index"], result])
        reading = _market_reading(source, result, s["docs"], test_price_basis=s.get("test_price_basis", False),
                                  check_distributions=s.get("check_distributions", False))
        yield identity, day, topic, result, source, refs, event["index"], reading, event["topic"]


def _studies(bot_id, s):
    try:
        yield from _validated_studies(bot_id, s)
    except BotError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError, IndexError) as exc:
        raise BotError("evidence_conflict", "研究记录缺少可核对的资料，请检查原始记录。", 409) from exc


def _reference(key, state, subject, day, result):
    doc = state["docs"][key]
    data = json.loads(doc["text"])
    if doc["id"] != key or doc["subject"] != subject or doc["available"] > day:
        raise BotError("evidence_conflict", "研究引用对应的证券或日期已变化。", 409)
    if "/online/" not in key:
        if (key != f"{doc['available']}/{subject}" or data["本日"]["SECUCODE"] != subject
                or data["本日"]["TRADE_DATE"][:10] != doc["available"]):
            raise BotError("evidence_conflict", "研究记录和行情不匹配。", 409)
        return dict(kind="行情快照", day=doc["available"], status="snapshot")
    tool = data["tool"]
    if (data["subject"] != subject or data["as_of"] != doc["available"]
            or data["digest"] != _hash(data["result"]) or key != f"{doc['available']}/{subject}/online/{tool}"):
        raise BotError("evidence_conflict", "研究引用与原始资料不一致。", 409)
    item = dict(kind=KINDS.get(tool, "公开资料"), day=doc["available"], status=data["status"])
    if "quote_basis" in data:
        from trade_compass_agent.evaluation.discovery_baseline import QUOTE_TOOLS, frozen_quotes
        window = frozen_quotes(state, f"{doc['available']}/{subject}")
        if (not window or tool not in QUOTE_TOOLS
                or data["quote_basis"] != dict(first=window["first"], digest=_hash(window), reused=tool != window["first"])):
            raise ValueError("unbound quote evidence")
        item["reused"] = data["quote_basis"]["reused"]
    if tool.startswith("pdf/"):
        item.update(kind="公告正文", article=tool.split("/")[1])
        if data["status"] == "observed" and tool.count("/") > 1:
            from trade_compass_agent.evaluation.discovery_sections import added_sections
            parent = state["docs"][data["result"]["parent"]]
            blocks = added_sections(state, f"{doc['available']}/{subject}", parent)
            if blocks.get(tool) != data["result"]:
                raise ValueError("unbound publication excerpt")
        if data["status"] == "observed" and "through" in data["result"]:
            item.update(page=data["result"]["page"], through=data["result"]["through"],
                        truncated=data["result"]["truncated"])
    if key in result["assessment"]["supporting_ids"]:
        from trade_compass_agent.evaluation.discovery_methods import Fact, supports

        fact = Fact.model_validate(result["fact"]) if result.get("fact") else None
        if (doc["available"] != day or data["status"] != "observed"
                or not supports(SimpleNamespace(quote=result.get("quote"), fact=fact), data)):
            raise BotError("evidence_conflict", "引用内容与原始资料不符。", 409)
        if tool.startswith("pdf/"):
            item["quote"] = result.get("quote")
        elif fact:
            fields = data["result"].get("fields", {})
            label = fields.get(fact.field) if isinstance(fields, dict) else None
            label = label or {"BASIC_EPS": "基本每股收益", "MGJYXJJE": "每股经营现金流",
                              "TOTAL_OPERATE_INCOME": "营业总收入", "PARENT_NETPROFIT": "归母净利润",
                              "YSTZ": "营收同比（%）", "SJLTZ": "归母净利润同比（%）"}.get(fact.field)
            if label:
                item["quote"] = f"{fact.period} · {label} {fact.value:,}"
    return item


def _ratings(db, bot_id):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bot_discovery_feedback'").fetchone():
        return {}
    rows = db.execute("SELECT study_id, revision, reaction FROM bot_discovery_feedback WHERE bot_id=? "
                      "ORDER BY revision", (bot_id,))
    return {r["study_id"]: dict(revision=r["revision"], reaction=r["reaction"]) for r in rows}


def _outcome(index, day, subject, result, forecasts, latest, current):
    """Display at most one maturity record for this specific research decision."""
    matches = forecasts.get((day, subject), ())
    if not matches:
        return None
    try:
        row, = matches
        state, span = row["state"], row["sessions"]
        if (type(span) is not int or span < 1 or row["due"] != index+span
                or row["question"] != result["question"] or row["method"] != result["method"]
                or row.get("verdict") != result["expectation"]["verdict"]):
            raise ValueError("maturity identity changed")
        if state in {"pending", "revoked", "expired", "gap"}:
            return dict(state=state, sessions=span)
        end = date.fromisoformat(row["ended"])
        if (state != "scored" or row.get("missing") or row["due"] > current
                or not date.fromisoformat(day) < end <= date.fromisoformat(latest)):
            raise ValueError("invalid maturity window")
        factors = row["factors"]
        if (len(factors) < 6 or subject not in factors
                or any(type(v) not in (int, float) or not isfinite(v) or v < 0 for v in factors.values())):
            raise ValueError("invalid peer series")
        value = factors[subject]
        peers = median(v for k, v in factors.items() if k != subject)
        excess = 100*(value-peers)
        if (type(row["excess_pp"]) not in (int, float)
                or not isclose(excess, row["excess_pp"], abs_tol=1e-8)):
            raise ValueError("inconsistent peer comparison")
        return dict(state="scored", sessions=span, end=str(end), peers=len(factors)-1, excess_pp=excess,
                    stock_pct=100*(value-1), median_pct=100*(peers-1))
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        return dict(state="unverified")


def _market_reading(source, result, docs, *, test_price_basis=False, check_distributions=False):
    """Only show public, dated comparisons that can be traced to the frozen company snapshot."""
    estimates = result.get("expectations", {})
    sensitivity = estimates.get("report_sensitivity")
    forecast = estimates.get("guidance_sensitivity")
    if "pricing_tests" in estimates and not test_price_basis:
        raise ValueError("unexpected pricing tests")
    if (not test_price_basis and not result.get("screen") and not sensitivity and not forecast
            and result.get("peer_comparison") is None):
        return None
    from trade_compass_agent.evaluation.discovery_repricing import Move
    from trade_compass_agent.evaluation.discovery_survey import bound_release

    screen = result.get("screen") or {}
    row = source["本日"]
    day = date.fromisoformat(row["TRADE_DATE"][:10])
    details = dict(conflict=bool(screen.get("conflicts")))
    peer_comparison = result.get("peer_comparison")
    if peer_comparison is not None and not (screen.get("outlook") or {}).get("relative"):
        raise ValueError("missing peer comparison")
    if sensitivity or forecast or test_price_basis:
        from trade_compass_agent.evaluation.discovery_expectations import bridge, sources as eligible
        ids = estimates["sources"]
        if not set(ids) <= set(result["evidence"]) or any(docs[k]["available"] != str(day) for k in ids):
            raise ValueError("orphaned report scenario")
        sources = {k: json.loads(docs[k]["text"]) for k in ids}
        if not check_distributions and any(r["tool"] == "distribution_index" for r in sources.values()):
            raise ValueError("unexpected distribution index")
        if test_price_basis:
            receipts = {k: json.loads(docs[k]["text"]) for k in result["evidence"]
                        if "/online/" in k and docs[k]["available"] == str(day)}
            if sources != eligible(receipts) or len(sources) != len(ids):
                raise ValueError("incomplete pricing sources")
        choice = result.get("valuation_window")
        derived = bridge(sources, day, choice=choice, test_price_basis=test_price_basis)
        if choice and not derived.get("guidance_sensitivity", {}).get("selected"):
            raise ValueError("unbound valuation window")
        if derived.get("report_sensitivity") != sensitivity or derived.get("guidance_sensitivity") != forecast:
            raise ValueError("changed report scenario")
        if derived.get("pricing_tests") != estimates.get("pricing_tests"):
            raise ValueError("changed pricing tests")
        if not details["conflict"] and derived.get("pricing_tests"):
            details["pricing_tests"] = derived["pricing_tests"]
        if sensitivity:
            details["scenario"] = sensitivity
        if forecast:
            details["forecast"] = forecast
    if not screen:
        return details
    if (screen.get("movement") != source.get("估值变化") or screen.get("matched") != source.get("配对披露")
            or screen["base"] != f"{day}/{row['SECUCODE']}"):
        raise ValueError("screen evidence mismatch")
    if release := screen.get("matched"):
        details["release"] = bound_release(release, row["SECUCODE"], day).model_dump(mode="json")
    if screen.get("outlook") != source.get("待核预告"):
        raise ValueError("changed issuer outlook")
    if "quarter_comparison" in screen and not (screen.get("outlook") or {}).get("quarter"):
        raise ValueError("unbound quarterly comparison")
    if "recurring_quarter" in screen and not (screen.get("outlook") or {}).get("recurring"):
        raise ValueError("unbound adjusted comparison")
    if candidate := screen.get("outlook"):
        from trade_compass_agent.evaluation.discovery_outlook import Difference, bound, difference
        checked = bound(candidate, row["SECUCODE"], row["BOARD_NAME"], day)
        details["outlook"] = checked.model_dump(mode="json")
        if checked.quarter:
            from trade_compass_agent.evaluation.discovery_quarter import comparison
            prior = comparison(checked, day, docs, result["evidence"])
            if prior != screen.get("quarter_comparison") or prior and prior.get("gap") and not details["conflict"]:
                raise ValueError("changed quarterly comparison")
            if prior and not details["conflict"]:
                details["quarter_comparison"] = prior
        if checked.recurring:
            from trade_compass_agent.evaluation import discovery_recurring as recurring
            adjusted = recurring.comparison(checked, day, docs, result["evidence"])
            if adjusted != screen.get("recurring_quarter") or adjusted and adjusted.get("gap") and not details["conflict"]:
                raise ValueError("changed adjusted comparison")
            if not details["conflict"]:
                if pair := recurring.direction(candidate):
                    details["recurring_change"] = pair
                if adjusted:
                    details["recurring_quarter"] = adjusted
        if not checked.gap:
            change = difference(checked.price_pct, checked.peer_pct)
            use = "historical"
            if "relative" in candidate:
                if peer_comparison != "unused" and Difference.model_validate(peer_comparison) != change:
                    raise ValueError("different peer comparison")
                use = "unused" if peer_comparison == "unused" else "cited"
            details["peer_response"] = dict(**change.model_dump(), use=use)
    if move := screen.get("movement"):
        movement = Move.model_validate({k: v for k, v in move.items() if k != "first"})
        if movement.board != row["BOARD_NAME"] or date.fromisoformat(move["first"]) >= day:
            raise ValueError("incomparable estimates")
        details["movement"] = move
    return details


def _condition(s, key, result, day, pending, settled, later):
    """Resolve the original watch, not whichever watch happens to be on the topic today."""
    draft = result.get("proposal")
    if not draft:
        return None
    from trade_compass_agent.bots.discovery import watch_state
    from trade_compass_agent.evaluation.discovery_tracking import observation
    from trade_compass_agent.evaluation.discovery_value import Watch, report_basis

    try:
        subject = s["topics"][key]["subject"]
        fields = {k: v for k, v in draft.items() if k not in ("id", "state")}
        if fields["kind"] == "comparison":
            from trade_compass_agent.evaluation.discovery_value import ComparisonWatch
            rule = ComparisonWatch.model_validate(result["watch"])
        else:
            rule = Watch.model_validate(result["watch"])
        if (draft["id"] != _hash(fields) or fields["after"] != day or fields["subject"] != subject
                or fields["source_id"] != f"{day}/{subject}" or fields["source_hash"] != _hash(s["docs"][fields["source_id"]])
                or any(fields[k] != v for k, v in rule.model_dump(mode="json").items())):
            raise ValueError("invalid condition source")
        if draft["version"] == 2:
            baseline, doc = report_basis(s["docs"][fields["source_id"]], s["docs"])
            if (not baseline or fields["report_after"] != str(baseline) or fields["report_source_id"] != doc["id"]
                    or fields["report_source_hash"] != _hash(doc)):
                raise ValueError("invalid report anchor")
        matches = settled.get((key, draft["id"]), [])
        if matches:
            resolution, = matches
            w = resolution["wake"]
        else:
            w = s["topics"][key]["watch"]
        if (w["id"] != draft["id"] or any(w[k] != v for k, v in fields.items())
                or bool(matches) != (w["state"] == "settled")):
            raise ValueError("different condition")
        observations = w["observations"]
        last = observations[-1] if observations else None
        item = dict(kind=rule.kind, report_after=fields["report_after"], operator=rule.operator,
                    threshold=rule.threshold, until=str(rule.until),
                    on_hit=rule.on_hit, on_expiry=rule.on_expiry, last=last["day"] if last else None,
                    incomplete=sum(o["outcome"] not in {"hit", "unchanged", "outside_window"} for o in observations))
        state = watch_state(s["frontier"], w)
        item["covered_until"] = min(item["until"], s["frontier"].get("through") or item["until"])
        if state == "waiting":
            state = "waiting" if pending else "recorded"
        if state in {"ready", "running", "settled"}:
            doc = s["docs"][w["source"]]
            when = doc["available"]
            if (not last or when != last["day"] or w["source"] != f"{when}/{subject}" or doc["subject"] != subject
                    or not day < when <= s["frontier"]["day"] or last["digest"] != _hash(doc)):
                raise ValueError("unbound wake evidence")
            outcome, cause = observation(w, json.loads(doc["text"]), when)
            if not cause or w["cause"] != cause or last["outcome"] != outcome:
                raise ValueError("wrong wake cause")
            item["cause"] = cause
            if state == "settled":
                child = later[key, resolution["index"]]
                if child["day"] != when or child["subject"] != subject:
                    raise ValueError("unbound follow-up")
                item["next_id"] = child["id"]
        elif state == "expired":
            if not last or last["day"] < w["until"] or rule.on_expiry != "expire" or last["outcome"] == "hit":
                raise ValueError("inconsistent expiry")
        elif state not in {"waiting", "recorded", "revoked", "superseded", "taken_over", "window_ended"}:
            state = "interrupted"
        return dict(state=state, **item)
    except (TypeError, ValueError, KeyError, IndexError, AttributeError):
        return dict(state="unverified")


def _native_studies(bot_id, state):
    if not state.get("native_research"):
        return
    for event in reversed(state["events"]):
        if event["action"] != "native_report":
            continue
        report = event["result"]
        if report["failure"]:
            continue
        identity = _hash([bot_id, state["plan"], "native_report", event["index"], _hash(report)])
        yield identity, report


def _source_name(tool, key):
    if tool == "pdf":
        return "公告 " + key.split("/pdf/", 1)[1].split("/")[0]
    return KINDS.get(tool, "公开资料")


def _method_checks(studies, corrections):
    """Show subsequent checks separately from the original, immutable correction."""
    from trade_compass_agent.evaluation.discovery_method_audit import method_scope
    from trade_compass_agent.evaluation.discovery_workspace import Workspace

    if not corrections:
        return {}
    scopes = {}
    for _, report in studies:
        scope = method_scope(report)
        scopes.setdefault(scope, {})[report["day"]] = report

    checked = {}
    for reports in scopes.values():
        if not any(a.get("program_ref") or a.get("trial") or "forward" in a for r in reports.values() for a in r["actions"]):
            continue
        try:
            workspace = Workspace(reports)
            catalog = {v["program"]: v for group in workspace.method_catalog().values() for v in group}
        except (KeyError, ValueError, IndexError, TypeError, AttributeError):
            # A broken derived record cannot take away the owner's original report.
            for day, entries in corrections.items():
                for m in entries:
                    if day in reports and m["day"] in reports:
                        checked.setdefault(day, {})[m["program"]] = dict(state="unverified")
            continue
        for m in workspace.lessons:
            ref = m["program"]
            status = catalog[ref]
            if not m["trials"] and ref not in workspace.program_issues and not m.get("plans"):
                continue
            day = m["original"].partition("/")[0]
            rows = [dict(day=t["day"], impact=t["impact"], lesson=t["lesson"],
                         disposition=t.get("disposition", "keep"), same_output=t["same_output"])
                    for t in m["trials"]]
            check = dict(state=status["state"], trial_days=status["trial_days"], trials=rows)
            if m.get("plans"):
                check["plans"] = m["plans"]
            checked.setdefault(day, {})[ref] = check
    return checked


# Cache only a derived issue code. The study ID commits to the Bot, plan,
# event and entire original report. Position disambiguates sibling decisions.
# Eviction costs only a recheck, never history or research capacity.
_issues = OrderedDict()
_issue_lock = Lock()


def _claim_issue(identity, index, note, proof):
    from trade_compass_agent.evaluation.discovery_claims import conflict

    if not proof or proof["status"] != "observed" or note["action"] not in {"alert", "correct"}:
        return None
    key = (identity, index)
    with _issue_lock:
        if key in _issues:
            _issues.move_to_end(key)
            return _issues[key]
    issue = conflict(note, proof)
    with _issue_lock:
        _issues[key] = issue
        if len(_issues) > 4096:
            _issues.popitem(last=False)
    return issue


def native_reviews(bot_id, state, ratings, deliveries=None, *, scope=None):
    """Only explicit decisions receive a local delivery reference."""
    from trade_compass_agent.evaluation.discovery_followup import delivery_key, evidence, triggers, in_scope

    from trade_compass_agent.evaluation.discovery_method_audit import methods

    from trade_compass_agent.evaluation.discovery_native_comparison import review_pairs

    studies = list(_native_studies(bot_id, state))
    corrections = {}
    for _, report in studies:
        for m in methods(report):
            corrections.setdefault(m["original"].split("/")[0], []).append(m)
    checks = _method_checks(studies, corrections)

    from trade_compass_agent.evaluation.discovery_followup import owner_key, outstanding

    seen = set()
    pending = outstanding({r["day"]: r for _, r in studies}, state["events"])

    def decision(identity, report, index, n):
        key = delivery_key(identity, n)
        proof = evidence(n, report)
        receipt = (deliveries or {}).get(key, {})
        row = dict(n, id=key, delivery=receipt.get("status"), evidence=proof)
        if "recorded_delivery" in receipt:
            row["recorded_delivery"] = receipt["recorded_delivery"]
        if issue := _claim_issue(identity, index, n, proof):
            row["claim_issue"] = issue
        # A reconciled message can be local/delivered despite a later pause.
        if row["delivery"] == "withheld" and receipt.get("reason") in (
                "inactive", "expired", "insufficient", "conflict", "ambiguous"):
            row["delivery_reason"] = receipt["reason"]
        if report.get("briefing"):
            row["briefing"] = report["briefing"]
        if proof and proof["status"] == "observed":
            if sources := proof.get("observations"):
                for source in sources:
                    source["label"] = _source_name(source["tool"], source["key"])
                label = f"{len(sources)} 项公开资料"
                row["source_name"] = (f"{len({s['subject'] for s in sources})} 家公司的 " + label
                                      if n.get("members") else label)
            else:
                row["source_name"] = _source_name(proof["tool"], n["source"])
        # Studies are newest first. A closed successor also retires the old controls.
        target = owner_key(n)
        row["case_id"] = target
        if target not in seen and n["action"] != "close":
            if target in pending:
                row["pending_review"] = pending[target]
            control = state.get("followup_controls", {}).get(target, {})
            if scope is not None and not in_scope(report, scope):
                row["tracking_blocked"] = "scope"
                row["owner_state"] = control.get("state")
            else:
                row["control"] = dict(state=control.get("state", "active"), revision=control.get("revision", 0))
        seen.add(target)
        return row

    rows = [dict(id=identity, day=r["day"], report=r["report"], verification=r["verification"],
                 comparisons=review_pairs(r), method_updates=corrections.get(r["day"], []),
                 **({"method_checks": checks[r["day"]]} if r["day"] in checks else {}),
                 **{k: r[k] for k in ("notice_window", "statement_sources", "suspension_check") if k in r},
                 decisions=[decision(identity, r, i, n) for i, n in enumerate(r.get("decisions", []))],
                 due_reviews=triggers(r), triggered=r.get("triggered", []), prior_day=r.get("prior_day"), consulted_days=r.get("consulted_days", []),
                 live_web=r.get("live_web", False),
                 reused_filings=[dict(key=a["key"], as_of=a["receipt"]["as_of"], origin=a["receipt"]["origin"])
                                 for a in r["actions"] if a["tool"] == "research_data" and a["status"] == "historical"],
                 rerun_programs=[a["program_ref"] for a in r["actions"] if a.get("program_ref")],
                 feedback=ratings.get(identity, dict(revision=0, reaction=None)))
            for identity, r in studies]
    if deliveries is not None:
        from trade_compass_agent.bots.discovery_delivery import link_decisions
        link_decisions(rows, deliveries)
    return rows


def inbox(service, bot_id):
    """Derive immutable previews and current user reactions from local evidence."""
    from trade_compass_agent.bots.discovery import phase
    from trade_compass_agent.bots.discovery_settings import review_scope

    with service.connect() as db:
        if not db.in_transaction:
            db.execute("BEGIN")
        bot, s = _load(service, db, bot_id)
        if not s:
            return dict(status="not_started", active=False, day=None, items=[])
        from trade_compass_agent.bots.discovery_delivery import receipts
        deliveries = receipts(db, bot_id, service=service)
        ratings = _ratings(db, bot_id)
        active = _active(bot, s)
        managed = db.execute("SELECT 1 FROM bot_discovery_settings WHERE bot_id=?", (bot_id,)).fetchone()
        scope = review_scope(service, db, bot) if managed and s.get("native_research") else None
        waiting_reason = service.discovery_wait(db, bot) if active and not s.get("native_research") and phase(s) == "pending" else None
    if s.get("native_research"):
        return dict(status=phase(s), active=active, day=s.get("frontier", {}).get("day"),
                    **({"managed": True} if managed else {}), control=_control_state(bot, s), waiting=waiting_reason, items=[],
                    native_reviews=native_reviews(bot_id, s, ratings, deliveries, scope=scope))
    return project(bot_id, bot, s, deliveries, ratings, waiting_reason)


def project(bot_id, bot, s, deliveries, ratings, waiting_reason=None):
    """Use the same verified links inside a worker transaction and in the owner's inbox."""
    from trade_compass_agent.bots.discovery_choices import allocation
    from trade_compass_agent.evaluation import discovery_competition as competition
    from trade_compass_agent.evaluation import discovery_drivers
    from trade_compass_agent.evaluation import discovery_market, discovery_lessons

    from trade_compass_agent.bots.discovery import phase

    active = _active(bot, s)
    latest_day = s.get("frontier", {}).get("day")
    today = str(datetime.now(ZoneInfo("Asia/Shanghai")).date())
    items, superseded = [], set()
    forecasts = {}
    for record in s.get("frontier", {}).get("forecasts", []):
        if not isinstance(record, dict) or not all(isinstance(record.get(k), str) for k in ("after", "subject")):
            raise BotError("outcome_conflict", "后续表现缺少对应证券或日期。", 409)
        forecasts.setdefault((record["after"], record["subject"]), []).append(record)
    through = s.get("frontier", {}).get("through")
    selections = competition.selection_events(s["events"])
    settled, later, operating = {}, {}, {}
    for resolution in s.get("research_outcomes", []):
        if (isinstance(resolution, dict) and isinstance(wake := resolution.get("wake"), dict)
                and isinstance(wake.get("id"), str) and isinstance(resolution.get("topic"), str)):
            settled.setdefault((resolution["topic"], wake["id"]), []).append(resolution)
    for identity, day, topic, result, source, refs, index, reading, key in _studies(bot_id, s):
        subject, assessment = topic["subject"], result["assessment"]
        watch = topic.get("watch") or {}
        signal = assessment["signal"]
        terminal = assessment["attention"] == "review" and signal in {"risk", "opportunity"}
        status = "superseded" if subject in superseded else "historical" if day != today or day != latest_day else "current"
        pending = (subject not in superseded and active and isinstance(watch.get("until"), str) and watch["until"] >= today
                   and (not through or through >= today and through > latest_day))
        entry = s.get("maintenance", {}).get(key, {}).get(day)
        if entry and not result.get("proposal") and entry["judgment"] == _hash(result):
            result = dict(result, proposal=entry["proposal"], watch=entry["watch"])
        condition = _condition(s, key, result, day, pending, settled, later)
        if condition and condition.get("next_id"):
            wake, = settled[key, result["proposal"]["id"]]
            child = later[key, wake["index"]]
            child["previous"] = dict(id=identity, day=day, cause=condition["cause"])
            if child.get("hypothesis_check") and any(r.get("quote") and r["day"] == child["day"]
                                                     and r["status"] == "observed" for r in child["evidence"]):
                child["hypothesis_check"]["original_method"] = result["method"]
        waiting = condition and condition["state"] == "waiting"
        outcome = _outcome(index, day, subject, result, forecasts, latest_day, s["index"])
        if outcome and outcome["state"] == "pending" and through and through == latest_day:
            outcome.update(state="expired")
        origin = discovery_market.quote_origin(source, subject, day)
        items.append(dict(id=identity, subject=subject, name=discovery_market.issuer_name(source, subject, origin),
                          quote_origin=origin,
                          board=source["本日"]["BOARD_NAME"], day=day, status=status, signal=signal,
                          review=terminal, reason=result["reason"], why_now=result["why_now"],
                          selection=competition.selection(s, selections, topic, index, day, source["本日"]["BOARD_NAME"]),
                          previous=None,
                          expectation=result["expectation"], alternative=result["alternative"],
                          evidence=refs, outcome=outcome, market=reading, condition=condition,
                          until=min(watch["until"], through or watch["until"]) if waiting else None,
                          follow_up=watch.get("on_hit") if waiting else None,
                          feedback=ratings.get(identity, dict(revision=0, reaction=None))))
        lease = s.get("lease") or {}
        eligible = condition and condition["state"] in {"waiting", "ready", "running"}
        if (active and eligible and topic["status"] == "open"
                and (lease.get("key") != key or lease.get("started"))):
            items[-1]["takeover_revision"] = s.get("control_revision", 0)
        if result.get("hypothesis_check"):
            items[-1]["hypothesis_check"] = discovery_lessons.Check.model_validate(result["hypothesis_check"]).model_dump()
            if result.get("transfer"):
                items[-1]["transfer"] = result["transfer"]
        if result.get("correction"):
            items[-1]["correction"] = result["correction"]
        if delivery := deliveries.get(identity):
            if result.get("briefing"):
                items[-1]["briefing"] = result["briefing"]
                items[-1]["reminder"] = result.get("reminder")
            if signal == "opportunity" and assessment.get("anchors"):
                items[-1]["price_scenarios"] = assessment.get("conditional_return_pct")
            items[-1]["delivery"] = {k: delivery[k] for k in ("status", "kind", "parent", "reason")}
            if "recorded_delivery" in delivery:
                items[-1]["delivery"]["recorded_delivery"] = delivery["recorded_delivery"]
        if result.get("drivers"):
            if index not in operating:
                operating[index] = discovery_drivers.checked(s, index, day)
            notes = operating[index]
            items[-1]["operating_factors"] = (
                {ref: row for ref, row in notes.items() if row["subject"] == subject} if notes else None)
        later[key, index] = items[-1]
        superseded.add(subject)
    for row in items:
        if row.get("hypothesis_check") and "original_method" not in row["hypothesis_check"]:
            row["hypothesis_check"] = dict(finding="unverified")
    return dict(status=phase(s), day=latest_day, active=active, waiting=waiting_reason,
                control=_control_state(bot, s),
                observation_through=through, allocation=allocation(s, items), items=items)


def react(service, bot_id, request: Feedback):
    """Append reversible explicit feedback. Never rewrite model evidence or a human rule."""
    payload = dict(action="discovery_feedback", bot_id=bot_id, request=request.model_dump())
    with service.connect(write=True) as db:
        bot, s = _load(service, db, bot_id)
        previous = service._command(db, request.request_id, payload)
        if previous is not None:
            return previous
        if not s or not any(i == request.study_id for i, *_ in (
                _native_studies(bot_id, s) if s.get("native_research") else _studies(bot_id, s))):
            raise BotError("not_found", "找不到这条研究记录。", 404)
        if not _active(bot, s):
            raise BotError("disabled", "这位 Bot 的主动研究已暂停，反馈未保存。", 409)
        current = _ratings(db, bot_id).get(request.study_id, {})
        if request.expected_revision != current.get("revision", 0):
            raise BotError("revision_conflict", "反馈已经更新，请刷新后再修改。", 409)
        db.execute("CREATE TABLE IF NOT EXISTS bot_discovery_feedback("
                   "bot_id TEXT NOT NULL REFERENCES bots(id),study_id TEXT NOT NULL,revision INTEGER NOT NULL,"
                   "reaction TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(bot_id,study_id,revision))")
        receipt = dict(study_id=request.study_id, reaction=request.reaction, revision=request.expected_revision + 1)
        db.execute("INSERT INTO bot_discovery_feedback VALUES(?,?,?,?,?)",
                   (bot_id, request.study_id, receipt["revision"], request.reaction, now()))
        return service._remember(db, request.request_id, payload, receipt)


class ResearchControl(Contract):
    action: Literal["pause", "resume", "takeover"]
    study_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    expected_revision: int = Field(strict=True, ge=0)
    request_id: str = Field(min_length=8, max_length=128)

    @model_validator(mode="after")
    def scoped(self):
        if self.action == "takeover" and not self.study_id:
            raise ValueError("takeover requires exactly one study")
        return self


def _control_followup(service, db, bot, state, request):
    from trade_compass_agent.bots.discovery_settings import review_scope
    from trade_compass_agent.evaluation.discovery_followup import owner_key

    rows = native_reviews(bot["id"], state, {}, scope=review_scope(service, db, bot))
    note = next((n for r in rows for n in r["decisions"] if n["id"] == request.study_id), None)
    control = (note or {}).get("control")
    if not _active(bot, state) or not control or control["revision"] != request.expected_revision:
        raise BotError("revision_conflict", "跟踪状态已改变，请刷新后再操作。", 409)
    transitions = {("active", "pause"): "paused", ("paused", "resume"): "active",
                   ("active", "takeover"): "taken_over", ("paused", "takeover"): "taken_over"}
    status = transitions.get((control["state"], request.action))
    if not status:
        raise BotError("not_available", "当前跟踪状态不允许此操作。", 409)
    revision = state.get("followup_epoch", 0) + 1
    state["followup_epoch"] = revision
    receipt = dict(study_id=request.study_id, state=status, revision=revision)
    state.setdefault("followup_controls", {})[owner_key(note)] = receipt
    discovery_book.update(db, bot["id"], state)
    return receipt


def _takeover(db, bot, state, request):
    from trade_compass_agent.bots.discovery_delivery import receipts
    from trade_compass_agent.evaluation.discovery_schedule import _done, _log

    bot_id = bot["id"]
    rows = project(bot_id, bot, state, receipts(db, bot_id), {})["items"]
    if not any(r["id"] == request.study_id and r.get("takeover_revision") == request.expected_revision for r in rows):
        raise BotError("not_available", "该判断已不可接管，未接管。请刷新查看最新状态。", 409)
    key = next(row[-1] for row in _studies(bot_id, state) if row[0] == request.study_id)
    topic = state["topics"][key]
    job = state.get("public_request")
    if job and job["key"] == key and not job.get("started"):
        del state["public_request"]
        if "tool_usage" in state:
            state["tool_usage"]["reserved"] = 0
    topic["watch"]["state"] = "taken_over"
    _done(topic, "closed")
    _log(state, key, "owner_takeover", study_id=request.study_id)
    discovery_book.update(db, bot_id, state)
    return dict(study_id=request.study_id, state="taken_over")


def _control_state(bot, state):
    from trade_compass_agent.evaluation.discovery_bot import BotDiscovery

    action = None
    busy = bool(state.get("lease") or (state.get("public_request") or {}).get("started"))
    if (state.get("managed_enabled", True) and not busy and not state.get("sealed") and not state["revoked"] and BotDiscovery.authorized(bot)):
        if not state["paused"]:
            action = "pause"
        elif state.get("owner_paused"):
            action = "resume"
    return dict(revision=state.get("control_revision", 0), available=action, busy=busy)


def control_research(service, bot_id, request: ResearchControl):
    """Pause between claims. Never override a supervisor pause or touch ordinary Bot work."""
    payload = dict(action="discovery_control", bot_id=bot_id, request=request.model_dump(exclude_none=True))
    with service.connect(write=True) as db:
        bot, state = _load(service, db, bot_id)
        previous = service._command(db, request.request_id, payload)
        if previous is not None:
            return previous
        if not state:
            raise BotError("not_found", "尚无主动研究计划。", 404)
        if request.study_id and state.get("native_research"):
            return service._remember(db, request.request_id, payload, _control_followup(service, db, bot, state, request))
        if request.study_id and request.action != "takeover":
            raise BotError("not_available", "此研究暂不支持单独暂停或恢复。", 409)
        current = _control_state(bot, state)
        if request.expected_revision != current["revision"]:
            raise BotError("revision_conflict", "研究状态已改变，请刷新后再操作。", 409)
        if request.action == "takeover":
            return service._remember(db, request.request_id, payload, _takeover(db, bot, state, request))
        if current["busy"]:
            raise BotError("research_busy", "研究仍有未结束的调用，状态未改变。", 409)
        if current["available"] != request.action:
            raise BotError("disabled", "当前无法执行此操作，请检查研究权限和状态。", 409)
        paused = request.action == "pause"
        revision = current["revision"] + 1
        state.update(paused=paused, owner_paused=paused, control_revision=revision)
        discovery_book.update(db, bot_id, state)
        receipt = dict(paused=paused, revision=revision)
        return service._remember(db, request.request_id, payload, receipt)
