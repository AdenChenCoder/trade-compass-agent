"""Repair interrupted writes to append-only JSONL logs."""

import json
import logging
from pathlib import Path
import tempfile

from trade_compass_agent.concurrency import file_transaction

logger = logging.getLogger(__name__)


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


def read_append_log(path: Path, *, skip_invalid: bool = False, repair_tail: bool = True) -> list[dict]:
    with file_transaction(path.with_suffix(".append.lock")):
        if repair_tail:
            repair_append_log_tail(path)
        if not path.exists():
            return []
        records = []
        with path.open("rb") as log:
            for line_number, line in enumerate(log, 1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line.decode("utf-8"))
                    if not isinstance(record, dict):
                        raise ValueError("JSONL record must be an object")
                except ValueError:
                    if not skip_invalid:
                        raise
                    logger.warning("Invalid record retained in %s at line %d", path.name, line_number)
                else:
                    records.append(record)
        return records


def append_log_record(path: Path, serialized: str) -> None:
    with file_transaction(path.with_suffix(".append.lock")):
        repair_append_log_tail(path)
        with path.open("a", encoding="utf-8") as log:
            log.write(serialized + "\n")
