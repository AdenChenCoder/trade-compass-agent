"""Optional research decisions, derived exclusively from completed native turns."""
from datetime import date
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from trade_compass_agent.evaluation import discovery_citations as filings, discovery_filing_pages as pages
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_schedule import ReminderWindow


class SourceWindow(ReminderWindow):
    quote: str = Field(min_length=1)


def quoted_time(quote, day, until):
    """Reuse the same unambiguous calendar cutoff for both research lanes."""
    stamps = re.findall(r"(?<![0-9])([0-9]{4})[-年]([0-9]{1,2})[-月]([0-9]{1,2})日?\s*([0-9]{1,2}):([0-9]{2})(?![0-9:])",
                        quote.replace("：", ":"))
    if len(stamps) != 1:
        return False
    y, m, d, h, mm = map(int, stamps[0])
    return f"{y:04}-{m:02}-{d:02}" == day and f"{h:02}:{mm:02}" == until


def cited_deadline(note, proof):
    requested = note.get("reminder")
    if not requested or not proof or proof.get("status") != "observed" or proof.get("as_of") != note["day"]:
        return None
    quote = requested["quote"]
    if quote in (proof.get("excerpt") or "") and quoted_time(quote, note["day"], requested["until"]):
        return requested["until"]
    return None


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    subject: str
    hypothesis: str | None = Field(default=None, min_length=1)
    case_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    action: Literal["watch", "alert", "correct", "close"]
    finding: str = Field(min_length=1)
    invalidate: str = Field(min_length=1)
    method: str = Field(min_length=1)
    revisit: date | None = None
    above: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    below: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    parent: str | None = None
    source: str | None = None
    members: list[str] | None = None
    support: list[str] = Field(default_factory=list)
    citations: list[filings.Citation] = Field(default_factory=list)
    benchmark: str | None = None
    reminder: SourceWindow | None = None


HELP = """传入 JSON 字符串，按需保存可复查判断。必填 subject 单个完整证券代码或方向名称，action 为 watch 跟踪、
alert 值得主动提醒的重要变化、correct 更正旧判断或 close 结束，finding 写明新事实、依据及影响，
invalidate 反证，method 方法得失及下次如何改进。除 close 外给出未来复查日期 revisit (YYYY-MM-DD)
或收盘价触发值 above（≥）/ below（≤），任一满足复查。用 hypothesis 自拟稳定的简短中文假设名，
同证券可并行跟踪不同假设。复查须原样沿用 hypothesis（旧版未命名沿用 null）和该假设最新日期 parent。
也可用 check_followups 返回的 case_id 和最新日期 parent 沿用原判断，系统保留原假设名。
新假设不要填 parent 或 case_id。相同事实换措辞仍属原题。已结束的判断需新证据才能重开。
跟踪相对判断时，先用 record_comparison 登记双方，再用候选为 subject、
基准完整代码为 benchmark、独立 hypothesis 登记；后续沿用同一基准。
比较类 alert 需先记录本日同一对的双边证据和 downside，未查清风险时可保留观察。
提醒和更正必须用 source 指向本轮已成功获取的本证券 research_data 完整键，必须有新事实。
单家公司可以用 support 键数组同时留存本日同一证券的补充取证。主证据体现新增事实，补充资料不得代替主证据。
行业、风格或自选方向可直接以名称为 subject。给出 hypothesis、members 原观察样本完整代码数组，
说明范围、共同驱动及去掉个别公司后是否成立。用日期 revisit 跟踪，成员出现公告或财务变化也会唤醒。
方向判断的 source 使用成员资料，其他成员资料用 support 键数组。新提醒须有不同成员的多份经营依据，
指数资料可用完整键加入 support，说明所选区间、实际样本及分红影响，只用作对照。目录不能作为判断依据。
不能把同一公告转引、单股表现或价格信号当作扩散。反例推翻原判断可单独更正。续查保留原成员。
判断依赖多份公告时可附 citations 数组，逐项含 claim（此原件支持的事实）、key（本轮读取的公告正文完整键，含段号）、
quote（连续逐字原文）。可含相关公司原件、历史基线和反证，不能代替本次提醒所需的 source。
每条假设以本轮最后一次成功记录为准。仅完成研究后生效。"""


