"""Explicit public judgment dependencies, confined to one Bot's research ledger."""
import json

from pydantic import Field

from trade_compass_agent.evaluation.discovery_valuation import _Data


class Dependency(_Data):
    subject: str = Field(min_length=1, max_length=30)
    premise: str = Field(min_length=1, max_length=300)


def maintenance(state, key):
    watch = state["topics"][key].get("watch") or {}
    entry = state.get("maintenance", {}).get(key, {}).get(watch.get("after"))
    return bool(entry and watch["state"] in ("ready", "running") and entry["proposal"]["id"] == watch["id"])


def priority(state, key):
    if not state.get("maintenance"):
        return 0
    if maintenance(state, key):
        return int(state.get("last_maintenance", False))
    topic = state["topics"][key]
    if topic.get("watch"):
        return 0
    return -1 if state.get("last_maintenance") else 0


def _eligible(row):
    return ((row.get("condition") or {}).get("state") not in {"unverified", "taken_over"}
            and not (row.get("market") or {}).get("conflict"))


def usable(row):
    return (_eligible(row)
            and any(e.get("quote") and e["day"] == row["day"] and e["status"] == "observed"
                    for e in row["evidence"]))


def _drivers(row):
    # Only the verified event projection can supply these passages. Silent
    # judgments need not duplicate a driver quote in the pricing assessment.
    if not _eligible(row):
        return {}
    return {ref: note for ref, note in (row.get("operating_factors") or {}).items()
            if note["subject"] == row["subject"] and note["board"] == row["board"]
            and note["source"]["quote"] and any(
                e["status"] == "observed" and e["day"] == row["day"]
                and e.get("article") == note["source"]["article"]
                and e.get("page", 0) <= note["source"]["page"] <= e.get("through", 0)
                for e in row["evidence"])}


def _linked(source, target):
    if source["board"] == target["board"]:
        return usable(source) and usable(target)
    if source["day"] != target["day"]:
        return False
    refs = _drivers(source)
    return any(link["ref"] in refs for note in _drivers(target).values() for link in note["links"])


def collect(rows, links, subject, day):
    by_id = {row["id"]: row for row in rows if row["day"] <= day}
    latest = {}
    for row in sorted(by_id.values(), key=lambda r: r["day"]):
        latest[row["subject"]] = row
    impacts = []
    for target_id, edges in links.items():
        target = by_id.get(target_id)
        if not target or latest[target["subject"]] is not target:
            continue
        if subject and target["subject"] != subject:
            continue
        for edge in edges:
            source = by_id.get(edge["source"])
            if (not source or source["subject"] != edge["subject"] or source["subject"] == target["subject"]
                    or source["day"] > target["day"] or not _linked(source, target)):
                continue
            child = by_id.get((source.get("condition") or {}).get("next_id"))
            if (child and child["subject"] == source["subject"] and child["day"] > target["day"]
                    and (child.get("previous") or {}).get("id") == source["id"] and usable(child)
                    and (child.get("hypothesis_check") or {}).get("finding") == "refuted"):
                impacts.append(dict(target=target["subject"], board=target["board"], judgment=target["expectation"],
                                    premise=edge["premise"], source=source["subject"], changed=child["day"],
                                    finding=child["hypothesis_check"]["reason"]))
    return latest, impacts


def attach(bot, state, packet):
    from trade_compass_agent.bots.discovery_review import project

    study = "online" in packet
    if not study and "market" not in packet:
        return
    links = state.get("judgment_links", {})
    if not links and not study:
        return
    verify_links(bot["id"], state)
    rows = project(bot["id"], bot, state, {}, {})["items"]
    subject = packet["subject"] if study else None
    latest, impacts = collect(rows, links, subject, packet["day"])
    if impacts:
        packet["affected_comparisons"] = impacts
    if study:
        board = json.loads(state["docs"][f"{packet['day']}/{subject}"]["text"])["本日"]["BOARD_NAME"]
        wake = packet.get("wake") or {}
        if links and wake.get("kind") == "new_filing" and wake.get("cause") == "hit":
            affected = linked_disclosures(rows, links, [dict(subject=subject, board=board)], packet["day"])
            if affected:
                packet["linked_disclosures"] = affected
        peers = packet.get("operating_factors", {}).get("peers", {})
        external = {}
        for code, row in latest.items():
            if row["day"] != packet["day"] or not row["board"] or row["board"] == board:
                continue
            refs = sorted(peers.keys() & _drivers(row).keys())
            if refs:
                external[code] = refs
        sources = {code: row for code, row in latest.items() if code != subject and board
                   and ((row["board"] == board and usable(row)) or code in external)}
        if sources:
            packet["comparison_inputs"] = {k: dict(day=r["day"], judgment=r["expectation"]) for k, r in sources.items()}
            if external:
                state["lease"]["cross_refs"] = external
                for code in external:
                    packet["comparison_inputs"][code]["board"] = latest[code]["board"]
            state["lease"]["comparison_bot"] = bot["id"]
            state["lease"]["comparison_sources"] = {k: r["id"] for k, r in sources.items()}


