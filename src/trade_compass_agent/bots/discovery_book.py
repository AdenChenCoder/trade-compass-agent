"""One SQLite owner for the Bot's research book and its live workspace.

The scheduler alone creates a book and opens or releases a workspace. Owner
actions use the same transaction and see the latest checkpoint without copying
it into history. On release (including uncertain expiry) the scheduler folds
the remaining checkpoint into the book before dropping the live row.
"""
from contextlib import contextmanager
import json


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS bot_discovery_books(
        bot_id TEXT PRIMARY KEY REFERENCES bots(id),data TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS bot_discovery_progress(
        bot_id TEXT PRIMARY KEY REFERENCES bot_discovery_books(bot_id),
        run_id TEXT NOT NULL, lease TEXT, inputs TEXT NOT NULL, controls TEXT,
        checkpoint TEXT)""")
    # Also invalidate stale authority on writes from an older client. Never
    # discard an unresolved checkpoint when a lease is removed out of band.
    db.execute("""CREATE TRIGGER IF NOT EXISTS bot_discovery_authority
        AFTER UPDATE OF data ON bot_discovery_books
        WHEN EXISTS(SELECT 1 FROM bot_discovery_progress WHERE bot_id=NEW.bot_id)
        BEGIN
          UPDATE bot_discovery_progress SET
            lease=CASE WHEN json_valid(NEW.data) THEN json_extract(NEW.data,'$.lease') END,
            controls=CASE WHEN json_valid(NEW.data) THEN json_extract(NEW.data,'$.followup_controls') END
          WHERE bot_id=NEW.bot_id;
        END""")


def _exists(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()


def exists(db, bot_id):
    return bool(_exists(db, "bot_discovery_books")
                and db.execute("SELECT 1 FROM bot_discovery_books WHERE bot_id=?", (bot_id,)).fetchone())


def _read(db, bot_id):
    if not db.in_transaction:
        db.execute("BEGIN")
    if not _exists(db, "bot_discovery_books"):
        return None, None, None
    row = db.execute("SELECT data FROM bot_discovery_books WHERE bot_id=?", (bot_id,)).fetchone()
    if not row:
        return None, None, None
    state = json.loads(row[0])
    if not isinstance(state, dict) or not {"plan", "events", "docs", "topics"} <= state.keys():
        raise ValueError("incomplete book")
    return row[0], state, _overlay(db, bot_id, state)


def load(db, bot_id):
    return _read(db, bot_id)[1]


def _overlay(db, bot_id, state):
    """An old embedded checkpoint is valid only for a run started by the old writer."""
    if not state.get("native_research"):
        return None
    lease = state["lease"]
    row = _exists(db, "bot_discovery_progress") and db.execute(
        "SELECT run_id,lease,inputs,checkpoint FROM bot_discovery_progress WHERE bot_id=?", (bot_id,)).fetchone()
    if not row:
        if lease and "progress_store" in lease:
            raise ValueError("研究进度缺失。")
        return None
    run_id, authority, inputs, saved = row
    live = json.loads(authority or "null")
    if (not live or not lease or lease.get("run_id") != run_id
            or live != dict(lease, until=live["until"]) or json.loads(inputs) != state["receipts"]):
        raise ValueError("研究进度与执行记录不一致。")
    lease["until"] = live["until"]
    if saved:
        cp = json.loads(saved)
        if cp["run_id"] != run_id or cp["topic"] != lease["key"] or cp["inputs"] != state["receipts"]:
            raise ValueError("研究断点与当前任务不一致。")
        state["native_checkpoint"] = cp
    return run_id


def _encode(state):
    lease = state.get("lease") or {}
    if "progress_store" in lease and (state.get("native_checkpoint") or {}).get("run_id") == lease["run_id"]:
        state = state.copy()
        del state["native_checkpoint"]
    return json.dumps(state, ensure_ascii=False, allow_nan=False)


def update(db, bot_id, state, *, original=None):
    """An owner action can change only an existing book, inside its original transaction."""
    if not db.in_transaction:
        raise RuntimeError("research update requires a transaction")
    data = _encode(state)
    if data != original and not db.execute(
            "UPDATE bot_discovery_books SET data=? WHERE bot_id=?", (data, bot_id)).rowcount:
        raise ValueError("missing discovery book")


@contextmanager
def transition(db, bot_id):
    """Apply a scheduler transition within the same transaction as the Bot job."""
    if not db.in_transaction:
        raise RuntimeError("research transition requires a transaction")
    raw, state, live = _read(db, bot_id)
    if state is None:
        state = {}
        yield state
        db.execute("INSERT INTO bot_discovery_books(bot_id,data) VALUES(?,?)", (bot_id, _encode(state)))
        return
    prior = state.get("lease") or {}
    started = prior.get("run_id") if prior.get("started") else None
    initial = _encode(state) if live else raw
    yield state
    lease = state.get("lease") or {}
    running = lease.get("run_id") if state.get("native_research") and lease.get("started") else None
    if live and live != running:
        db.execute("DELETE FROM bot_discovery_progress WHERE bot_id=? AND run_id=?", (bot_id, live))
    opening = running and running != started
    if opening:
        lease["progress_store"] = 1
    update(db, bot_id, state, original=initial)
    if opening:
        db.execute("""INSERT INTO bot_discovery_progress(bot_id,run_id,lease,inputs,controls)
            VALUES(?,?,?,?,?)""", (bot_id, running, json.dumps(lease), json.dumps(state["receipts"]),
                                    json.dumps(state.get("followup_controls", {}))))


def controls(db, bot_id):
    row = db.execute("SELECT controls FROM bot_discovery_progress WHERE bot_id=?", (bot_id,)).fetchone()
    if not row:
        row = db.execute("SELECT json_extract(data,'$.followup_controls') FROM bot_discovery_books "
                         "WHERE bot_id=? AND json_type(data,'$.lease.progress_store') IS NULL", (bot_id,)).fetchone()
    if not row:
        raise ValueError("研究进度缺失。")
    return json.loads(row[0] or "{}")


def lease_for(db, bot_id, run_id):
    row = db.execute("SELECT run_id,lease FROM bot_discovery_progress WHERE bot_id=?", (bot_id,)).fetchone()
    if row:
        return json.loads(row[1] or "null") if row[0] == run_id else None
    # Unstarted reservations and pre-upgrade runs have no live row.
    row = db.execute("SELECT json_extract(data,'$.lease') FROM bot_discovery_books WHERE bot_id=?", (bot_id,)).fetchone()
    lease = json.loads(row[0]) if row and row[0] else None
    return lease if lease and "progress_store" not in lease else None


def renew(db, bot_id, run_id, until):
    if not db.execute("UPDATE bot_discovery_progress SET lease=json_set(lease,'$.until',?) "
                      "WHERE bot_id=? AND run_id=?", (until, bot_id, run_id)).rowcount:
        if not db.execute("UPDATE bot_discovery_books SET data=json_set(data,'$.lease.until',?) "
                          "WHERE bot_id=? AND json_extract(data,'$.lease.run_id')=? "
                          "AND json_type(data,'$.lease.progress_store') IS NULL", (until, bot_id, run_id)).rowcount:
            raise RuntimeError("research lease ended")


def save_checkpoint(db, bot_id, run_id, checkpoint):
    row = db.execute("SELECT lease,inputs FROM bot_discovery_progress WHERE bot_id=? AND run_id=?",
                     (bot_id, run_id)).fetchone()
    lease = json.loads(row[0]) if row and row[0] else None
    if not lease or lease["run_id"] != run_id or not lease["started"]:
        raise RuntimeError("research lease ended")
    checkpoint.update(run_id=run_id, topic=lease["key"], inputs=json.loads(row[1]),
                      followup_epoch=lease.get("followup_epoch", 0))
    db.execute("UPDATE bot_discovery_progress SET checkpoint=? WHERE bot_id=? AND run_id=?",
               (json.dumps(checkpoint, ensure_ascii=False), bot_id, run_id))