def unreviewed(state):
    return [e["day"] for e in state.get("events", []) if e["action"] == "observation_superseded"]


def in_scope(report, current):
    """An owner can still read a study that may no longer be used or sent."""
    return (not report.get("failure")
            and (not report.get("benchmark_scope") or report["benchmark_scope"] == current.get("benchmark_scope"))
            and (not report.get("live_web") or current.get("live_web", False))
            and (not report.get("sources_enabled", True) or current.get("sources_enabled", False)))


def track(n):
    return n["subject"], n.get("hypothesis")


def subjects(note):
    return note.get("members") or [x for x in (note["subject"], note.get("benchmark")) if x]


def owner_key(note):
    return _hash(list(track(note)))


def allowed(controls, note, epoch):
    control = controls.get(owner_key(note))
    return not control or (control["state"] == "active" and control["revision"] <= epoch)


def settle(state, lease, report):
    """A shared market turn can finish after the owner intervenes in one hypothesis."""
    if not state.get("followup_controls"):
        return
    epoch = lease.get("followup_epoch", 0)
    for field in ("decisions", "due_reviews"):
        report[field] = [n for n in report.get(field, []) if allowed(state["followup_controls"], n, epoch)]
    report["triggered"] = list(dict.fromkeys(n["subject"] for n in report["due_reviews"]))
    codes = {c for n in report["decisions"] for c in subjects(n)}
    report["review_inputs"] = {c: v for c, v in report.get("review_inputs", {}).items() if c in codes}


def delivery_key(identity, n):
    code, hypothesis = track(n)
    # Preserve existing message IDs and pending intents from unnamed studies.
    return _hash([identity, code] if hypothesis is None else [identity, code, hypothesis])


def triggers(report):
    if "due_reviews" in report:
        return report["due_reviews"]
    return [dict(subject=code, hypothesis=None) for code in report.get("triggered", [])]


def latest(history):
    return {track(n): n for day in sorted(history) for n in history[day].get("decisions", [])}


def outstanding(history, events=(), *, before=None):
    """Include conditions observed without a completed turn. Never acknowledge on read."""
    pending = {}

    captures = {}
    for event in events:
        if event["action"] == "review_due" and (not before or event["day"] < before):
            captures[event["day"]] = event["cases"]

    # Older books only recorded triggers in the final report. Fold both
    # sources in date order, counting a shared observation at most once.
    versions = {}
    for day in sorted(history.keys() | captures.keys()):
        report = history.get(day, {})
        hits = {key: hit["reasons"] for key, hit in captures.get(day, {}).items()
                if versions.get(key) == hit["parent"]}
        for item in triggers(report):
            hits.setdefault(owner_key(item), item.get("reasons", []))
        for key, reasons in hits.items():
            row = pending.setdefault(key, dict(since=day, observations=0, reasons=[]))
            row["last"] = day
            row["observations"] += 1
            for reason in reasons:
                if reason != "unresolved" and reason not in row["reasons"]:
                    row["reasons"].append(reason)
        for answer in report.get("decisions", []):
            key = owner_key(answer)
            pending.pop(key, None)
            if answer["action"] == "close":
                versions.pop(key, None)
            else:
                versions[key] = day
    return pending


def _statements(record):
    if "statements" in record:
        return record["statements"]
    common = record.get("financials")
    return {common["REPORTDATE"][:10]: common} if common and common.get("REPORTDATE") else {}


def _updates(previous, current, since):
    # A rollover of the comparison period, re-indexing of a row, or gaining
    # more columns on upgrade is not a new disclosure.
    changes = []
    for end, row in sorted(current.items()):
        prior = previous.get(end)
        if prior:
            if row["UPDATE_DATE"] < prior["UPDATE_DATE"] or not any(
                    row[k] != prior[k] for k in (row.keys() & prior.keys()) - {"EITIME"}):
                continue
        elif end < max(previous, default="") and all(
                (row.get(k) or "")[:10] <= since for k in ("NOTICE_DATE", "UPDATE_DATE", "EITIME")):
            continue
        changes.append(dict(before=prior, current=row))
    return changes


