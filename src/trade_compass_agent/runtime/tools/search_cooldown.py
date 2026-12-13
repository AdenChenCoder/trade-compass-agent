"""Observe HTTP rate limits before provider SDKs discard their status."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import math
from pathlib import Path
import time

from trade_compass_agent.concurrency import atomic_write, file_transaction
from trade_compass_agent.llm.providers import check_execution_active


class SearchRateLimited(Exception):
    def __init__(self, retry_at, *, request_skipped=False):
        super().__init__("search provider rate limited")
        self.retry_at = retry_at
        self.request_skipped = request_skipped


def _retry_deadline(value):
    now = time.time()
    try:
        delay = float(value)
        if math.isfinite(delay) and delay >= 0:
            return now + max(1, delay)
    except (ValueError, TypeError):
        try:
            return max(now + 1, parsedate_to_datetime(value).timestamp())
        except (ValueError, TypeError, OverflowError, AttributeError):
            pass
    return now + 60


class SearchCooldown:
    def __init__(self, data_dir: Path | None, source: str):
        self.path = data_dir / "search_cooldowns" / f"{source}.json" if data_dir else None
        self.retry_at = 0.0
        self.received_rate_limit = False

    def active_until(self):
        if self.path is not None:
            try:
                self.retry_at = max(self.retry_at, float(json.loads(self.path.read_text())["retry_at"]))
            except FileNotFoundError:
                pass
        return self.retry_at if self.retry_at > time.time() else None

    def request(self, send, *, deadline):
        def check():
            check_execution_active()
            if time.monotonic() >= deadline:
                raise TimeoutError("search time budget exhausted")

        check()
        if self.path is None:
            return self._request(send)
        with file_transaction(self.path.with_suffix(".lock"), check=check):
            check()
            return self._request(send)

    def _request(self, send):
        if retry_at := self.active_until():
            raise SearchRateLimited(retry_at, request_skipped=True)
        response = send()
        if response.status_code == 429:
            # DDGS wraps the underlying primp response without exposing headers.
            headers = getattr(getattr(response, "_resp", response), "headers", {})
            raise SearchRateLimited(self.record(headers.get("Retry-After") or headers.get("retry-after")))
        return response

    def record(self, retry_after):
        self.received_rate_limit = True
        self.retry_at = _retry_deadline(retry_after)
        if self.path is not None:
            atomic_write(self.path, json.dumps({"retry_at": self.retry_at}))
        return self.retry_at


def cooldown_status(source, retry_at, *, request_skipped=False):
    return {"provider": source, "code": "rate_limited", "http_status": 429, "request_skipped": request_skipped,
            "retry_at": datetime.fromtimestamp(retry_at, timezone.utc).isoformat()}
