"""Read-only session ownership, including from legacy entry points."""
import json
import re
import sqlite3
from pathlib import Path


def bot_sessions(data_dir: Path) -> dict[str, str]:
    database = data_dir / 'scheduler.db'
    if not database.exists():
        return {}
    db = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True) if database.is_absolute() else sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)
    try:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        result = {}
        if 'bots' in tables:
            result.update(db.execute('SELECT main_session_id,id FROM bots'))
        if 'bot_runs' in tables:
            result.update(db.execute('SELECT execution_session_id,bot_id FROM bot_runs'))
        return result
    finally:
        db.close()


def has_bot_record(data_dir: Path, session_id: str) -> bool:
    """Protect detached transcripts without deriving execution authority from a file."""
    match = re.fullmatch(r"bot-(run-)?([0-9a-f]{32})", session_id)
    if not match:
        return False
    path = data_dir / "agent_sessions" / (session_id + ".jsonl")
    if not path.is_file():
        return False
    if path.is_symlink() or match[1]:
        return True
    try:
        with path.open(encoding="utf-8") as file:
            for line in file:
                if line.strip():
                    row = json.loads(line)
                    if (row.get("metadata") or {}).get("bot_id") == match[2]:
                        return True
    except (OSError, ValueError, AttributeError):
        return True
    return False


def protected_sessions(data_dir: Path) -> set[str]:
    result = set(bot_sessions(data_dir))
    for path in (data_dir / "agent_sessions").glob("bot-*.jsonl"):
        if path.stem not in result and has_bot_record(data_dir, path.stem):
            result.add(path.stem)
    return result
