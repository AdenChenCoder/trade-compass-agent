"""Deferred Reflection — cross-run learning for scheduled jobs.

Flow:
1. After a job runs → store a pending reflection with predictions/outputs
2. Before the next run of the same job → resolve pending reflections
   by comparing predictions against actual market data
3. Inject resolved reflections into the Agent context for the new run
"""

from __future__ import annotations

from contextlib import ExitStack
import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from trade_compass_agent.concurrency import atomic_write, file_transaction

if TYPE_CHECKING:
    from trade_compass_agent.config import AppConfig
    from trade_compass_agent.memory.memory_store import MemoryStore

logger = logging.getLogger(__name__)


@dataclass
class DeferredReflection:
    reason: str
    observations: dict[str, dict[str, Any]] = field(default_factory=dict)
    entry_trade_ids: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class PendingReflection:
    job_id: str
    run_id: str
    run_date: str
    predictions: dict[str, Any] = field(default_factory=dict)
    summary: str = ""
    created_at: str = ""
    deferred: dict[str, Any] = field(default_factory=dict)


@dataclass
class ResolvedReflection:
    job_id: str
    run_id: str
    run_date: str
    predictions: dict[str, Any] = field(default_factory=dict)
    actuals: dict[str, Any] = field(default_factory=dict)
    lesson: str = ""
    resolved_at: str = ""
    resolved_for: str = ""
    historical: bool = False


