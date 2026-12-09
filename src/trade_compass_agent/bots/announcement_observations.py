"""Observed announcement baselines, cursor recovery, and immutable source events."""

from __future__ import annotations

import json
from collections import defaultdict
from contextlib import nullcontext
from datetime import date, datetime, time, timedelta, timezone

from trade_compass_agent.bots.models import HoldingAnnouncementsTrigger, ResponsibilitySpec, SourceInput
from trade_compass_agent.bots.observations import SHANGHAI, _market_phase, record_observation
from trade_compass_agent.bots.store import encode
from trade_compass_agent.config import load_app_config
from trade_compass_agent.data.announcements import SOURCE, AnnouncementGap, recent_announcements
from trade_compass_agent.ops.trading_calendar import is_trading_day, next_trading_day
from trade_compass_agent.portfolio import JsonPaperPortfolio
from trade_compass_agent.portfolio.trading_policy import portfolio_transaction

_OWNER = """JOIN bots b ON b.id=r.bot_id
WHERE r.state='active' AND b.lifecycle='active' AND b.owner_id=?
AND json_extract(b.spec,'$.autonomy_enabled')=1 AND json_extract(b.spec,'$.capabilities.web_research')=1
"""
_ACTIVE = "FROM bot_announcement_observers o JOIN bot_responsibilities r ON r.id=o.responsibility_id " + _OWNER
_HOLDINGS = "JOIN bot_responsibilities r ON r.id=s.responsibility_id " + _OWNER + (
    "AND json_extract(b.spec,'$.capabilities.portfolio_readonly')=1 "
)
_SCOPES = "FROM bot_holding_announcement_scopes s " + _HOLDINGS
_SYMBOLS = (
    "FROM bot_holding_announcement_symbols o JOIN bot_holding_announcement_scopes s "
    "ON s.responsibility_id=o.responsibility_id " + _HOLDINGS + "AND s.state='holding' "
)
INTERVAL = timedelta(minutes=15)
FIRST_CHECK = time(8, 30)
_SCOPE_INTERVAL = timedelta(minutes=1)

# Public listing categories, not judgments about investment impact.
_CANDIDATES = {
    "001002004007": "股票交易异常波动",
    "001002006004": "重大合同",
    "001002006013006": "违法违规",
    "001002006014": "诉讼仲裁",
    "001002007003004": "收购出售资产或股权",
}
_ROUTINE = {"001002003001002", "001002003004002", "001004003"}


def _classify(item):
    reasons = [_CANDIDATES[code] for code in item.category_codes if code in _CANDIDATES]
    if reasons:
        return "candidate", reasons
    if item.category_codes and set(item.category_codes) <= _ROUTINE:
        return "routine", []
    return "unclassified", []


def _holding_symbols(ledger, account):
    # These prefixes identify A-share common stocks; exclude funds, bonds and indices
    # in the same ledger. A failed ledger read must never look like an empty account.
    return {
        p.symbol for p in JsonPaperPortfolio(ledger).positions()
        if (account is None or p.account == account) and len(p.symbol) == 6 and p.symbol.isascii()
        and p.symbol.isdigit() and p.symbol.startswith(("00", "30", "60", "68", "4", "8", "920"))
    }


def _scope_evidence(row, spec, at):
    return {
        "mode": "observe", "objective": spec.objective, "condition": spec.trigger.model_dump(mode="json"),
        "market_phase": _market_phase(at.astimezone(SHANGHAI)), "scheduled_for": row["next_due_at"],
        "actual_wake_at": at.isoformat(), "source": SOURCE,
    }


def _sync_holding_scopes(service, ledger, at):
    stamp = at.isoformat()
    with service.connect() as db:
        scopes = db.execute(
            "SELECT s.*,r.bot_id,r.revision,r.spec,b.revision AS bot_revision,NULL AS held_symbol " + _SCOPES
            + "AND s.next_due_at<=? ORDER BY s.next_due_at,s.responsibility_id LIMIT 10",
            (service.owner_id, stamp),
        ).fetchall()
    if not scopes:
        return
    with portfolio_transaction(ledger), service.connect(write=True) as db:
        for row in scopes:
            spec = ResponsibilitySpec.model_validate_json(row["spec"])
            if not db.execute(
                "SELECT 1 " + _SCOPES + "AND r.id=? AND s.next_due_at=? AND r.revision=? AND b.revision=?",
                (service.owner_id, row["responsibility_id"], row["next_due_at"], row["revision"], row["bot_revision"]),
            ).fetchone():
                continue
            evidence = _scope_evidence(row, spec, at)
            try:
                symbols = _holding_symbols(ledger, spec.trigger.account)
            except (OSError, ValueError, KeyError, TypeError):
                state = "unavailable"
                if row["state"] != state:
                    _record(service, db, row, "observation_gap", {**evidence, "reason": "holding_ledger_unavailable"})
            else:
                old = {item[0] for item in db.execute(
                    "SELECT symbol FROM bot_holding_announcement_symbols WHERE responsibility_id=?", (row["responsibility_id"],)
                )}
                state = "holding" if symbols else "empty"
                db.executemany("DELETE FROM bot_holding_announcement_symbols WHERE responsibility_id=? AND symbol=?",
                               ((row["responsibility_id"], symbol) for symbol in old - symbols))
                db.executemany(
                    "INSERT INTO bot_holding_announcement_symbols(responsibility_id,symbol,entered_at,next_due_at) VALUES(?,?,?,?)",
                    ((row["responsibility_id"], symbol, stamp, stamp) for symbol in sorted(symbols - old)),
                )
                if state == "empty" and row["state"] != state:
                    _record(service, db, row, "announcement_no_holdings", evidence)
            db.execute("UPDATE bot_holding_announcement_scopes SET state=?,next_due_at=? WHERE responsibility_id=?", (
                state, (at + _SCOPE_INTERVAL).isoformat(), row["responsibility_id"],
            ))


