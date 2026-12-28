"""Opt-in main-session and local inbox delivery. No channel or trading adapters."""
from datetime import datetime, timedelta
import json
from zoneinfo import ZoneInfo

from trade_compass_agent.bots.store import now
from trade_compass_agent.evaluation.discovery_followup import cited_deadline, delivery_key, quoted_time, track
from trade_compass_agent.evaluation.agent_research import _hash

ZONE = ZoneInfo("Asia/Shanghai")
_IN_CONVERSATION = ("local", "delivered", "published", "scheduled")


def minute():
    return datetime.now(ZONE).strftime("%H:%M")


def _today():
    return str(datetime.now(ZONE).date())


def enqueue(db, bot, state, run_id, notify):
    """Called inside the same transaction as the public study, never for old studies."""
    event = state["events"][-1]
    result = event.get("result", {})
    if event["action"] == "native_report":
        from trade_compass_agent.bots.discovery_review import _native_studies
        if result["failure"] or event["audit"]["run_id"] != run_id:
            return
        identity, report = next(_native_studies(bot["id"], state))
        for n in report.get("decisions", []):
            if n["action"] in ("alert", "correct"):
                target = dict(report_id=identity, subject=n["subject"], hypothesis=n.get("hypothesis"))
                _queue(db, bot, state, delivery_key(identity, n), report["day"], notify, target)
        return
    if (event["action"] != "reviewed" or not result.get("expectation")
            or event["audit"]["run_id"] != run_id or not event.get("evidence_hash")):
        return
    day = state["frontier"]["day"]
    identity = _hash([bot["id"], state["plan"], event["topic"], day, event["index"], result])
    _queue(db, bot, state, identity, day, notify, dict(report_id=identity, subject=state["topics"][event["topic"]]["subject"]))


def _queue(db, bot, state, identity, day, notify, target):
    db.execute("""CREATE TABLE IF NOT EXISTS bot_research_delivery(
        bot_id TEXT NOT NULL REFERENCES bots(id), study TEXT PRIMARY KEY, revision INTEGER NOT NULL,
        control_revision INTEGER NOT NULL, session TEXT NOT NULL, day TEXT NOT NULL, created TEXT NOT NULL, notify INTEGER NOT NULL,
        status TEXT NOT NULL, kind TEXT, parent TEXT, reason TEXT, target TEXT)""")
    if not any(c[1] == "target" for c in db.execute("PRAGMA table_info(bot_research_delivery)")):
        db.execute("ALTER TABLE bot_research_delivery ADD COLUMN target TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS bot_research_by_owner ON bot_research_delivery(bot_id)")
    db.execute("""INSERT OR IGNORE INTO bot_research_delivery
        (bot_id,study,revision,control_revision,session,day,created,notify,status,target)
        VALUES(?,?,?,?,?,?,?,?,'pending',?)""",
               (bot["id"], identity, bot["revision"], state.get("control_revision", 0),
                bot["main_session_id"], day, now(), int(notify), json.dumps(target, ensure_ascii=False)))


def _target(intent):
    try:
        value = json.loads(intent.get("target") or "null")
    except (TypeError, ValueError):
        return None
    if isinstance(value, dict) and isinstance(value.get("report_id"), str) and value["report_id"]:
        return {k: value[k] for k in ("report_id", "subject", "hypothesis", "message_hash")
                if isinstance(value.get(k), str)}


def _message(service, intent, cache):
    """A receipt records a past write, not proof the conversation is still readable."""
    session_id = intent["session"]
    if session_id not in cache:
        _, cache[session_id] = service._read_main(session_id)
    if cache[session_id] is None:
        return None, "unreadable_message"
    msg = cache[session_id].get("research-" + intent["study"])
    if not msg:
        return None, "missing_message"
    target = _target(intent)
    if (msg.role != "assistant" or not msg.content.strip() or msg.metadata.get("bot_id") != intent["bot_id"]
            or not msg.metadata.get("discovery_study") or (intent.get("target") and not target)
            or (target and msg.metadata["discovery_study"] != target["report_id"])):
        return None, "unreadable_message"
    if target and "message_hash" in target and target["message_hash"] != _hash([msg.content, msg.metadata]):
        return None, "unreadable_message"
    return msg, None


