"""Trading calendar — determine if today is a trading day.

Uses the published Shanghai Stock Exchange holiday schedules for covered years.
Readers use the packaged or locally verified year without making network requests.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from functools import lru_cache
import logging
from pathlib import Path
import time
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

# https://www.sse.com.cn/disclosure/dealinstruc/closed/c/c_20241223_10767110.shtml
_KNOWN_HOLIDAYS_2025 = {
    date(2025, 1, 1),  # 元旦
    date(2025, 1, 28), date(2025, 1, 29), date(2025, 1, 30), date(2025, 1, 31),  # 春节
    date(2025, 2, 1), date(2025, 2, 2), date(2025, 2, 3), date(2025, 2, 4),
    date(2025, 4, 4), date(2025, 4, 5), date(2025, 4, 6),  # 清明
    date(2025, 5, 1), date(2025, 5, 2), date(2025, 5, 3), date(2025, 5, 4), date(2025, 5, 5),  # 劳动节
    date(2025, 5, 31), date(2025, 6, 1), date(2025, 6, 2),  # 端午
    date(2025, 10, 1), date(2025, 10, 2), date(2025, 10, 3), date(2025, 10, 4),  # 国庆
    date(2025, 10, 5), date(2025, 10, 6), date(2025, 10, 7), date(2025, 10, 8),
}

# https://www.sse.com.cn/disclosure/dealinstruc/closed/
_KNOWN_HOLIDAYS_2026 = {
    date(2026, 1, 1), date(2026, 1, 2),  # 元旦
    date(2026, 2, 16), date(2026, 2, 17), date(2026, 2, 18), date(2026, 2, 19),  # 春节
    date(2026, 2, 20), date(2026, 2, 23),
    date(2026, 4, 6),  # 清明
    date(2026, 5, 1), date(2026, 5, 4), date(2026, 5, 5),  # 劳动节
    date(2026, 6, 19), date(2026, 6, 20), date(2026, 6, 21),  # 端午
    date(2026, 9, 25),  # 中秋
    date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 5), date(2026, 10, 6), date(2026, 10, 7),  # 国庆
}

# https://www.sse.com.cn/disclosure/announcement/general/c/c_20261223_10841920.shtml
_KNOWN_HOLIDAYS_2027 = {
    date(2027, 1, 1),
    date(2027, 2, 5), date(2027, 2, 8), date(2027, 2, 9), date(2027, 2, 10), date(2027, 2, 11), date(2027, 2, 12),
    date(2027, 4, 5),
    date(2027, 5, 3), date(2027, 5, 4), date(2027, 5, 5),
    date(2027, 6, 9), date(2027, 9, 15),
    date(2027, 10, 1), date(2027, 10, 4), date(2027, 10, 5), date(2027, 10, 6), date(2027, 10, 7),
}

_PUBLISHED_HOLIDAYS = {2025: _KNOWN_HOLIDAYS_2025, 2026: _KNOWN_HOLIDAYS_2026, 2027: _KNOWN_HOLIDAYS_2027}
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_root: ContextVar[Path | None] = ContextVar("calendar_data_dir", default=None)


@contextmanager
def calendar_root(data_dir: Path):
    """A scheduler using an explicit config must not read another installation's calendar."""
    token = _root.set(data_dir)
    try:
        yield
    finally:
        _root.reset(token)


def _official(year: int, data_dir: Path | None = None):
    if year in _PUBLISHED_HOLIDAYS:
        return _PUBLISHED_HOLIDAYS[year]
    if year < 2025:
        return None
    from trade_compass_agent.config import load_app_config
    from trade_compass_agent.ops.calendar_sync import cached_holidays

    return cached_holidays(data_dir or _root.get() or load_app_config().data_dir, year)


def _warning(year: int) -> str:
    return f"{year} 年休市安排尚未核实，暂按周一至周五安排交易日任务，节假日可能误执行。"


@lru_cache(maxsize=32)
def _warn_once(year: int):
    logger.warning("%s", _warning(year))


def _years(today: date) -> range:
    return range(today.year, today.year + (2 if today.month == 12 else 1))


def status(data_dir: Path, today: date | None = None) -> dict:
    """Report effective coverage without starting a refresh or writing any state."""
    today = today or datetime.now(_SHANGHAI).date()
    coverage = {}
    for year in _years(today):
        if _official(year, data_dir) is not None:
            source = "builtin" if year in _PUBLISHED_HOLIDAYS else "sse"
        else:
            try:
                # A partial library year must not hide a fallback at either boundary.
                for edge, step in ((date(year, 1, 1), 1), (date(year, 12, 31), -1)):
                    while edge.weekday() >= 5:
                        edge += timedelta(days=step)
                    _check_exchange_calendars(edge)
                source = "exchange_calendars"
            except Exception:
                source = "weekdays"
        coverage[str(year)] = source
    return dict(coverage=coverage, warnings=[_warning(int(y)) for y, s in coverage.items() if s == "weekdays"])


def is_trading_day(d: date | None = None) -> bool:
    """Check whether a given date is an A-share trading day."""
    if d is None:
        d = datetime.now(_SHANGHAI).date()
    if d.weekday() >= 5:
        return False
    days = _official(d.year)
    if days is not None:
        return d not in days
    try:
        return _check_exchange_calendars(d)
    except Exception:
        _warn_once(d.year)
        return True


def next_trading_day(d: date | None = None) -> date:
    """Find the next trading day after the given date."""
    if d is None:
        d = datetime.now(_SHANGHAI).date()
    candidate = d + timedelta(days=1)
    for _ in range(30):
        if is_trading_day(candidate):
            return candidate
        candidate += timedelta(days=1)
    return candidate


def prev_trading_day(d: date | None = None) -> date:
    """Find the previous trading day before the given date."""
    if d is None:
        d = datetime.now(_SHANGHAI).date()
    candidate = d - timedelta(days=1)
    for _ in range(30):
        if is_trading_day(candidate):
            return candidate
        candidate -= timedelta(days=1)
    return candidate


def _check_exchange_calendars(d: date) -> bool:
    """Use exchange_calendars package for accurate SSE calendar."""
    import exchange_calendars as xcals
    cal = xcals.get_calendar("XSHG")
    import pandas as pd
    ts = pd.Timestamp(d)
    return cal.is_session(ts)


class CalendarSync:
    """Poll from an existing background loop, outside observation and job transactions."""

    def __init__(self, data_dir: Path, stopped: Callable[[], bool]):
        self.data_dir = data_dir
        self.stopped = stopped
        self._day: date | None = None
        self._check_at = 0.0

    def poll(self) -> None:
        now = datetime.now(_SHANGHAI)
        if self._day == now.date() and time.monotonic() < self._check_at:
            return
        self._day = now.date()
        self._check_at = time.monotonic() + 3600
        for year in _years(now.date()):
            if year in _PUBLISHED_HOLIDAYS or self.stopped():
                continue
            try:
                from trade_compass_agent.ops.calendar_sync import refresh
                refresh(self.data_dir, year, now, self.stopped)
            except BlockingIOError:
                # Another maintenance owner is already fetching the same public data.
                continue
            except Exception as exc:
                # A calendar failure must never disable ordinary scheduled work.
                logger.warning("无法维护 %s 年上交所休市安排（%s）。", year, type(exc).__name__)
        if not self.stopped():
            for key, source in status(self.data_dir, now.date())["coverage"].items():
                if source == "weekdays":
                    _warn_once(int(key))
