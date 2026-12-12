"""One explicit, tool-free model check during an active cooldown."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import time

from trade_compass_agent.bots.store import BotError, now
from trade_compass_agent.llm.providers import ChatMessage, LLMExecutionCancelled, create_chat_client, llm_reasoning_mode, llm_request_deadline
from trade_compass_agent.llm.usage import llm_usage_context
from trade_compass_agent.runtime.exceptions import ModelRateLimited

PROBE_SECONDS = 30


def _state(row, stamp):
    if row is None:
        return None
    if row["state"] == "running" and row["lease_until"] <= stamp:
        return "interrupted"
    return row["state"]


def status(db, scope, stamp):
    row = db.execute("SELECT state,lease_until FROM bot_model_probes WHERE scope=?", (scope,)).fetchone()
    return _state(row, stamp)


def queue(service, db, bot, config, request_id):
    if bot["lifecycle"] != "active":
        raise BotError("bot_unavailable", "请先恢复这位 Bot")
    stamp = now()
    if not service._model_limited_until(db, config, stamp):
        return {"state": "idle"}
    scope = service._model_scope(config)
    state = status(db, scope, stamp)
    if state in {"queued", "running"}:
        return {"state": state}
    db.execute(
        "INSERT OR REPLACE INTO bot_model_probes(scope,id,bot_id,state) VALUES(?,?,?,'queued')",
        (scope, request_id, bot["id"]),
    )
    return {"state": "queued"}


def invalidate(db, scope, *, continuing):
    if not continuing:
        db.execute("DELETE FROM bot_model_probes WHERE scope=? AND state!='running'", (scope,))
    db.execute("UPDATE bot_model_probes SET invalidated=1 WHERE scope=? AND state='running'", (scope,))


def stop_for_bot(db, bot_id):
    db.execute("UPDATE bot_model_probes SET state='interrupted' WHERE bot_id=? AND state='queued'", (bot_id,))
    db.execute("UPDATE bot_model_probes SET invalidated=1 WHERE bot_id=? AND state='running'", (bot_id,))


def claim(service, config):
    stamp = now()
    scope = service._model_scope(config)
    with service.connect(write=True) as db:
        if not service._model_limited_until(db, config, stamp):
            return None
        row = db.execute(
            "SELECT p.*,b.lifecycle FROM bot_model_probes p JOIN bots b ON b.id=p.bot_id WHERE p.scope=? AND p.state='queued'",
            (scope,),
        ).fetchone()
        if not row:
            return None
        if row["lifecycle"] != "active":
            stop_for_bot(db, row["bot_id"])
            return None
        lease = (datetime.fromisoformat(stamp) + timedelta(seconds=PROBE_SECONDS + 5)).isoformat()
        db.execute("UPDATE bot_model_probes SET state='running',lease_until=? WHERE scope=?", (lease, scope))
        return dict(row)


def _valid(db, probe, stamp):
    return db.execute(
        "SELECT c.limited_until FROM bot_model_probes p JOIN bot_model_cooldowns c ON c.scope=p.scope "
        "JOIN bots b ON b.id=p.bot_id WHERE p.scope=? AND p.id=? AND p.state='running' "
        "AND p.invalidated=0 AND p.lease_until>? AND c.limited_until>? AND b.lifecycle='active'",
        (probe["scope"], probe["id"], stamp, stamp),
    ).fetchone()


def finish(service, probe, result, until=None):
    stamp = now()
    with service.connect(write=True) as db:
        current = _valid(db, probe, stamp)
        if not current:
            result = "interrupted"
        elif result == "recovered":
            db.execute("DELETE FROM bot_model_cooldowns WHERE scope=?", (probe["scope"],))
        elif until:
            db.execute("UPDATE bot_model_cooldowns SET limited_until=? WHERE scope=?",
                       (max(current["limited_until"], until), probe["scope"]))
        db.execute(
            "UPDATE bot_model_probes SET state=? WHERE scope=? AND id=? AND state='running'",
            (result, probe["scope"], probe["id"]),
        )


def run(service, config, probe, stopped):
    config = config.for_bot()
    llm = replace(config.llm, timeout=PROBE_SECONDS, agent_timeout=PROBE_SECONDS, max_retries=0)
    config = replace(config, llm=llm)
    deadline = time.monotonic() + PROBE_SECONDS
    next_check = 0.0
    invalid = False

    def cancelled():
        nonlocal next_check, invalid
        at = time.monotonic()
        if stopped() or invalid or at >= deadline:
            return True
        if at >= next_check:
            with service.connect() as db:
                invalid = not _valid(db, probe, now())
            next_check = at + 0.25
        return invalid

    result, until = "failed", None
    try:
        with llm_request_deadline(deadline, is_cancelled=cancelled), llm_reasoning_mode(max_tokens=512), llm_usage_context(
            job_id=f"bot:{probe['bot_id']}", run_id=probe["id"],
        ):
            if not cancelled():
                response = create_chat_client(config).stream_complete(
                    [ChatMessage(role="user", content="只需回答 OK。")], is_cancelled=cancelled,
                )
                if response.content and response.content.strip() and not response.tool_calls and not response.incomplete_reason:
                    result = "recovered"
    except ModelRateLimited as exc:
        if (exc.provider == llm.provider and (llm.provider == "codex" or exc.model == llm.model)
                and exc.until > datetime.now(timezone.utc)):
            result, until = "limited", exc.until.astimezone(timezone.utc).isoformat()
    except (Exception, LLMExecutionCancelled):
        # Transport diagnostics stay in the usage audit. No provider text reaches the Bot conversation.
        pass
    if cancelled():
        result, until = "interrupted", None
    finish(service, probe, result, until)