def notification_targets(service, db, bot_id, keys):
    """Resolve only this owner's original published items. History survives a pause."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bot_research_delivery'").fetchone():
        return []
    targets, sessions = [], {}
    for key in keys:
        row = db.execute("SELECT d.rowid AS queued,d.* FROM bot_research_delivery d JOIN bots b ON d.bot_id=b.id "
                         "WHERE d.bot_id=? AND d.study=? AND b.owner_id=?", (bot_id, key, service.owner_id)).fetchone()
        if not row or row["status"] not in _IN_CONVERSATION or not row["notify"]:
            continue
        intent = dict(row)
        target = _target(intent)
        if not target:
            # An older entry must resolve through the actual original message.
            message, _ = _message(service, intent, sessions)
            if not message:
                continue
            target = dict(report_id=message.metadata["discovery_study"])
        target.pop("message_hash", None)
        targets.append((row["queued"], dict(target, id=key)))
    # Brief IDs are sorted for deduplication. The actual body follows the durable queue.
    return [target for _, target in sorted(targets, key=lambda pair: pair[0])]


def check_receipts(service, history, sessions):
    """Project readability onto a private copy without changing the durable acknowledgements."""
    for intent in history.values():
        if intent["status"] in _IN_CONVERSATION:
            _, issue = _message(service, intent, sessions)
            if issue:
                intent["recorded_delivery"], intent["status"] = intent["status"], issue


def receipts(db, bot_id, *, service=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bot_research_delivery'").fetchone():
        return {}
    history = {r["study"]: dict(r) for r in db.execute(
        "SELECT * FROM bot_research_delivery WHERE bot_id=? ORDER BY rowid", (bot_id,))}
    if service is not None:
        check_receipts(service, history, {})
    return history


def published_parent(items, history, start, session):
    """Walk only verified follow-up edges, stopping at the most recent publication."""
    current = start
    while current:
        receipt = history.get(current["id"])
        if receipt and receipt["status"] in _IN_CONVERSATION:
            return current if receipt["session"] == session else None
        prior = items.get((current.get("previous") or {}).get("id"))
        if (not prior or prior["day"] >= current["day"] or prior["subject"] != current["subject"]
                or (prior.get("condition") or {}).get("next_id") != current["id"]):
            return None
        current = prior
    return None


def published_context(service, db, bot, state, packet):
    from trade_compass_agent.bots.discovery_review import project

    history = receipts(db, bot["id"], service=service)
    if not history:
        return
    rows = project(bot["id"], bot, state, history, {})["items"]
    wake = packet["wake"]
    topic = state["topics"][state["lease"]["key"]]
    from trade_compass_agent.evaluation.discovery_tracking import linked
    if not linked(state, topic, wake):
        return
    candidates = [r for r in rows if r["subject"] == topic["subject"] and r["day"] == wake["after"]
                  and (r.get("condition") or {}).get("state") in ("ready", "running")]
    if len(candidates) == 1:
        parent = published_parent({r["id"]: r for r in rows}, history, candidates[0], bot["main_session_id"])
        if parent:
            packet["published_thesis"] = parent["expectation"]
            packet["published_day"] = parent["day"]
            packet["published_basis"] = [
                dict(kind=r["kind"], quote=r["quote"], article=r.get("article"))
                for r in parent["evidence"] if r.get("quote") and r["status"] == "observed"
                and r["day"] == parent["day"]
            ]


def _native_items(view):
    previous = {}
    for report in reversed(view.get("native_reviews", [])):
        pairs = {pair["identity"]: pair for pair in report.get("comparisons", [])}
        for n in report["decisions"]:
            prior = previous.get(track(n))
            linked = prior and prior["day"] == n["parent"] and prior["day"] < n["day"]
            item = dict(n, native=True, report_id=report["id"],
                        status="current" if n["day"] == view["day"] else "old")
            if n.get("comparison_id"):
                item["comparison"] = pairs.get(n["comparison_id"])
            if linked:
                item["previous"] = dict(id=prior["id"])
                prior["condition"] = dict(next_id=n["id"])
            previous[track(n)] = item
            yield item


def link_decisions(reviews, history):
    """Attach navigation only to the reader's copy, using the same edges as delivery."""
    if not reviews:
        return
    notes = {n["id"]: n for r in reviews for n in r["decisions"]}
    view = dict(native_reviews=reviews, day=reviews[0]["day"])
    items = {i["id"]: i for i in _native_items(view)}

    def link(source, target, relation):
        ref = dict(relation=relation, report_id=target["report_id"], id=target["id"], day=target["day"])
        notes[source["id"]].setdefault("links", []).append(ref)

    for key, item in items.items():
        if not item.get("previous"):
            continue
        previous = items[item["previous"]["id"]]
        receipt = history.get(key, {})
        corrected = None
        if (item["action"] == "correct" and receipt.get("kind") == "correction"
                and receipt.get("status") in _IN_CONVERSATION and receipt.get("session") and receipt.get("parent")):
            published = published_parent(items, history, previous, receipt["session"])
            if published and published["id"] == receipt["parent"]:
                corrected = published
                link(item, corrected, "corrects")
                link(corrected, item, "corrected_by")
        # A silent recheck and the message being corrected need not be the same decision.
        if previous is not corrected:
            link(item, previous, "previous")
            link(previous, item, "next")


