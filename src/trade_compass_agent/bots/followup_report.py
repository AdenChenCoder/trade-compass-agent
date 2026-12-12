"""Prepare a late daily check for review when its acquisition budget is spent."""
from datetime import date, datetime
import json

from trade_compass_agent.bots.cascades import SHANGHAI
from trade_compass_agent.data.metadata import EvidenceStatus, evidence_status
from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog, Gap, Observation, ReportDocument


def _market_day(stamp):
    if not stamp:
        return None
    if len(stamp) == 10:
        return date.fromisoformat(stamp)
    instant = datetime.fromisoformat(stamp)
    return instant.astimezone(SHANGHAI).date() if instant.tzinfo else None


def followup_document(context, destination, evidence, scope, *, include_current=False):
    if (destination is None or destination.kind != "bot_delayed_followup"
            or destination.market_phase != "post_close" or context.is_task_research
            or context.claim.get("close_review") or context.claim.get("event_batch")):
        return None
    day = destination.started_at.astimezone(SHANGHAI).date()
    if destination.scheduled_for.astimezone(SHANGHAI).date() == day:
        return saved_daily_report(evidence, scope, day, data_dir=context.service.data_dir if include_current else None)
    return None


def saved_daily_report(evidence, scope, day, *, data_dir=None):
    """Use dated closes and record the boundary of the completed read."""
    evidence = tuple(evidence)
    catalog = EvidenceCatalog.build(evidence, run_scope=scope)
    receipts = set()
    for receipt in catalog.receipts:
        payload = json.loads(receipt["result"])
        if receipt["tool"] == "bot_tool_info" or payload.get("error"):
            continue
        if (receipt["tool"] != "get_bars" or payload.get("timeframe") != "1d"
                or evidence_status(payload) != EvidenceStatus.AVAILABLE or not payload.get("bars")):
            return None
        receipts.add(receipt["id"])
    facts = [fact for fact in catalog.facts.values() if fact.receipt_id in receipts and fact.metric == "close"
             and fact.kind == "price" and fact.pointer.startswith("/bars/")]
    entities = {fact.entity for fact in facts}
    if len(entities) != 1 or "" in entities:
        return None
    days = [(fact, _market_day(fact.observed_at)) for fact in facts]
    if any(observed is None or observed > day for _, observed in days):
        return None
    prices = {}
    for fact, observed in days:
        prices.setdefault(observed, {}).setdefault((fact.value, fact.observed_at, fact.source, fact.scope), fact)
    if len(prices) >= 120 or any(len(observations) != 1 for observations in prices.values()):
        return None
    if day in prices:
        if data_dir is None:
            return None
        from trade_compass_agent.bots.close_review import observation_choices

        current, = prices[day].values()
        verified = observation_choices(evidence, scope, day.isoformat(), data_dir)
        if not any(fact.id == current.id for fact in verified.values()):
            return None
    symbol, = entities
    items = [Observation(id=f"daily-close-{observed}", type="fact", section="market", ref=next(iter(matches.values())).id)
             for observed, matches in sorted(prices.items(), reverse=True)]
    if day not in prices:
        gap = f"本次读取未取得 {symbol} 在 {day} 的收盘日线。最近取得的收盘记录为 {max(prices)}。"
        items.append(Gap(id="daily-close-coverage", type="gap", section="gaps", text=gap))
    return ReportDocument(schema_version=1, items=items)
