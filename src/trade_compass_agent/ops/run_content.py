"""Helpers for extracting user-facing content from scheduler/workflow runs."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any


def read_morning_plan(data_dir: Path, as_of: str, *, cutoff: datetime | None = None) -> dict[str, Any]:
    """Read the latest exact-day plan with its original status and full caveats."""
    day = date.fromisoformat(as_of).isoformat()
    artifact = data_dir / "workflows" / "morning_plan" / f"{day}.jsonl"
    context = {"as_of": day, "source": str(artifact), "status": "missing", "analysis": None}
    try:
        lines = artifact.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return context
    except (OSError, UnicodeError):
        return {**context, "status": "unavailable", "reason": "晨间计划文件无法读取"}
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            # An interrupted append must not silently revive an older plan.
            return {**context, "status": "unavailable", "reason": "最新计划记录不完整"}
        if not isinstance(row, dict) or row.get("workflow_id") != "morning_plan" or row.get("as_of") != day:
            continue
        if cutoff is not None:
            try:
                stamp = datetime.fromisoformat(row["created_at"])
                if stamp.tzinfo is None:
                    return {**context, "status": "unavailable", "reason": "原晨间计划生成时间未能核实"}
                if stamp > cutoff:
                    continue
            except (KeyError, TypeError, ValueError):
                return {**context, "status": "unavailable", "reason": "原晨间计划生成时间未能核实"}
        analysis = None if row.get("primary_output_failed") else _extract_analysis(row)
        data = row.get("data") if isinstance(row.get("data"), dict) else {}
        warnings = list(dict.fromkeys([*row.get("warnings", []), *data.get("warnings", [])]))
        return {**context, "run_id": row.get("run_id"), "created_at": row.get("created_at"),
                "status": "failed" if not analysis else "degraded" if row.get("degraded") or data.get("degraded") else "completed",
                "analysis": analysis, "warnings": warnings, "error": row.get("error") or data.get("error"),
                **({"short_stock_candidates": data["short_stock_candidates"]}
                   if analysis and isinstance(data.get("short_stock_candidates"), dict) else {})}
    return context


def read_short_stock_reviews(data_dir: Path, day: date) -> dict:
    """Summarize run-owned candidate observations without inventing legacy coverage."""
    from collections import Counter
    from trade_compass_agent.ops.stock_review_store import load_review, merge_reviews, review_directory

    path = data_dir / "workflows" / "autonomous_trading" / f"{day.isoformat()}.jsonl"
    read_status = "available"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines, read_status = [], "missing"
    except (OSError, UnicodeError):
        lines, read_status = [], "unavailable"

    outcomes: Counter = Counter()
    rounds = {}
    reviews = {}
    unreadable = 0

    for line in lines:
        if not line.strip():
            continue
        try:
            run = json.loads(line)
        except ValueError:
            unreadable += 1
            continue
        if (not isinstance(run, dict) or run.get("as_of") != day.isoformat()
                or run.get("workflow_id") != "autonomous_trading" or not isinstance(run.get("run_id"), str)):
            continue
        data = run.get("data")
        review = data.get("short_stock_review") if isinstance(data, dict) else None
        entry = {"run_id": run["run_id"], "created_at": run.get("created_at")}
        if isinstance(review, dict):
            reviews[run["run_id"]] = review
        else:
            entry["discovery_status"] = "unrecorded"
        rounds[run["run_id"]] = entry
    try:
        journals = sorted(review_directory(data_dir, day).glob("*.json"))
    except OSError:
        journals, unreadable = [], unreadable + 1
    for journal in journals:
        try:
            review = load_review(data_dir, journal)
        except (OSError, ValueError):
            unreadable += 1
            continue
        rounds.setdefault(journal.stem, {"run_id": journal.stem, "created_at": review.get("observed_at")})
        reviews[journal.stem] = merge_reviews(reviews.get(journal.stem), review)
    if not rounds and not unreadable and read_status != "available":
        return {"status": read_status, "rounds": []}
    for run_id, entry in rounds.items():
        if review := reviews.get(run_id):
            keys = ("symbol", "source", "evidence_status", "outcome", "reason", "gaps", "trade_id",
                    "decision", "execution", "decision_source", "decision_excerpt", "decision_basis")
            entry.update(
                discovery_status=review.get("discovery_status"), observed_at=review.get("observed_at"),
                candidates=[{k: row[k] for k in keys if k in row}
                            for row in review.get("candidates", []) if isinstance(row, dict)],
            )
        outcomes.update(row.get("outcome", "unknown") for row in entry.get("candidates", []))
    return {"status": "partial" if unreadable or read_status == "unavailable" else "available",
            "unreadable_rows": unreadable,
            "round_count": len(rounds), "outcome_counts": dict(outcomes), "rounds": list(rounds.values())}


def extract_analysis_from_workflow_output(output: Any) -> str | None:
    """Return the primary human analysis text from a workflow output payload."""
    return _extract_analysis(output)


def extract_analysis_from_step_data(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return _extract_analysis(data)


def extract_analysis_from_artifact(path: str | None, *, run_id: str | None = None) -> str | None:
    if not path:
        return None
    artifact = Path(path)
    if not artifact.is_file():
        return None
    try:
        lines = artifact.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        if run_id and str(payload.get("run_id", "")) != run_id:
            continue
        analysis = _extract_analysis(payload)
        if analysis:
            return analysis
    return None


def workflow_run_message(workflow_id: str, output: dict[str, Any], analysis: str | None) -> str:
    headline = _first_markdown_heading(analysis)
    if headline:
        return f"{workflow_id}: {headline}"
    primary_step_id = output.get("primary_step_id")
    error = output.get("error")
    if isinstance(error, str) and error.strip():
        if output.get("degraded_steps"):
            return f"{workflow_id}: failed/degraded - {error.strip()[:160]}"
        step = f"{primary_step_id} " if isinstance(primary_step_id, str) and primary_step_id else ""
        return f"{workflow_id}: {step}failed/degraded - {error.strip()[:160]}"
    if output.get("degraded"):
        step = f"{primary_step_id} " if isinstance(primary_step_id, str) and primary_step_id else ""
        return f"{workflow_id}: {step}degraded"
    message = output.get("message")
    if isinstance(message, str) and message.strip():
        return f"{workflow_id}: {message.strip()}"
    return f"{workflow_id}: workflow completed"


def _extract_analysis(value: Any) -> str | None:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            text = value.strip()
            return text if len(text) > 50 else None
        return _extract_analysis(parsed)

    if not isinstance(value, dict):
        return None

    data = value.get("data")
    if isinstance(data, dict):
        analysis = _text_field(data)
        if analysis:
            return analysis

    analysis = _text_field(value)
    if analysis:
        return analysis

    output = value.get("output")
    if output is not None:
        return _extract_analysis(output)

    return None


def _text_field(value: dict[str, Any]) -> str | None:
    verification = value.get("verification")
    has_verified_terminal = (isinstance(verification, dict) and verification.get("schema_version") == 1
        and verification.get("status") in {"complete", "not_reviewed", "incomplete"}
        and verification.get("execution") in {"completed", "incomplete", "unknown", "failed"}
        and isinstance(verification.get("execution_records"), list) and bool(verification["execution_records"]))
    if value.get("error") and not (has_verified_terminal or (value.get("degraded_steps") and value.get("primary_output_failed") is False)):
        return None
    for key in ("analysis", "text", "content"):
        text = value.get(key)
        if isinstance(text, str) and text.strip() and (key == "analysis" or len(text.strip()) > 50):
            return text.strip()
    return None


def _first_markdown_heading(text: str | None) -> str | None:
    if not text:
        return None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if set(line) <= {"-"}:
            continue
        if line.startswith("#"):
            line = line.lstrip("#").strip()
        return line[:120]
    return None
