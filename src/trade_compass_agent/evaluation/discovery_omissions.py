"""Offline review only. Future returns must never feed a research packet."""

from collections import defaultdict
from math import prod
from statistics import median

from trade_compass_agent.evaluation.discovery_shadow import _numeric


def retrospective(current, packets, items, future):
    """Attribute exposure using actual input packets, not a regenerated shortlist."""
    day, market = current["day"], current["market"]
    if not future or min(future) <= day:
        raise ValueError("forward observations required")
    boards, shown, started = set(), set(), set()
    for packet in packets:
        if packet["day"] != day:
            raise ValueError("mixed decision dates")
        if packet["subject"] in market:
            started.add(packet["subject"])
        summaries = packet.get("summaries") or {}
        if packet.get("direction"):
            shown.update(summaries.keys() & market.keys())
        elif packet.get("market"):
            boards.update(summaries)
        boards.update((packet.get("rotation") or {}).get("options", {}))
    reviewed = {}
    for item in items:
        if item["day"] != day or item["subject"] not in started or item["subject"] in reviewed:
            raise ValueError("unbound or ambiguous study")
        reviewed[item["subject"]] = item
    returns, groups = {}, defaultdict(list)
    for code, row in market.items():
        rates = [future[d].get(code) for d in sorted(future)]
        if all(_numeric(rate) and rate >= -100 for rate in rates):
            returns[code] = 100 * (prod(1 + rate / 100 for rate in rates) - 1)
            if row.get("BOARD_NAME"):
                groups[row["BOARD_NAME"]].append(code)
    result = {}
    for code, row in market.items():
        board = row.get("BOARD_NAME")
        if code in reviewed:
            stage = "reviewed"
        elif code in started:
            stage = "unfinished"
        elif code in shown:
            stage = "shown"
        elif board in boards:
            stage = "board_only"
        else:
            stage = "outside"
        peers = [returns[c] for c in groups[board] if c != code]
        excess = returns[code] - median(peers) if code in returns and len(peers) >= 5 else None
        item = reviewed.get(code)
        result[code] = dict(stage=stage, change=returns.get(code), excess=excess, peers=len(peers),
                            verdict=item["expectation"]["verdict"] if item else None,
                            condition=(item.get("condition") or {}).get("state") if item else None)
    return result