def review_inputs(notes, data, history):
    """Capture only public inputs of newly registered, open judgments."""
    inputs = {}
    for n in notes:
        if n["action"] == "close":
            continue
        for code in subjects(n):
            if not code or code in inputs or code not in data:
                continue
            row = data[code]
            known = {notice[0] for notice in row.get("notices", [])}
            prior = {}
            for day in sorted(history, reverse=True):
                prior = history[day].get("review_inputs", {}).get(code, {})
                if prior:
                    known.update(prior["notices"])
                    break
            entry = dict(notices=sorted(known), financials=row.get("financials") or prior.get("financials"))
            if "statements" in row or "statements" in prior:
                rows = dict(_statements(prior))
                for end, item in _statements(row).items():
                    if end not in rows or rows[end]["UPDATE_DATE"] <= item["UPDATE_DATE"]:
                        rows[end] = item
                entry.update(statements=rows, financials=rows[max(rows)] if rows else None)
            inputs[code] = entry
    return inputs


def issuer_changes(old, current, since, known):
    """Compare two public observations. A revised directory entry still needs a body check."""
    revised = set(current.get("updated_notices", []))
    new = [r[0] for r in current.get("notices", []) if r[0] not in known or r[0] in revised]
    changes = {"notices": new} if new else {}
    finance = current.get("financials")
    prior = old.get("financials")
    if "statements" in current or "statements" in old:
        revisions = _updates(_statements(old), _statements(current), since)
        if revisions:
            changes["financials"] = revisions[-1]
            if len(revisions) > 1:
                changes["statements"] = revisions
    elif finance and (not prior or (finance != prior and
            (finance["REPORTDATE"], finance["UPDATE_DATE"]) >= (prior["REPORTDATE"], prior["UPDATE_DATE"]))):
        changes["financials"] = dict(before=prior, current=finance)
    return changes


def disclosure_changes(note, data, history):
    baseline = history.get(note["day"], {}).get("review_inputs", {})
    changes = {}
    for code in subjects(note):
        if code not in baseline or code not in data:
            continue
        old = baseline[code]
        if delta := issuer_changes(old, data[code], note["day"], set(old["notices"])):
            changes[code] = delta
    return changes


def conditions(n, data, history, day):
    """Return the same as-of facts at observation time and in the research workspace."""
    price = data.get(n["subject"], {}).get("today", {}).get("CLOSE_PRICE")
    due = []
    changes = {}
    if n["action"] != "close":
        changes = disclosure_changes(n, data, history)
        if any("notices" in change for change in changes.values()):
            due.append("announcement")
        if any("financials" in change for change in changes.values()):
            due.append("financials")
        if n["revisit"] and day >= n["revisit"]:
            due.append("date")
        if price is not None and price > 0:
            if n["above"] and price >= n["above"]:
                due.append("above")
            if n["below"] and price <= n["below"]:
                due.append("below")
    return dict(due=due, close=price, changes=changes)


def context(history, data, day, *, events=()):
    rows = []
    pending = outstanding(history, events, before=day)
    for n in latest(history).values():
        key = owner_key(n)
        row = dict(n, case_id=key, **conditions(n, data, history, day))
        if key in pending and n["action"] != "close":
            row["pending_review"] = pending[key]
            if not row["due"]:
                row["due"] = ["unresolved"]
        if n.get("members"):
            row["missing_members"] = [c for c in n["members"] if c not in data]
        rows.append(row)
    return rows


def _basis(receipt):
    result = receipt["result"]
    if receipt["tool"] == "analyst_eps":
        # A new price or multiple is not a new analyst forecast.
        return _hash([result.get("fiscal_year"), result.get("sample"), result.get("current", {}).get("sample")])
    return result.get("sha256") or receipt["digest"]


