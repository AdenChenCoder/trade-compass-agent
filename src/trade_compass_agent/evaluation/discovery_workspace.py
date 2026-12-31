"""Rebuild the public workspace from scoped, completed Bot reports."""
import json
import re

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation import discovery_filing_pages as pages, discovery_sections as sections


def _filing(key):
    return re.fullmatch(r"([0-9]{6}\.(?:SH|SZ|BJ))/(pdf/AN[0-9]{18})(?:/([0-9]+))?", key)


def source_outcomes(actions, data):
    """Use the same security-day evidence status for the Agent and the omission audit."""
    outcomes = {}
    for action in actions:
        if action["tool"] != "research_data":
            continue
        receipt = action["receipt"]
        code = receipt.get("subject")
        if code not in data or action["key"].removeprefix("fresh/").partition("/")[0] != code:
            continue
        status = action["status"]
        if status == "observed" and not receipt.get("same_version"):
            outcomes[code] = "observed"
        elif status in ("historical", "observed") and outcomes.get(code) != "observed":
            outcomes[code] = "reused"
        elif status == "execution_failed" and outcomes.get(code) not in ("observed", "reused"):
            outcomes[code] = status
        elif status == "unavailable":
            outcomes.setdefault(code, status)
    return outcomes


def source_activity(history, data):
    """Per scoped session, collapse repeated requests for a security to its strongest result."""
    days = {}
    boards = {}
    for day, report in sorted(history.items()):
        outcomes = source_outcomes(report["actions"], data)
        days[day] = outcomes
        for code, outcome in outcomes.items():
            board = data[code]["today"]["BOARD_NAME"]
            group = boards.setdefault(board, dict(observed=0, reused=0, unavailable=0, subjects=set()))
            group[outcome] = group.get(outcome, 0) + 1
            if outcome in ("observed", "reused"):
                group["subjects"].add(code)
    for group in boards.values():
        group["subjects"] = len(group["subjects"])
    return boards, days


