"""Repair interrupted writes to append-only JSONL logs."""

import json
from pathlib import Path
import tempfile

from trade_compass_agent.concurrency import file_transaction


def repair_append_log_tail(path: Path) -> None:
    """Preserve and remove a torn final record while holding the store's write lock."""
    try:
        with path.open("rb") as log:
            if not log.seek(0, 2):
                return
            log.seek(-1, 2)
            if log.read(1) == b"\n":
                return
            log.seek(0)
            content = log.read()
    except FileNotFoundError:
        return

    start = content.rfind(b"\n") + 1
    tail = content[start:]
    try:
        json.loads(tail.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        if tail.strip():
            recovery = path.parent / "recovery"
            recovery.mkdir(mode=0o700, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=recovery, prefix=f"{path.name}.partial-", delete=False,
            ) as fragment:
                fragment.write(tail)
        with path.open("r+b") as log:
            log.truncate(start)
    else:
        with path.open("ab") as log:
            log.write(b"\n")


def read_append_log(path: Path) -> list[dict]:
    with file_transaction(path.with_suffix(".append.lock")):
        repair_append_log_tail(path)
        if not path.exists():
            return []
        with path.open(encoding="utf-8") as log:
            return [json.loads(line) for line in log if line.strip()]


def append_log_record(path: Path, serialized: str) -> None:
    with file_transaction(path.with_suffix(".append.lock")):
        repair_append_log_tail(path)
        with path.open("a", encoding="utf-8") as log:
            log.write(serialized + "\n")