def _kind(item, parent):
    if item.get("native"):
        if (item.get("evidence") or {}).get("status") != "observed" or item.get("claim_issue"):
            return None
        if item["action"] == "correct":
            return "correction" if parent else None
        if item["action"] == "alert" and (not parent or item["finding"] != parent["finding"]):
            if item.get("benchmark"):
                from trade_compass_agent.evaluation.discovery_native_comparison import supports_alert
                if not supports_alert(item, item.get("comparison")):
                    return None
            return "update"
        return None
    if item["quote_origin"]["state"] != "same_day" or (item["market"] or {}).get("conflict"):
        return None
    if (item["condition"] or {}).get("state") in {"unverified", "taken_over"}:
        return None
    if not any(r.get("quote") and r["status"] == "observed" and r["day"] == item["day"] for r in item["evidence"]):
        return None
    if parent:
        quoted = {"".join(r["quote"].split()) for r in parent["evidence"] if r.get("quote")}
        if not any(r.get("quote") and r["status"] == "observed" and r["day"] == item["day"]
                   and "".join(r["quote"].split()) not in quoted for r in item["evidence"]):
            return None
    verdict = item["expectation"]["verdict"]
    # A newly verified fact can invalidate a previously delivered thesis even
    # when today's pricing remains uncertain. A valuation change alone cannot.
    if parent and item.get("correction"):
        return "correction"
    if not item["review"]:
        return None
    if item["signal"] == "risk" and verdict == "risk":
        return "risk"
    prices = item.get("price_scenarios") or {}
    if (item["signal"] == "opportunity" and verdict == "underpriced" and item["until"]
            and item["until"] > item["day"] and prices.get("unchanged", 0) > 0 and "compression" in prices):
        return "opportunity"
    return None


def _series(items):
    """A reading aid for related first alerts. Never confer another decision's delivery rights."""
    groups = {}
    for item in items:
        if (not item.get("native") or item["status"] != "current" or not item.get("hypothesis")
                or any(item.get(k) for k in ("parent", "previous", "benchmark", "members", "reminder"))
                or _kind(item, None) != "update"):
            continue
        signature = _hash([item.get(k) for k in (
            "report_id", "hypothesis", "method", "invalidate", "revisit", "above", "below")])
        groups.setdefault(signature, []).append(item)
    return {item["id"]: dict(id=signature, subject=item["subject"], hypothesis=item["hypothesis"],
                             finding=item["finding"], day=item["day"])
            for signature, group in groups.items() if len(group) > 1 for item in group}