def decision_receipt(note, day, actions):
    """Match a primary action, never a child opinion or an unbound source key."""
    key = note.get("source")
    if not isinstance(key, str):
        return None
    subject, _, tool = key.removeprefix("fresh/").partition("/")
    if not tool or subject != note["subject"]:
        return None
    for index, action in enumerate(actions):
        if (not isinstance(action, dict) or action.get("tool") != "research_data" or action.get("key") != key
                or action.get("status") != "observed"):
            continue
        r = action.get("receipt")
        if (not isinstance(r, dict) or r.get("status") != "observed" or r.get("tool") != tool
                or r.get("subject") != subject or r.get("as_of") != day or r.get("origin") or r.get("same_version")
                or not isinstance(r.get("result"), dict) or not r["result"] or r.get("digest") != _hash(r["result"])):
            continue
        if tool.startswith("pdf/") and "/page/" in tool and not pages.linked(actions, index, day):
            continue
        if "sha256" in r["result"] and not isinstance(r["result"]["sha256"], str):
            continue
        if tool == "analyst_eps" and not isinstance(r["result"].get("current", {}), dict):
            continue
        return r
    return None


def source_keys(note):
    return ([note["source"]] if note.get("source") else []) + note.get("support", [])


def source_receipts(note, day, actions):
    """Resolve every input against its actual issuer before publication, review or handoff."""
    permitted = set(note.get("members") or [note["subject"]])
    result = {}
    for key in source_keys(note):
        if not isinstance(key, str):
            return {}
        code = key.removeprefix("fresh/").partition("/")[0]
        index = (code.startswith("CSI:") and note.get("members") and key != note["source"])
        if code not in permitted and not index:
            return {}
        receipt = decision_receipt(dict(subject=code, source=key), day, actions)
        if (not receipt or receipt["tool"].split("/")[0] == "trading_activity"
                or receipt["tool"].startswith("analyst_reports/") and key == note["source"]):
            return {}
        if index:
            from trade_compass_agent.evaluation.discovery_indices import description
            if not description(receipt):
                return {}
        result[key] = receipt
    return result


def _fact(receipt):
    # Hash the data behind each claim, excluding changing presentation, prices and retrieval dates.
    tool, result = receipt["tool"].partition("/")[0], receipt["result"]
    if tool == "pdf":
        digest = result.get("sha256")
        if isinstance(digest, str) and digest and result.get("excerpt"):
            return digest
    elif tool == "analyst_eps":
        if result.get("sample") or result.get("current", {}).get("sample"):
            return _basis(receipt)
    elif tool == "profit_guidance":
        if result.get("ranges"):
            return _hash(result["ranges"])
    elif tool in {"financials", "quality", "income_yoy", "quality_yoy", "cash_yoy"}:
        rows = result.get("rows")
        if isinstance(rows, list) and rows and all(isinstance(r, dict) and r.get("SECUCODE") == receipt["subject"]
                                                   for r in rows):
            return _hash(rows)
    return None


def _facts(receipts):
    # Multiple sections, copies of a joint disclosure and a different order of retrieval
    # cannot turn one fact into corroboration. Price observations remain contextual.
    return {(r["subject"], fact) for r in receipts.values() if (fact := _fact(r))}


def _binding(note, receipts):
    return _hash([track(note), note.get("members"), note["source"], sorted((k, r["digest"]) for k, r in receipts.items())])


def _observation(r):
    result = r["result"]
    preview = dict(status="observed", as_of=r["as_of"], tool=r["tool"].split("/")[0])
    if preview["tool"] == "analyst_reports":
        preview["publications"] = result
    if preview["tool"] == "financials":
        from trade_compass_agent.evaluation.discovery_claims import reported_figures
        if figures := reported_figures(r):
            preview["figures"] = figures
    if preview["tool"] == "pdf" and isinstance(result.get("excerpt"), str):
        preview.update(excerpt=result["excerpt"], page=result.get("page"), through=result.get("through"))
    return preview