class JobReflection:
    """Manages pending and resolved reflections for a job.

    Storage: {memory_dir}/reflections/{job_id}/pending.jsonl + resolved.jsonl
    """

    def __init__(self, memory_dir: Path) -> None:
        self.base_dir = memory_dir / "reflections"
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _job_dir(self, job_id: str) -> Path:
        d = self.base_dir / job_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def store_pending(
        self,
        job_id: str,
        run_id: str,
        *,
        predictions: dict[str, Any] | None = None,
        summary: str = "",
        run_date: date | None = None,
    ) -> None:
        d = run_date or date.today()
        pending = PendingReflection(
            job_id=job_id,
            run_id=run_id,
            run_date=d.isoformat(),
            predictions=predictions or {},
            summary=summary,
            created_at=datetime.now().isoformat(),
        )
        path = self._job_dir(job_id) / "pending.jsonl"
        with file_transaction(path.with_suffix(".lock")):
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(asdict(pending), ensure_ascii=False) + "\n")
        logger.debug("Stored pending reflection for %s run %s", job_id, run_id)

    def resolve_pending(
        self,
        job_id: str,
        resolve_fn: ResolveFunction | None = None,
        *,
        mem_store: "MemoryStore | None" = None,
        config: "AppConfig | None" = None,
        as_of: date | None = None,
        historical: bool = False,
    ) -> list[ResolvedReflection]:
        """Resolve all pending reflections for a job.

        The resolver may also return a checkpoint for the next attempt, or None to skip.
        If no resolve_fn, reflections are auto-resolved with empty actuals.
        """
        if historical and as_of is None:
            raise ValueError("A historical reflection requires a cutoff day")
        pending_path = self._job_dir(job_id) / "pending.jsonl"
        with ExitStack() as stack:
            try:
                stack.enter_context(file_transaction(pending_path.with_suffix(".resolve.lock"), blocking=False))
            except BlockingIOError:
                return []  # The other resolver owns this job's pending rows.
            existing = self._resolved_records(job_id)
            if historical:
                pending_path = self._historical_pending_path(job_id, as_of)
                self._stage_historical_pending(job_id, as_of, pending_path, existing)
            return self._resolve_pending(
                pending_path, job_id, resolve_fn, mem_store, config, as_of, historical, existing,
            )

    def _historical_pending_path(self, job_id: str, as_of: date) -> Path:
        return self._job_dir(job_id) / "historical" / f"{as_of.isoformat()}.jsonl"

    def _stage_historical_pending(
        self, job_id: str, as_of: date, path: Path, existing: list[ResolvedReflection],
    ) -> None:
        """Snapshot eligible live predictions without borrowing their checkpoints."""
        cutoff = as_of.isoformat()
        live_path = self._job_dir(job_id) / "pending.jsonl"
        with file_transaction(live_path.with_suffix(".lock")):
            source = live_path.read_text(encoding="utf-8").splitlines() if live_path.exists() else []
        if not source:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with file_transaction(path.with_suffix(".lock")):
            staged = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
            known = {json.loads(line)["run_id"] for line in staged if line.strip()}
            known.update(record.run_id for record in existing if record.resolved_for == cutoff)
            additions = []
            for line in source:
                if not line.strip():
                    continue
                row = json.loads(line)
                if row["run_id"] not in known and row["run_date"] < cutoff:
                    known.add(row["run_id"])
                    row.pop("deferred", None)
                    additions.append(json.dumps(row, ensure_ascii=False))
            if additions:
                from trade_compass_agent.llm.providers import check_execution_active

                check_execution_active()
                atomic_write(path, "".join(line + "\n" for line in [*staged, *additions]))

    def _resolved_records(self, job_id: str) -> list[ResolvedReflection]:
        path = self.base_dir / job_id / "resolved.jsonl"
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        fields = ResolvedReflection.__dataclass_fields__
        records = []
        for line in raw.splitlines():
            try:
                entry = json.loads(line)
                if isinstance(entry, dict):
                    records.append(ResolvedReflection(**{key: value for key, value in entry.items() if key in fields}))
            except (ValueError, TypeError):
                logger.warning("Ignoring incomplete resolved reflection for %s", job_id)
        return records

    @staticmethod
    def _evidence_day(row: ResolvedReflection, zone: ZoneInfo) -> str | None:
        try:
            stamp = datetime.fromisoformat(row.resolved_at)
            saved_day = (stamp.astimezone(zone) if stamp.tzinfo else stamp).date().isoformat()
        except (TypeError, ValueError):
            saved_day = None
        effective = row.resolved_for or saved_day
        if (row.actuals.get("positions") and saved_day and effective != saved_day
                and row.actuals.get("observation_cutoff") != effective):
            # Legacy backdated records did not prove that their position evidence
            # belonged to the report date. Retain the record but don't attest it.
            return None
        return effective

    def resolved_on(self, job_ids: tuple[str, ...], day: date, timezone: str) -> list[ResolvedReflection]:
        """Read durable results belonging to a report day, including earlier attempts."""
        zone = ZoneInfo(timezone)
        records = {}
        for job_id in job_ids:
            for row in self._resolved_records(job_id):
                if self._evidence_day(row, zone) == day.isoformat():
                    records.setdefault((row.job_id, row.run_id), row)
        return list(records.values())

    def _resolve_pending(
        self, pending_path, job_id, resolve_fn, mem_store, config, as_of, historical, existing,
    ) -> list[ResolvedReflection]:
        if not pending_path.is_file():
            return []
        with file_transaction(pending_path.with_suffix(".lock")):
            lines = pending_path.read_text(encoding="utf-8").splitlines() if pending_path.exists() else []
        if not lines:
            return []

        resolved_list: list[ResolvedReflection] = []
        remaining: list[str] = []
        cutoff = as_of.isoformat() if as_of else ""
        committed = {record.run_id for record in existing
                     if (record.resolved_for == cutoff if historical else not record.historical)}
        indexed_lines = []

        _pending_fields = {f.name for f in PendingReflection.__dataclass_fields__.values()}
        for line in lines:
            if not line.strip():
                continue
            raw = json.loads(line)
            filtered = {k: v for k, v in raw.items() if k in _pending_fields}
            pending = PendingReflection(**filtered)
            if pending.run_id in committed:
                indexed_lines.append(line)
                continue

            if resolve_fn:
                result = resolve_fn(pending)
                if result is None:
                    remaining.append(line)
                    continue
                if isinstance(result, DeferredReflection):
                    remaining.append(json.dumps({**raw, "deferred": asdict(result)}, ensure_ascii=False))
                    continue
                actuals, lesson = result
            else:
                actuals, lesson = {}, f"Auto-resolved: {pending.summary}"

            feedback_actuals = actuals
            if not historical and mem_store is not None and config is not None:
                gov = config.memory.governance
                if gov.outcome_advisor_enabled:
                    from trade_compass_agent.ops.outcome_feedback import enrich_actuals_with_outcome_advisor

                    try:
                        from trade_compass_agent.llm.providers import ChatMessage, create_chat_client
                        from trade_compass_agent.llm.usage import llm_usage_context

                        client = create_chat_client(config)

                        def _llm_call(system_prompt: str, user_content: str) -> str:
                            return client.complete([
                                ChatMessage(role="system", content=system_prompt),
                                ChatMessage(role="user", content=user_content),
                            ]).content or ""

                        with llm_usage_context(job_id=pending.job_id, run_id=pending.run_id):
                            feedback_actuals = enrich_actuals_with_outcome_advisor(
                                pending,
                                actuals,
                                lesson,
                                _llm_call,
                                max_candidates=gov.outcome_advisor_max_candidates,
                            )
                    except Exception as exc:
                        logger.debug("Outcome advisor unavailable for %s/%s: %s", pending.job_id, pending.run_id, exc)

            resolved = ResolvedReflection(
                job_id=pending.job_id,
                run_id=pending.run_id,
                run_date=pending.run_date,
                predictions=pending.predictions,
                actuals=feedback_actuals,
                lesson=lesson,
                resolved_at=datetime.now().isoformat(),
                resolved_for=cutoff,
                historical=historical,
            )
            if not historical and mem_store is not None and config is not None:
                from trade_compass_agent.ops.outcome_feedback import apply_outcome_feedback

                apply_outcome_feedback(pending, feedback_actuals, lesson, mem_store, config)
            resolved_list.append(resolved)
            committed.add(pending.run_id)
            indexed_lines.append(line)

        # Write resolved and index to chunks.db for search_memory
        from trade_compass_agent.llm.providers import check_execution_active
        check_execution_active()
        if resolved_list:
            resolved_path = self._job_dir(job_id) / "resolved.jsonl"
            with open(resolved_path, "a", encoding="utf-8") as f:
                for r in resolved_list:
                    f.write(json.dumps(asdict(r), ensure_ascii=False) + "\n")
        if indexed_lines and not self._index_resolved(
                job_id, [*existing, *resolved_list],
        ):
            # Keep a retry marker until the derived index commits. The durable
            # run IDs above prevent replay of resolution and outcome feedback.
            remaining.extend(indexed_lines)

        # Update pending (keep unresolved)
        with file_transaction(pending_path.with_suffix(".lock")):
            # Another task may append while the resolver waits for quotes or review.
            appended = pending_path.read_text(encoding="utf-8").splitlines()[len(lines):]
            atomic_write(pending_path, "".join(line + "\n" for line in [*remaining, *appended]))

        logger.info("Resolved %d reflections for %s (%d still pending)", len(resolved_list), job_id, len(remaining))
        return resolved_list

    def get_context(
        self, job_id: str, *, limit: int = 5, sanitize: bool = True,
        as_of: date | None = None, timezone: str = "Asia/Shanghai",
    ) -> str:
        """Get recent resolved reflections as a text context for Agent injection."""
        records = self._resolved_records(job_id)
        if as_of:
            zone = ZoneInfo(timezone)
            records = [row for row in records if (day := self._evidence_day(row, zone))
                       and day <= as_of.isoformat()]
        if not records:
            return ""

        parts = []
        prefix = "[历史-待验证] " if sanitize else ""
        for row in records[-limit:]:
            entry = f"[{row.run_date}] {prefix}{row.lesson}"
            if row.predictions:
                entry += f" | 预测: {json.dumps(row.predictions, ensure_ascii=False)}"
            if row.actuals:
                entry += f" | 实际: {json.dumps(row.actuals, ensure_ascii=False)}"
            parts.append(entry)

        return "\n".join(parts) + (
            "\n\n[注：历史反思中的「减1/3」「减半仓」「考虑止盈」等表述仅为意图；"
            "止盈禁止仅凭涨幅判断，须 load_skill(contextual-take-profit) 8维评分；"
            "执行前须查 analyze_portfolio.rebalance_hint（止损）或 exit_review（止盈审查）验证可执行股数]"
        )

    def _index_resolved(self, job_id: str, resolved: list[ResolvedReflection]) -> bool:
        """Rebuild the index from committed lessons, without repeating feedback."""
        try:
            from trade_compass_agent.memory.tree.search import MemorySearchIndex

            index = MemorySearchIndex(self.base_dir.parent / "tree" / "chunks.db")
            path = self.base_dir / job_id / "resolved.jsonl"
            contents = [f"[{r.run_date}] {r.lesson}" for r in resolved if r.lesson]
            index.index_chunks(f"reflection-{job_id}", contents, path)
            return True
        except Exception as exc:
            logger.warning("Failed to index reflections for %s: %s", job_id, exc)
            return False

    def pending_count(self, job_id: str) -> int:
        path = self._job_dir(job_id) / "pending.jsonl"
        if not path.exists():
            return 0
        return len(path.read_text(encoding="utf-8").strip().splitlines())

    def pending_reasons(self, job_id: str, *, historical_cutoff: date | None = None) -> dict[str, int]:
        path = (self._historical_pending_path(job_id, historical_cutoff) if historical_cutoff
                else self._job_dir(job_id) / "pending.jsonl")
        reasons: dict[str, int] = {}
        if path.is_file():
            with file_transaction(path.with_suffix(".lock")):
                for line in path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    reason = (json.loads(line).get("deferred") or {}).get("reason", "awaiting_follow_up")
                    reasons[reason] = reasons.get(reason, 0) + 1
        return reasons

    def clear(self, job_id: str) -> None:
        """Clear all reflections for a job (for testing)."""
        d = self._job_dir(job_id)
        for path in [*d.glob("*.jsonl"), *d.glob("historical/*.jsonl")]:
            path.unlink()


ResolveFunction = Any  # Callable[[PendingReflection], tuple[dict, str] | DeferredReflection | None]
