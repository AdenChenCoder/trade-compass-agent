"""Annual SSE notices in the writable data root. Only scheduler owners perform network I/O."""
from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from functools import lru_cache
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
import time
from zoneinfo import ZoneInfo

from trade_compass_agent.concurrency import atomic_write, file_transaction
from trade_compass_agent.data import sse_calendar as sse
from trade_compass_agent.data.network import run_with_timeout

logger = logging.getLogger(__name__)
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_RECHECK = timedelta(hours=6)


def _digest(record: dict) -> str:
    return sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()


def _validate(record: dict, year: int) -> frozenset[date]:
    if (record["year"] != year or not re.fullmatch(r"[0-9a-f]{64}", record["sha256"])
            or not record["source"].startswith(sse.HOST + "/")):
        raise ValueError("invalid SSE calendar")
    published = sse.published(record["source"].removeprefix(sse.HOST), year)
    acquired = datetime.fromisoformat(record["acquired_at"])
    if acquired.tzinfo is None or acquired.astimezone(_SHANGHAI).date() < published:
        raise ValueError("invalid SSE calendar time")
    return sse.holidays(year, record["periods"])


@lru_cache(maxsize=32)
def _load(path: Path, year: int, version: tuple) -> frozenset[date]:
    doc = json.loads(path.read_text(encoding="utf8"))
    if doc["digest"] != _digest(doc["notice"]):
        raise ValueError("calendar changed")
    return _validate(doc["notice"], year)


def cached_holidays(data_dir: Path, year: int) -> frozenset[date] | None:
    path = data_dir / "trading-calendar" / f"{year}.json"
    try:
        stat = path.stat()
        if stat.st_size > 64_000 or not path.is_file():
            raise ValueError("invalid calendar file")
        return _load(path, year, (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError, RecursionError):
        return None


def _cooldown(path: Path, now: datetime) -> bool:
    try:
        due = datetime.fromisoformat(json.loads(path.read_text(encoding="utf8"))["next_check"])
        return now < due <= now + _RECHECK
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return False


def refresh(data_dir: Path, year: int, now: datetime, stopped: Callable[[], bool]) -> None:
    """Serialize publication, including negative lookups, across services and restarts."""
    folder = data_dir / "trading-calendar"
    path = folder / f"{year}.json"
    check = folder / f"{year}.retry.json"
    if cached_holidays(data_dir, year) is not None or _cooldown(check, now):
        return
    deadline = time.monotonic() + 12

    def check_lock():
        if stopped() or time.monotonic() >= deadline:
            raise BlockingIOError("calendar refresh in progress")

    with file_transaction(folder / f"{year}.lock", check=check_lock):
        if stopped() or cached_holidays(data_dir, year) is not None or _cooldown(check, now):
            return
        # A detached read can finish after timeout. It has no access to the writer.
        try:
            notice = run_with_timeout(lambda: sse.fetch(year, now.date()), 12, "SSE calendar",
                                      is_cancelled=stopped)
            if notice is not None:
                record = dict(notice, acquired_at=now.isoformat())
                closed = _validate(record, year)
                if not stopped():
                    atomic_write(path, json.dumps(dict(notice=record, digest=_digest(record)), ensure_ascii=False))
                    logger.info("已核对 %s 年上交所休市安排，工作日休市 %s 天。", year, len(closed))
                return
            cause = "not_published"
        except Exception as exc:
            cause = type(exc).__name__
        if not stopped():
            due = (now + _RECHECK).isoformat()
            atomic_write(check, json.dumps(dict(cause=cause, next_check=due)))
            logger.warning("尚未取得 %s 年上交所休市安排（%s），下次核对 %s。", year, cause, due)