def evidence(note, report):
    """Owner preview from a rechecked original. Traceability does not establish the claim."""
    if not note.get("source"):
        return None
    receipts = source_receipts(note, report["day"], report.get("actions", []))
    if not receipts or note.get("day") != report["day"]:
        return dict(status="unavailable")
    r = receipts[note["source"]]
    group = note.get("members")
    multiple = group or note.get("support")
    expected = _binding(note, receipts) if multiple else _basis(r)
    if note.get("basis") != expected:
        return dict(status="unavailable")
    if group:
        from trade_compass_agent.evaluation.discovery_indices import description
        # The group has no page range. Only its individual issuer documents do.
        preview = dict(status="observed", as_of=r["as_of"], tool="group")
        if r["tool"].startswith("pdf/"):
            preview["excerpt"] = r["result"].get("excerpt")
        indices = [description(v) for v in receipts.values() if v["subject"] not in group]
        if indices:
            preview["indices"] = indices
    else:
        preview = _observation(r)
    if multiple:
        preview["observations"] = [dict(_observation(v), subject=v["subject"], key=k)
                                   for k, v in receipts.items() if not group or v["subject"] in group]
    if note.get("citations"):
        citations = filings.verified(note, report)
        if len(citations) != len(note["citations"]):
            return dict(status="unavailable", reason="citation_changed")
        preview["citations"] = citations
    return preview


def _same_case(note, prior, excerpt):
    from trade_compass_agent.evaluation.discovery_claims import same_observation

    for old in prior:
        if (track(old) == track(note) or old.get("benchmark") != note.get("benchmark")
                or (old.get("members") or [old["subject"]]) != (note.get("members") or [note["subject"]])):
            continue
        shared = bool(set(note.get("issuer_bases", [note.get("basis")]))
                      .intersection(old.get("issuer_bases", [old.get("basis")])) - {None})
        if same_observation(old["finding"], note["finding"], same_source=shared, excerpt=excerpt):
            return old
    return None