def _next_check(local: datetime) -> str:
    candidate = local + INTERVAL
    if not is_trading_day(local.date()) or candidate.date() != local.date():
        candidate = datetime.combine(next_trading_day(local.date()), FIRST_CHECK, SHANGHAI)
    return candidate.astimezone(timezone.utc).isoformat()


def _source_event(service, db, bot_id, symbol, item, stamp):
    key = f"announcement:eastmoney:{symbol}:{item.article_id}"
    if row := db.execute("SELECT id,payload FROM bot_events WHERE bot_id=? AND dedupe_key=?", (bot_id, key)).fetchone():
        return {"event_id": row["id"], **json.loads(row["payload"])}
    source = SourceInput(name=item.title[:200], collection="announcements", logical_id=item.article_id, content=encode({
        "title": item.title, "symbol": symbol, "published_on": item.published_on.isoformat(),
        "article_id": item.article_id, "url": item.url, "source": SOURCE, "category_codes": item.category_codes,
    }))
    source_id, = service._store_sources(db, bot_id, [(source, None, None)], announce=False)
    payload = {
        "symbol": symbol, "article_id": item.article_id, "published_on": item.published_on.isoformat(),
        "source_id": source_id, "source_ids": [source_id], "url": item.url,
        "source": SOURCE, "data_quality": "verified_listing", "taint": "external", "hop_count": 0,
    }
    event_id = service._event(db, bot_id, "announcement", key, payload, state="observed", created_at=stamp)
    return {"event_id": event_id, **payload}


def _record(service, db, row, outcome, evidence, *, observed=False):
    scope = f":{row['held_symbol']}" if row["held_symbol"] else ""
    key = f"announcement-observer:{row['responsibility_id']}{scope}:{row['next_due_at']}:{evidence.get('reason', outcome)}"
    event_id = record_observation(service, db, row, "announcement_observation", key, outcome, evidence,
                                  observed_at=evidence["actual_wake_at"] if observed else None)
    if outcome == "announcement_added" and evidence["condition"].get("review_documents"):
        from trade_compass_agent.bots.announcement_review import enqueue

        enqueue(service, db, row["bot_id"], event_id, evidence)


