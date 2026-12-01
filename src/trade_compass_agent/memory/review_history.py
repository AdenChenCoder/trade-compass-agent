"""Read saved assessments from recorded versions of a memory entry."""

from trade_compass_agent.memory.memory_store import EntryMeta


def memory_review_history(entries: list[EntryMeta], current_count: int) -> dict[tuple[str, int], list[dict]]:
    """Project verifiable assessments without treating every version as a review.

    Candidate review timestamps the result and saves the evaluated reason on
    the preceding version, linked to the result by ID and version. A historical
    snapshot's status is always archived, so its original outcome is only known
    if the next review still saw a candidate.
    """
    versions = {(row.entry_id, row.version): row for row in entries}
    current = {(row.entry_id, row.version) for row in entries[:current_count]}
    assessments = {}
    for key, row in versions.items():
        previous = versions.get((row.entry_id, row.version - 1))
        if (row.reviewed_at and previous
                and previous.successor_id == row.entry_id and previous.successor_version == row.version
                and previous.review_method == "ai" and previous.reason):
            assessments[key] = (row, previous.reason)

    by_entry = {}
    for key, (row, reason) in assessments.items():
        if key in current:
            if row.status == "archived" and row.change_kind == "merged":
                outcome = "merged"
            elif row.status == "candidate" and row.reason == "capacity_review_required":
                outcome = "capacity_pending"
            else:
                outcome = {"active": "adopted", "candidate": "retained", "archived": "retired"}[row.status]
            if row.reason != "capacity_review_required":
                reason = row.reason
        else:
            outcome = "retained" if (row.entry_id, row.version + 1) in assessments else "unrecorded"
        by_entry.setdefault(row.entry_id, []).append({"reviewed_at": row.reviewed_at, "version": row.version,
                                                     "outcome": outcome, "reason": reason})

    # A revision may remove an ID from the current collection. Keep its timeline
    # on the last version of the original entry, alongside its replacement link.
    display_versions = {}
    for entry_id, version in versions:
        display_versions[entry_id] = max(version, display_versions.get(entry_id, version))
    display_versions.update(current)
    return {(entry_id, version): sorted(by_entry[entry_id], key=lambda item: item["version"], reverse=True)
            for entry_id, version in display_versions.items() if entry_id in by_entry}