def decide(raw, data, day, history, actions, *, briefing=None, permitted=None):
    try:
        inputs = Decision.model_validate_json(raw)
        note = inputs.model_dump(mode="json", exclude={"citations", "members", "support", "case_id"})
    except ValidationError:
        return dict(status="invalid", hint=HELP)
    code = note["subject"]
    current = latest(history)
    if inputs.case_id:
        original = next((n for n in current.values() if owner_key(n) == inputs.case_id), None)
        if (not original or original["subject"] != code
                or (track(note) in current and current[track(note)] != original)):
            return dict(status="invalid", hint="核对原判断的身份和主体。")
        note["hypothesis"] = original.get("hypothesis")
    prev = current.get(track(note))
    previous_members = (prev or {}).get("members")
    members = sorted(inputs.members) if inputs.members is not None else previous_members
    if members is not None:
        if (not code or code == "*" or code in data or re.fullmatch(r"[0-9]{6}(?:\.[a-zA-Z]+)?", code)
                or not note["hypothesis"] or len(set(members)) < 2 or len(set(members)) != len(members)
                or note["benchmark"] or note["above"] or note["below"] or (prev and members != previous_members)
                or (not prev and any(c not in data for c in members))):
            return dict(status="invalid", hint="方向需自拟名称、假设、不同样本代码及日期条件，续查保持原成员。")
        note["members"] = members
    if inputs.support:
        if not note["source"]:
            return dict(status="invalid", hint="补充资料需同时指定主证据。")
        others = list(dict.fromkeys(k for k in inputs.support if k != note["source"]))
        if others:
            note["support"] = others
    if prev:
        if note["benchmark"] and prev.get("benchmark") != note["benchmark"]:
            return dict(status="invalid", hint="同一假设不能更换基准。")
        note["benchmark"] = prev.get("benchmark")
    elif note["benchmark"]:
        from trade_compass_agent.evaluation.discovery_native_comparison import comparisons

        if not note["hypothesis"] or not any(
                pair["candidate"] == code and pair["benchmark"] == note["benchmark"]
                for pair in comparisons(actions)):
            return dict(status="invalid", hint="请先登记对应的双边比较，并给出独立假设名。")
    if not note["hypothesis"] and not prev and (
            any(k[0] == code for k in current)
            or any(n["subject"] == code and n.get("hypothesis") for n in decisions(actions))):
        return dict(status="invalid", hint="该证券已有独立假设，请指定 hypothesis。")
    if (not members and code not in data) or note["parent"] != (prev and prev["day"]):
        return dict(status="invalid", hint="核对样本和最新判断日期。")
    if note["action"] in ("correct", "close") and not prev:
        return dict(status="invalid", hint="没有可更正的判断。")
    if note["action"] != "close":
        price = None if members else data[code]["today"]["CLOSE_PRICE"]
        if (not any(note[k] for k in ("revisit", "above", "below"))
                or note["revisit"] and note["revisit"] <= day
                or note["above"] and (not price or note["above"] <= price)
                or note["below"] and (not price or note["below"] >= price)):
            return dict(status="invalid", hint="请给出尚未满足的可观测条件。")
    elif any(note[k] for k in ("revisit", "above", "below")):
        return dict(status="invalid", hint="结束后不再跟踪。")
    if note["action"] == "alert" and note["benchmark"]:
        from trade_compass_agent.evaluation.discovery_native_comparison import comparisons
        pair = next((p for p in comparisons(actions)
                     if p["benchmark"] == note["benchmark"] and p["candidate"] == code), None)
        if not pair or not pair.get("downside"):
            return dict(status="invalid", hint="提醒前需本日双边比较和额外风险依据，仍不明时可继续跟踪。")
        note["comparison_id"] = _hash(pair)
    source = note["source"]
    reopening = prev and prev["action"] == "close" and note["action"] != "close"
    if reopening and not source:
        return dict(status="unchanged", hint="该判断已结束。重开需新的可核对事实。")
    excerpt = None
    if source or note["action"] in ("alert", "correct"):
        receipts = source_receipts(note, day, actions)
        if not receipts:
            return dict(status="invalid", hint="需要本日同证券可追溯的新证据。")
        excerpt = receipts[source]["result"].get("excerpt")
        prior = [old for report in history.values() for old in report.get("decisions", [])
                 if track(old) == track(note)]
        if members:
            facts = _facts(receipts)
            if note["action"] == "alert" and (len({c for c, _ in facts}) < 2 or len({v for _, v in facts}) < 2):
                return dict(status="invalid", hint="方向提醒需核对不同成员的经营证据，单一来源可先保留跟踪。")
            note["basis"] = _binding(note, receipts)
            note["member_facts"] = sorted({v for _, v in facts})
            known = {v for old in prior for v in old.get("member_facts", [])}
            if (reopening or note["action"] in ("alert", "correct")) and not (set(note["member_facts"]) - known):
                return dict(status="unchanged", hint="没有新的经营事实，可保留跟踪。")
        else:
            # Keep the single-source identity for old records. A new order,
            # omitted support or switching the lead source is not a new fact.
            primary = _basis(receipts[source])
            known = {v for old in prior for v in old.get("issuer_bases", [old.get("basis")])}
            if (reopening or note["action"] in ("alert", "correct")) and primary in known:
                return dict(status="unchanged", hint="该证据已用于此前判断，可用新事实作主证据或保留跟踪。")
            note["basis"] = primary
            if note.get("support"):
                note["basis"] = _binding(note, receipts)
                note["issuer_bases"] = sorted({_basis(v) for v in receipts.values()})
    if inputs.citations:
        if not source:
            return dict(status="invalid", hint="引用补充材料时需指定本轮主证据 source。")
        refs = []
        for citation in inputs.citations:
            ref = filings.bind(citation, day, actions, data)
            if not ref:
                return dict(status="invalid_citation", key=citation.key, hint="请核对本轮已读的公告键和逐字引文。")
            if ref not in refs:
                refs.append(ref)
        note["citations"] = refs
    note["day"] = day
    if not prev:
        # An existing case is never silently renamed or re-parented on similarity alone.
        previous = (n for r in history.values() for n in r.get("decisions", []))
        alias = _same_case(note, previous, excerpt) or _same_case(note, decisions(actions), excerpt)
        if alias:
            if permitted and not permitted(alias):
                return dict(status="inactive", hint="该判断已暂停或由用户接管。")
            return dict(status="unchanged", hint="已有相同事实。续查请沿用原判断，独立假设需区分事实。")
    if note["reminder"]:
        if (not briefing or note["action"] not in ("alert", "correct")
                or not cited_deadline(note, evidence(note, dict(day=day, actions=actions)))):
            return dict(status="invalid", hint="时效申请需已设简报和当日公告节选中的明确期限。无可靠依据请省略 reminder。")
    else:
        del note["reminder"]
    if note["action"] in ("alert", "correct"):
        from trade_compass_agent.evaluation.discovery_claims import conflict
        if issue := conflict(note, evidence(note, dict(day=day, actions=actions))):
            return dict(status="staged", decision=note, claim_issue=issue,
                        hint="提醒暂缓。请核对同一公司、期间、指标、单位和变动方向。可重新登记此项或保留待核。")
    return dict(status="staged", decision=note)