def _observe(service, row, spec, cursor, items, gap, at, next_due, ledger):
    stamp = at.isoformat()
    local = at.astimezone(SHANGHAI)
    today = local.date()
    scheduled = datetime.fromisoformat(row["next_due_at"])
    held = isinstance(spec.trigger, HoldingAnnouncementsTrigger)
    symbol = row["held_symbol"] if held else spec.trigger.symbol
    evidence = _scope_evidence(row, spec, at)
    extra, args = ("AND o.symbol=? AND o.entered_at=?", (symbol, row["entered_at"])) if held else ("", ())
    if held:
        evidence["symbol"] = symbol
    with (portfolio_transaction(ledger) if held else nullcontext()), service.connect(write=True) as db:
        current = db.execute(
            "SELECT 1 " + (_SYMBOLS if held else _ACTIVE) + "AND r.id=? AND o.next_due_at=? AND r.revision=? AND b.revision=? " + extra,
            (service.owner_id, row["responsibility_id"], row["next_due_at"], row["revision"], row["bot_revision"], *args),
        ).fetchone()
        if current is None:
            return
        if held:
            try:
                if symbol not in _holding_symbols(ledger, spec.trigger.account):
                    db.execute("DELETE FROM bot_holding_announcement_symbols WHERE responsibility_id=? AND symbol=?",
                               (row["responsibility_id"], symbol))
                    return
            except (OSError, ValueError, KeyError, TypeError):
                # Scope reconciliation records the gap without moving any cursor.
                return
        if cursor and at - scheduled > INTERVAL and is_trading_day(scheduled.astimezone(SHANGHAI).date()):
            _record(service, db, row, "observation_gap", {**evidence, "reason": "missed_announcement_check"})
        if gap:
            outcome = "observation_gap"
            evidence["reason"] = gap
        elif items is None:
            outcome = "announcement_market_closed"
        else:
            latest = max((item.published_on for item in items), default=today)
            if cursor:
                floor = date.fromisoformat(cursor["date"])
                items = [item for item in items if item.published_on >= floor]
                new_items = [item for item in items if item.article_id not in cursor["ids"]]
                if cursor["ids"] and not set(cursor["ids"]).intersection(item.article_id for item in items):
                    outcome = "observation_gap"
                    evidence["reason"] = "announcement_continuity"
                else:
                    outcome = "announcement_added" if new_items else "announcement_unchanged"
                    if new_items and held:
                        evidence["announcements"] = []
                        for item in new_items:
                            classification, categories = _classify(item)
                            evidence["announcements"].append({
                                **_source_event(service, db, row["bot_id"], symbol, item, stamp),
                                "classification": classification, "categories": categories,
                            })
                        if all(item["classification"] == "routine" for item in evidence["announcements"]):
                            outcome = "announcement_routine_only"
                    elif new_items:
                        evidence["announcements"] = [
                            _source_event(service, db, row["bot_id"], symbol, item, stamp) for item in new_items
                        ]
                    latest = max((item.published_on for item in items), default=floor)
            else:
                outcome = "announcement_baseline"
                items = [item for item in items if item.published_on == latest]
                evidence["baseline_count"] = len(items)
            if outcome != "observation_gap":
                ids = {item.article_id for item in items if item.published_on == latest}
                if cursor and latest.isoformat() == cursor["date"]:
                    ids.update(cursor["ids"])
                cursor = {"date": latest.isoformat(), "ids": sorted(ids)}
        state = f"{today}:{evidence.get('reason', outcome)}"
        if outcome in {"announcement_added", "announcement_routine_only"} or row["last_state"] != state:
            _record(service, db, row, outcome, evidence, observed=items is not None and outcome != "observation_gap")
        update = "UPDATE bot_holding_announcement_symbols" if held else "UPDATE bot_announcement_observers"
        db.execute(update + " SET next_due_at=?,cursor=?,last_state=? WHERE responsibility_id=?" + (" AND symbol=?" if held else ""),
                   (next_due, encode(cursor) if cursor else None, state, row["responsibility_id"], *((symbol,) if held else ())))


def maintain_announcement_observers(service, *, config=None) -> None:
    at = datetime.now(timezone.utc)
    ledger = service.data_dir / "paper_trades.jsonl"
    _sync_holding_scopes(service, ledger, at)
    with service.connect() as db:
        rows = db.execute(
            "SELECT o.responsibility_id,o.next_due_at,o.cursor,o.last_state,r.bot_id,r.spec,r.revision,b.revision AS bot_revision,"
            "NULL AS held_symbol,NULL AS entered_at,0 AS review_documents " + _ACTIVE + "AND o.next_due_at<=? UNION ALL "
            "SELECT o.responsibility_id,o.next_due_at,o.cursor,o.last_state,r.bot_id,r.spec,r.revision,b.revision,"
            "o.symbol,o.entered_at,EXISTS(SELECT 1 FROM bot_holding_announcement_permissions p "
            "WHERE p.responsibility_id=r.id AND p.responsibility_revision=r.revision) "
            + _SYMBOLS + "AND o.next_due_at<=? ORDER BY next_due_at,responsibility_id LIMIT 30",
            (service.owner_id, at.isoformat(), service.owner_id, at.isoformat()),
        ).fetchall()
    if not rows:
        return
    local = at.astimezone(SHANGHAI)
    today = local.date()
    trading = is_trading_day(today)
    next_due = _next_check(local)
    due = defaultdict(list)
    for row in rows:
        spec = ResponsibilitySpec.model_validate_json(row["spec"])
        if row["review_documents"]:
            spec.trigger.review_documents = True
        cursor = json.loads(row["cursor"]) if row["cursor"] else None
        if cursor and not trading:
            _observe(service, row, spec, cursor, None, None, at, next_due, ledger)
        else:
            symbol = row["held_symbol"] or spec.trigger.symbol
            if len(due) < 10 or symbol in due:
                due[symbol].append((row, spec, cursor))
    if not due:
        return
    sample = (config or load_app_config()).data_provider == "sample"
    for symbol, observers in due.items():
        floor = min((date.fromisoformat(cursor["date"]) for _, _, cursor in observers if cursor), default=None)
        items, gap = None, None
        try:
            if sample:
                raise AnnouncementGap("announcement_sample")
            items = recent_announcements(symbol, since=floor, today=today)
        except AnnouncementGap as exc:
            gap = exc.reason
        except Exception:
            gap = "announcement_unavailable"
        for row, spec, cursor in observers:
            _observe(service, row, spec, cursor, items, gap, at, next_due, ledger)