def valid(lease, result, audit):
    edges = result.get("depends_on")
    if not edges:
        return True
    sources = lease.get("comparison_sources", {})
    if (result["action"] == "fetch" or len({e["subject"] for e in edges}) != len(edges)
            or any(e["subject"] not in sources for e in edges)
            or not audit or audit.get("provider") != "codex" or json.loads(audit["output"]).get("depends_on") != edges):
        return False
    for edge in edges:
        refs = lease.get("cross_refs", {}).get(edge["subject"])
        if not refs:
            continue
        drivers = result.get("drivers") or []
        if not any(link["ref"] in refs for driver in drivers for link in driver.get("links", [])):
            return False
        from trade_compass_agent.evaluation.discovery_drivers import Driver
        raw = json.loads(audit["output"]).get("drivers") or []
        if [Driver.model_validate(note).model_dump(mode="json") for note in raw] != drivers:
            return False
    return True


def bind(state, lease, result, key):
    from trade_compass_agent.evaluation.agent_research import _hash

    edges = result.get("depends_on")
    if not edges:
        return
    sources = lease["comparison_sources"]
    day = state["frontier"]["day"]
    identity = _hash([lease["comparison_bot"], state["plan"], key, day, state["index"], result])
    state.setdefault("judgment_links", {})[identity] = [dict(e, source=sources[e["subject"]]) for e in edges]


def due(bot, state, day):
    """Return a single review per eligible closed target, with version-bound causes."""
    from trade_compass_agent.bots.discovery_review import project
    from trade_compass_agent.evaluation.agent_research import _hash

    links = state.get("judgment_links")
    if not links:
        return {}
    verify_links(bot["id"], state)
    rows = project(bot["id"], bot, state, {}, {})["items"]
    latest, impacts = collect(rows, links, None, day)
    causes = {}
    for impact in impacts:
        code = impact["target"]
        target = latest[code]
        if target.get("condition") or impact["changed"] >= day:
            continue
        causes.setdefault(code, []).append(_hash([target["id"], impact]))
    return {k: sorted(set(v)) for k, v in causes.items()}


def verify_links(bot_id, state):
    """Reject a changed source mapping before scheduling or presenting a linked review."""
    from trade_compass_agent.evaluation.agent_research import _hash

    links = state.get("judgment_links", {})
    if not links:
        return
    found = set()
    for event in state["events"]:
        result = event.get("result") or {}
        if event["action"] != "reviewed" or not result.get("depends_on"):
            continue
        day = max(state["docs"][i]["available"] for i in result["evidence"])
        target = _hash([bot_id, state["plan"], event["topic"], day, event["index"], result])
        edges = links.get(target, [])
        expected = [dict(subject=e["subject"], premise=e["premise"]) for e in edges]
        audit = event["audit"]
        if (expected != result["depends_on"] or audit.get("provider") != "codex"
                or json.loads(audit["output"]).get("depends_on") != expected):
            raise ValueError("inconsistent comparison dependency")
        found.add(target)
    if found != set(links):
        raise ValueError("unknown comparison target")


def linked_disclosures(rows, links, candidates, day):
    """Route new titles in either direction, without treating them as a refutation."""
    by_id = {r["id"]: r for r in rows if r["day"] < day}
    latest = {}
    for row in sorted(by_id.values(), key=lambda r: r["day"]):
        latest[row["subject"]] = row
    updates = {r["subject"]: r for r in candidates}
    result = []
    for key, edges in links.items():
        target = by_id.get(key)
        if not target or latest[target["subject"]] is not target:
            continue
        for edge in edges:
            source = by_id.get(edge["source"])
            if (not source or source["subject"] != edge["subject"] or latest[source["subject"]] is not source
                    or source["subject"] == target["subject"] or source["day"] > target["day"]
                    or not _linked(source, target)):
                continue
            pair = [source, target]
            changed = [r["subject"] for r in pair if r["subject"] in updates
                       and updates[r["subject"]]["board"] == r["board"]]
            if changed:
                result.append(dict(source=source["subject"], target=target["subject"], changed=changed,
                                   premise=edge["premise"], original_day=target["day"]))
    return result