def _content(item, kind, parent, *, legacy_pair=False):
    if item.get("native"):
        label = "研究更正" if kind == "correction" else "研究提醒"
        rows = [f"{label} · {item['subject']} · {item['day']} · 未经核验"]
        if item.get("benchmark"):
            rows.append(("同方向比较基准为 " if legacy_pair else "比较基准为 ") + item["benchmark"] + "。")
        if item.get("hypothesis"):
            rows.append(item["hypothesis"])
        if item.get("members"):
            rows.append(f"原观察样本共 {len(item['members'])} 家，结论限于所选样本。")
        rows.extend((item.get("evidence") or {}).get("indices", []))
        if pair := item.get("comparison"):
            if not legacy_pair and pair.get("relative_label"):
                rows.append(pair["relative_label"])
            rows.extend([pair["mechanism"], pair["judgment"], "额外风险为" + pair["downside"],
                         ("原基准可能更合适的条件为" if legacy_pair else "比较失效条件为") + pair["invalidate"],
                         "仅为条件比较，尚未核对账户目标、风险约束和实际换仓成本。"])
        if parent:
            rows.append(f"此前（{parent['day']}）的判断为「{parent['finding']}」。")
        rows.extend([item["finding"], "反证条件为" + item["invalidate"],
                     "依据为" + item.get("source_name", "当日公开资料") + "。"])
        checks = [prefix + str(item[k]) for k, prefix in (
            ("revisit", "观察日达到 "), ("above", "收盘价不低于 "), ("below", "收盘价不高于 ")) if item[k]]
        rows.append("复查条件为" + "或".join(checks) + "。")
        if until := _window(item):
            rows.append(f"当日 {until} 前需留意　" + item["reminder"]["delay_cost"])
        return "\n\n".join(rows)
    label = {"correction": "研究更正", "risk": "风险复核", "opportunity": "机会复核"}[kind]
    thesis = item["expectation"]
    rows = [f"{label} · {item['subject']} · {item['day']}"]
    if parent:
        rows.append(f"此前（{parent['day']}）的判断为「{parent['expectation']['variant']}」。")
    if kind == "correction":
        rows.append(item["correction"])
    rows.extend([item["why_now"], item["reason"], f"价格隐含的预期为「{thesis['implied']}」。",
                 f"本次判断为「{thesis['variant']}」。", f"另一种解释是「{item['alternative']}」。",
                 f"反证条件为「{thesis['invalidate']}」。"])
    rows.append(f"待验证的变化为「{thesis['catalyst']}」。")
    if kind == "opportunity":
        prices = item["price_scenarios"]
        rows.append(f"假设未来 12 个月每股盈利增长 {prices['unchanged']:.1f}%，市盈率不变时价格回报为"
                    f" {prices['unchanged']:+.1f}%，市盈率收缩 20% 时为 {prices['compression']:+.1f}%。"
                    "仅为情景测算，未计分红及费用。")
    if item["follow_up"] and item["until"]:
        rows.append(f"跟踪至 {item['until']}，条件满足时复核「{item['follow_up']}」。")
    return "\n\n".join(rows)


def _window(item):
    reminder = item.get("reminder")
    if not reminder:
        return None
    if item.get("native"):
        return cited_deadline(item, item.get("evidence"))
    for ref in item["evidence"]:
        if (ref["day"] == item["day"] and ref["status"] == "observed"
                and quoted_time(ref.get("quote") or "", item["day"], reminder["until"])):
            return reminder["until"]
    return None


def _expires(item):
    start = datetime.fromisoformat(item["day"]).replace(tzinfo=ZONE)
    if until := _window(item):
        hour, minute_of_hour = map(int, until.split(":"))
        return start.replace(hour=hour, minute=minute_of_hour).timestamp()
    return (start + timedelta(days=1)).timestamp()


def deadline(service, key):
    """A paired device only receives a generic task hint while the original is still eligible."""
    from trade_compass_agent.bots.discovery_review import _active, _load, inbox
    from trade_compass_agent.bots.store import BotError

    try:
        with service.connect() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='bot_research_delivery'").fetchone():
                return None
            row = db.execute("SELECT bot_id FROM bot_research_delivery WHERE study=?", (key,)).fetchone()
            if not row:
                return None
            bot_id = row[0]
            db.execute("BEGIN")
            _, original = _load(service, db, bot_id)
        view = inbox(service, bot_id)
        item = next((i for i in view["items"] if i["id"] == key), None)
        if item is None:
            item = next((i for i in _native_items(view) if i["id"] == key), None)
        if (not item or item["status"] != "current" or item["day"] != _today()
                or item.get("claim_issue") or (_window(item) and minute() >= _window(item))):
            return None
        with service.connect() as db:
            db.execute("BEGIN")
            bot, state = _load(service, db, bot_id)
            intent = receipts(db, bot_id, service=service)[key]
            if (state != original or not _active(bot, state) or intent["status"] != "delivered"
                    or not intent["notify"] or intent["revision"] != bot["revision"]
                    or intent["session"] != bot["main_session_id"]
                    or intent["control_revision"] != state.get("control_revision", 0)
                    or any(c["study_id"] == key for c in state.get("followup_controls", {}).values())
                    or (item.get("condition") or {}).get("state") == "taken_over"
                    or not _may_publish(db, service, bot, state, item)):
                return None
            return _expires(item)
    except (BotError, ValueError, OSError, KeyError, TypeError):
        return None


