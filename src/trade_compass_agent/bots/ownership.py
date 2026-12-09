"""Read-only session ownership, including from legacy entry points."""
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