class Workspace:
    def __init__(self, history):
        self.pages = pages.Reader()
        self.programs = {}
        self.filings = {}
        self.pairs = {}
        self.program_issues = {}
        self.lessons = []
        results, plans, failures = {}, {}, {}
        from trade_compass_agent.evaluation.discovery_method_audit import designs, method_scope, methods, trials
        self.scopes = {}
        for day, report in sorted(history.items()):
            scope = method_scope(report)
            for plan in designs(day, scope, self.scopes, report["actions"], self.pairs, self.programs):
                plans.setdefault(plan["program"], []).append(plan)
            self.scopes[day] = scope
            for v in trials(report["actions"], self.pairs, self.programs):
                results[v["trial"]].append(dict(day=day, **v))
            for m in methods(report):
                if m["original"] not in self.programs:
                    continue
                self.pairs[m["program"]] = m["original"]
                self.lessons.append(dict(m, trials=results.setdefault(m["program"], [])))
                self.programs[m["program"]] = report["actions"][int(m["program"].split("/")[1])]["code"]
            for i, a in enumerate(report["actions"]):
                prior = a.get("program_ref")
                if (prior and a["tool"] == "run_python" and prior in self.programs
                        and self.programs[prior] == a["code"]):
                    if a["status"] == "observed":
                        self.program_issues.pop(prior, None)
                    else:
                        self.program_issues[prior] = dict(action=f"{day}/{i}", status=a["status"])
                        failures.setdefault(prior, set()).add(day)
                if a["status"] != "observed":
                    continue
                ref = f"{day}/{i}"
                if a["tool"] == "run_python":
                    self.programs[ref] = a["code"]
                if a["tool"] != "research_data":
                    continue
                key = a["key"].removeprefix("fresh/")
                match = _filing(key)
                if match and not match[3]:
                    self.filings[key] = (ref, a)

        for m in self.lessons:
            program = m["program"]
            for plan in plans.get(program, ()):
                days = {d for d, scope in self.scopes.items()
                        if plan["day"] < d <= plan["through"] and scope == self.scopes[plan["day"]]}
                matched = days.intersection(t["day"] for t in m["trials"])
                failed = days.intersection(failures.get(program, set()) | failures.get(m["original"], set()))
                last = max(d for d, scope in self.scopes.items() if scope == self.scopes[plan["day"]])
                m.setdefault("plans", []).append(dict(
                    day=plan["day"], through=plan["through"], criterion=plan["criterion"],
                    observations=len(days), matched_days=sorted(matched), failed_days=sorted(failed),
                    expired=last >= plan["through"]))

    def review_context(self, report, data):
        """Describe the last scoped investigation without inferring what its code selected."""
        programs = {}
        subjects = set()
        keys = set()
        for i, action in enumerate(report["actions"]):
            if action["tool"] == "research_data":
                keys.add(action["key"])
                receipt = action.get("receipt") or {}
                if action["status"] in ("observed", "historical") and receipt.get("subject") in data:
                    subjects.add(receipt["subject"])
            elif action["tool"] == "read_history" and ("sample" in action or action.get("response") is not None):
                keys.add(action["key"])
            elif action["tool"] == "run_python":
                ref = f"{report['day']}/{i}"
                if ref in self.programs:
                    programs[ref] = dict(evidence_keys=len(keys), output_lines=len(action["output"].splitlines()))
        boards = {}
        for code in sorted(subjects):
            boards.setdefault(data[code]["today"]["BOARD_NAME"], []).append(code)
        return dict(day=report["day"], programs=programs, sources_by_current_board=boards)

    def method_catalog(self, *, day=None, scope=None):
        """Group alternatives by origin. Conflicting decisions need a later retest."""
        families = {}
        for m in self.lessons:
            tests = m["trials"]
            changes = [v for v in tests if "disposition" in v]
            state = "active"
            if changes:
                votes = {v["disposition"] for v in changes if v["day"] == changes[-1]["day"]}
                if len(votes) > 1:
                    state = "conflict"
                elif "suspend" in votes:
                    state = "suspended"
            if state == "active" and m["program"] in self.program_issues:
                state = "needs_repair"
            days = {v["day"] for v in tests}
            different_or_unknown = {v["day"] for v in tests if v.get("same_output") is not True}
            item = dict(program=m["program"], state=state, trials=len(tests),
                        trial_days=len(days), same_output_days=len(days - different_or_unknown))
            if day:
                pending = [p["through"] for p in m.get("plans", ())
                           if p["day"] < day <= p["through"] and self.scopes[p["day"]] == scope]
                if pending:
                    item["open_tests"] = pending
            if state == "active":
                item["lesson"] = m["lesson"]
                if tests:
                    item.update(last_test=tests[-1]["day"], latest=tests[-1]["lesson"])
            families.setdefault(m["original"], []).append(item)
        return families

    def menu(self):
        return dict(programs={ref: code[:120] for ref, code in self.programs.items()},
                    filings={key: ref for key, (ref, _) in self.filings.items()})

    def resolve(self, query, data, day, actions):
        """Bind sections to a single version and avoid duplicate retrieval through the refresh alias."""
        from trade_compass_agent.evaluation import discovery_sources

        if "/pdf/" in query and "/page/" in query:
            return self.pages.read(query, data, day, actions, self.reuse)
        key = query.removeprefix("fresh/")
        match = _filing(key)
        if query != key and key not in self.filings:
            return dict(status="invalid_request")
        prior = None
        if match:
            issuer, tool, part = match.groups()
            primary = f"{issuer}/{tool}"
            changed = tool.split("/")[1] in data.get(issuer, {}).get("updated_notices", [])
            for i, action in enumerate(actions):
                if (action["tool"] == "research_data" and action["key"].removeprefix("fresh/") == primary
                        and action["status"] != "historical"):
                    if not part:
                        return dict(status="duplicate", original=i, hint="可用 recall_action 读取本轮公告。")
                    prior = action["receipt"]
            if part and changed and not prior:
                return dict(status="unavailable", gap="revised_listing", hint="目录已更新，请先读取 " + primary)
            if not part and (query != key or changed and primary in self.filings):
                receipt = discovery_sources.fetch(key, data, day, actions)
                if receipt["status"] == "observed":
                    origin = self.reuse(key, data, [])
                    if not origin:
                        raise ValueError("刷新公告与原始研究范围不一致。")
                    receipt["same_version"] = origin["result"]["sha256"] == receipt["result"]["sha256"]
                    receipt["compared_with"] = origin["origin"]
                return receipt
            if not prior and (saved := self.reuse(query, data, actions)):
                return saved
        receipt = discovery_sources.fetch(key, data, day, actions)
        if prior and receipt["status"] == "observed" and "same_version" in prior:
            if receipt["result"]["sha256"] != prior["result"]["sha256"]:
                raise ValueError("续读段落与本轮公告版本不一致。")
            receipt.update(same_version=prior["same_version"], compared_with=prior["compared_with"])
        return receipt

    def reuse(self, key, data, actions):
        match = _filing(key)
        if not match or match[1] not in data:
            return None
        code, tool, part = match.groups()
        primary = f"{code}/{tool}"
        if primary not in self.filings or any(
                a["tool"] == "research_data" and a["key"] in ("fresh/"+primary, primary)
                and a["status"] != "historical" for a in actions):
            return None
        ref, action = self.filings[primary]
        day = ref.split("/")[0]
        r = action["receipt"]
        if (r["subject"] != code or r["tool"] != tool or r["as_of"] != day or r["status"] != "observed"
                or _hash(r["result"]) != r["digest"] or not re.fullmatch(r"[0-9a-f]{64}", r["result"]["sha256"])
                or action["request_hash"] != _hash(["research_data", {"key": action["key"]}, None])):
            raise ValueError("历史公告与来源记录不一致。")
        base = f"{day}/{code}"
        doc_id = base + "/online/" + tool
        public = {k: v for k, v in r.items() if k != "archive"}
        doc = dict(id=doc_id, subject=code, available=day, text=json.dumps(public))
        options = sections.added_sections({"filing_sections": {doc_id: r.get("archive")}}, base, doc)
        if part:
            segment = tool + "/" + part
            if segment not in options:
                return dict(status="unavailable", gap="unknown_archived_section", origin=ref)
            result = sections.read({"section_options": options}, segment, code, day)
            public.update(tool=segment, result=result, digest=_hash(result))
        return dict(public, status="historical", origin=ref, original_digest=r["digest"])

    def validate(self, data, actions, *, day=None):
        from trade_compass_agent.evaluation.discovery_method_audit import revision

        for i, a in enumerate(actions):
            if a.get("revision_ref") and revision(actions[:i], a["revision_ref"]) != a["code"]:
                raise ValueError("跨期复算的程序已变化。")
            if a.get("program_ref") and self.programs.get(a["program_ref"]) != a["code"]:
                raise ValueError("原研究程序已变化。")
            if (a["tool"] == "research_data" and a["status"] in ("observed", "historical")
                    and "/pdf/" in a["key"] and "/page/" in a["key"]):
                if not day or a["receipt"].get("subject") not in data or not pages.linked(actions, i, day):
                    raise ValueError("续读页与原公告版本不一致。")
            elif a["tool"] == "research_data" and a["status"] == "historical":
                if self.reuse(a["key"], data, actions[:i]) != a["receipt"]:
                    raise ValueError("原公告版本已变化。")