def _batch(service, bot_id, original, at, entries):
    from trade_compass_agent.bots.discovery_review import _active, _load
    from trade_compass_agent.domain import Notification
    from trade_compass_agent.ops.notifications import JsonNotificationStore

    with service.connect(write=True) as db:
        bot, state = _load(service, db, bot_id)
        if state != original or not _active(bot, state):
            return
        history = receipts(db, bot_id, service=service)
        ready = []
        for key, item in entries:
            r = history[key]
            if (r["status"] == "scheduled" and r["day"] == _today() and bot["revision"] == r["revision"]
                    and bot["main_session_id"] == r["session"] and (at is None or minute() >= at)
                    and state.get("control_revision", 0) == r["control_revision"]
                    and _may_publish(db, service, bot, state, item)
                    and (not _window(item) or minute() < _window(item))):
                ready.append(key)
        if not ready:
            return
        event = "research-brief:" + ":".join(sorted(ready))
        titles = {"correction": "更正", "risk": "风险", "opportunity": "机会", "update": "研究提醒"}
        rows = []
        for key, item in entries:
            if key in ready:
                text = item["finding"] if item.get("native") else item["expectation"]["variant"]
                status = " · 未经核验" if item.get("native") else ""
                rows.append(f"{titles[history[key]['kind']]} · {item['subject']}{status} · {text}")
        log = JsonNotificationStore(service.data_dir/"notifications.jsonl")
        log.append(Notification(channel=f"bot:{bot_id}", title=bot["spec"]["name"]+" · 研究简报",
                                message="\n".join(rows), severity="info"), event_id=event, once=True)
        db.executemany("UPDATE bot_research_delivery SET status='delivered' WHERE study=?", [(k,) for k in ready])


def _reconcile_without_sending(db, service, intent, reason):
    key, stage = intent["study"], intent["status"]
    # A previous write may have survived a lost SQLite acknowledgement.
    # Never reissue an expired or revoked message in order to check it.
    existing, issue = _message(service, intent, {})
    status = ("uncertain" if issue == "unreadable_message" else "withheld") if stage == "pending" and not existing else "local"
    if existing and intent["notify"]:
        from trade_compass_agent.ops.notifications import JsonNotificationStore
        log = JsonNotificationStore(service.data_dir/"notifications.jsonl")
        if key in log.received_research(f"bot:{intent['bot_id']}", {key}):
            status = "delivered"
    db.execute("UPDATE bot_research_delivery SET status=?, reason=?, kind=COALESCE(kind,?), "
               "parent=COALESCE(parent,?) WHERE study=?",
               (status, reason, existing.metadata.get("research_kind") if existing else None,
                existing.metadata.get("previous_study") if existing else None, key))


def retire_daily(db, service, bot_id):
    """Settings and pending intents change together, even if no worker will run again."""
    for intent in receipts(db, bot_id).values():
        if intent["status"] in ("pending", "published", "scheduled"):
            _reconcile_without_sending(db, service, intent, "inactive")


def _may_publish(db, service, bot, state, item):
    from trade_compass_agent.bots.discovery_settings import _settings, Options, report_shared
    from trade_compass_agent.bots.discovery_review import _native_studies
    revision, data = _settings(db, bot["id"])
    if not revision:
        return True
    options = Options.model_validate(data["options"])
    if not options.enabled or not options.local_updates:
        return False
    if not item or not item.get("native"):
        return False
    report = next((r for key, r in _native_studies(bot["id"], state) if key == item["report_id"]), None)
    if not report:
        return False
    # A ledger may change after result settlement, before publication or process recovery.
    return report_shared(service, bot, options, report)