def decisions(actions):
    return list({track(a["decision"]): a["decision"] for a in actions
                 if a["tool"] == "record_review" and a["status"] == "staged"}.values())


FOLLOWUP_VIEWS = ("plan", "staged", "prior", "due", "waiting", "closed")


def _state(row):
    if row["action"] == "close":
        return "closed"
    return "due" if row["due"] else "waiting"


def agenda(tracking, *, inline):
    """Include a small due list directly, otherwise index all due dates and reasons."""
    from collections import Counter

    due = [n for n in tracking if _state(n) == "due"]
    counts = Counter(map(_state, tracking))
    if not due or inline(due):
        return dict(counts=counts, due=due)
    dates = {}
    for n in due:
        dates.setdefault(n["day"], Counter()).update(n["due"])
    return dict(counts=counts, due_by_day=dates)


def check(tracking, actions, query, permitted):
    """The current plan includes pending changes. Prior decisions never do."""
    if not isinstance(query, dict):
        return dict(status="invalid_request")
    subject = query.get("subject")
    view = query.get("view", "plan")
    if (not isinstance(subject, str) or not subject.strip()
            or view not in FOLLOWUP_VIEWS
            or query.keys() - {"subject", "view", "day", "hypothesis"}):
        return dict(status="invalid_request")
    subject = subject.strip()
    if view in ("plan", "staged"):
        if "day" in query or "hypothesis" in query:
            return dict(status="invalid_request")
        plan = review_plan(tracking if view == "plan" else [], actions, subject)
        return dict(plan=[n for n in plan if permitted(n)])
    if "day" in query:
        try:
            if date.fromisoformat(query["day"]).isoformat() != query["day"]:
                return dict(status="invalid_request")
        except (TypeError, ValueError):
            return dict(status="invalid_request")
    if "hypothesis" in query and not isinstance(query["hypothesis"], str):
        return dict(status="invalid_request")
    return dict(prior=[n for n in tracking if (subject == "*" or n["subject"] == subject)
                       and (view == "prior" or view == _state(n))
                       and ("day" not in query or n["day"] == query["day"])
                       and ("hypothesis" not in query or n.get("hypothesis") == query["hypothesis"])
                       and permitted(n)])


def review_plan(tracking, actions, subject):
    """Preview the successful settlement, without mutating history or checkpoints."""
    staged = {track(n): n for n in decisions(actions)}
    plan = {track(n): n for n in tracking}
    plan.update(staged)
    rows = []
    for key, note in plan.items():
        if subject not in ("*", note["subject"]):
            continue
        if key not in staged and note["action"] == "close":
            continue
        row = {k: note.get(k) for k in ("subject", "hypothesis", "benchmark", "action",
                                        "day", "revisit", "above", "below")}
        if note.get("members"):
            row["members"] = note["members"]
        if note.get("pending_review") and key not in staged:
            row["pending_review"] = note["pending_review"]
        rows.append(dict(row, case_id=owner_key(note), staged=key in staged, outstanding=note.get("due", [])))
    return rows