def drain(service, bot_id, *, notify):
    """Reconcile durable decisions. Each destination is idempotent across a lost commit."""
    from trade_compass_agent.bots.discovery_review import _active, _load, inbox

    with service.connect() as db:
        pending = [k for k, r in receipts(db, bot_id).items() if r["status"] in ("pending", "published", "scheduled")]
    if not pending:
        return
    # Validate the evidence outside the writer transaction, then check its exact source again.
    with service.connect() as db:
        _, original = _load(service, db, bot_id)
    view = inbox(service, bot_id)
    items = {i["id"]: i for i in view["items"]}
    items.update((i["id"], i) for i in _native_items(view))
    series = _series(items.values()) if original and original.get("managed_enabled") else {}
    from trade_compass_agent.ops.notifications import JsonNotificationStore
    store = JsonNotificationStore(service.data_dir/"notifications.jsonl")
    confirmed = store.received_research(f"bot:{bot_id}", set(pending))
    batches = {}
    waiting = False
    for key in pending:
        for stage in ("pending", "published", "scheduled"):
            with service.connect(write=True) as db:
                bot, state = _load(service, db, bot_id)
                history = receipts(db, bot_id)
                intent = history[key]
                if state != original:
                    return
                if intent["status"] != stage:
                    continue
                if stage in ("published", "scheduled") and key in confirmed:
                    db.execute("UPDATE bot_research_delivery SET status='delivered' WHERE study=?", (key,))
                    continue
                if stage == "pending":
                    session, issue = service._conversation(db, bot, history=history)
                else:
                    check_receipts(service, history, {})
                if "recorded_delivery" in intent:
                    _reconcile_without_sending(db, service, {**intent, "status": stage}, intent["status"])
                    continue
                item = items.get(key)
                previous = (item or {}).get("previous") or {}
                parent = published_parent(items, history, items.get(previous.get("id")), intent["session"])
                reason = None
                if (not _active(bot, state) or bot["revision"] != intent["revision"]
                        or bot["main_session_id"] != intent["session"]
                        or state.get("control_revision", 0) != intent["control_revision"]
                        or not _may_publish(db, service, bot, state, item)):
                    reason = "inactive"
                elif (item and item.get("native") and any(
                        c["study_id"] == key for c in state.get("followup_controls", {}).values())):
                    # Resuming never replays an alert withheld by an earlier pause.
                    reason = "inactive"
                elif not item or item["status"] != "current" or intent["day"] != _today():
                    reason = "expired"
                elif _window(item) and minute() >= _window(item):
                    reason = "expired"
                elif item.get("claim_issue"):
                    reason = item["claim_issue"]
                elif not (kind := _kind(item, parent)):
                    reason = "insufficient"
                message_id = "research-" + key
                if reason:
                    _reconcile_without_sending(db, service, intent, reason)
                    continue
                if stage == "pending" and issue:
                    # Leave the intent pending. Recovery will check scope, expiry and the
                    # original message ID again, never start a replacement transcript.
                    continue
                payload = dict(role="assistant", bot_id=bot_id, content=_content(item, kind, parent),
                               discovery_study=item.get("report_id", key), research_kind=kind, previous_study=parent and parent["id"])
                if key in series:
                    payload["research_series"] = series[key]
                row = dict(id=message_id, session_id=intent["session"], created_at=intent["created"])
                briefing = item.get("briefing")
                enabled = bool(notify and intent["notify"])
                if stage == "pending":
                    if item.get("native") and item.get("benchmark"):
                        # A pre-upgrade append may have committed before its SQL acknowledgement.
                        # Only reuse the exact previous rendering. append_once still verifies all metadata.
                        prior = next((m for m in session.messages if m.message_id == message_id), None) if session else None
                        if prior and prior.content == _content(item, kind, parent, legacy_pair=True):
                            payload["content"] = prior.content
                    service._materialize_publication(row, payload)
                    if intent.get("target"):
                        metadata = service._publication_metadata(payload)
                        db.execute("UPDATE bot_research_delivery SET target=json_set(target,'$.message_hash',?) "
                                   "WHERE study=?", (_hash([payload["content"], metadata]), key))
                    status = "published"
                    if not enabled:
                        status = "local"
                    elif item.get("native") and (briefing or state.get("managed_enabled")):
                        # New owner-managed observations group same-turn reminders unless delay loses a cited window.
                        if not (briefing and _window(item) and _window(item) <= briefing["at"]):
                            status = "scheduled"
                    elif briefing and not (_window(item) and _window(item) <= briefing["at"]):
                        status = "scheduled" if briefing["now"] < briefing["at"] else "local"
                    db.execute("UPDATE bot_research_delivery SET status=?,kind=?,parent=? WHERE study=?",
                               (status, kind, payload["previous_study"], key))
                elif stage == "scheduled":
                    if not enabled:
                        db.execute("UPDATE bot_research_delivery SET status='local' WHERE study=?", (key,))
                    elif briefing and minute() < briefing["at"]:
                        waiting = True
                    else:
                        batches.setdefault(briefing and briefing["at"], []).append((key, item))
                else:
                    if enabled:
                        from trade_compass_agent.domain import Notification
                        store.append(
                            Notification(channel=f"bot:{bot_id}", title=bot["spec"]["name"],
                                         message=payload["content"], severity="warning" if kind == "risk" else "info"),
                            event_id=f"bot-update:{message_id}", once=True,
                            created_at=datetime.fromisoformat(intent["created"]), expires_at=_expires(item))
                    db.execute("UPDATE bot_research_delivery SET status=? WHERE study=?",
                               ("delivered" if enabled else "local", key))
    for at, entries in batches.items():
        _batch(service, bot_id, original, at, entries)
    return waiting
