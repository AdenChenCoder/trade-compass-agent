"""Replay the reporting step with the original run's evidence and link the result."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import tempfile
from uuid import uuid4
from zoneinfo import ZoneInfo

from trade_compass_agent.concurrency import atomic_write, file_transaction
from trade_compass_agent.config import AppConfig
from trade_compass_agent.ops.job_definition import StepContext, StepExecutionError, StepOutput
from trade_compass_agent.ops.run_content import read_morning_plan
from trade_compass_agent.runtime.review_period import TOOL, ReviewPeriod, ReviewReplay

_REVIEW_JOBS = {"eod_review": "eod_review", "weekly": "weekend_review"}


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _record_path(root: Path, run_id: str) -> Path:
    if not re.fullmatch(r"[\da-fA-F-]{36}", run_id):
        raise ValueError("无效的复盘运行编号。")
    return root / "review_corrections" / f"{run_id}.json"


def _original(root: Path, run_id: str) -> tuple[dict, str, dict]:
    database = (root / "scheduler.db").resolve().as_uri()
    try:
        with sqlite3.connect(database + "?mode=ro", uri=True) as connection:
            run = connection.execute("SELECT job_id, status, artifact FROM job_runs WHERE id=?", (run_id,)).fetchone()
    except sqlite3.Error as exc:
        raise ValueError("复盘运行记录暂时无法读取。") from exc
    if not run or run[0] not in _REVIEW_JOBS or run[1] not in {"completed", "degraded"} or not run[2]:
        raise ValueError("没有找到已发布的盘后复盘或周报。")
    workflow = _REVIEW_JOBS[run[0]]
    # The job stores an absolute artifact path. Resolve its expected relative
    # identity from the configured root, also after user state is restored.
    expected_dir = root / "workflows" / workflow
    artifact = expected_dir / Path(run[2]).name
    try:
        for raw in reversed(artifact.read_text(encoding="utf-8").splitlines()):
            if not raw.strip():
                continue
            row = json.loads(raw)
            if row.get("run_id") == run_id and row.get("workflow_id") == workflow:
                break
        else:
            raise ValueError("原复盘报告缺失。")
        original = row["data"]["analysis"]
        verification = row["data"]["verification"]
        identifier = verification["artifact_id"]
        if not re.fullmatch(r"[\da-f]{32}", identifier):
            raise ValueError("原复盘报告编号无效。")
        saved = (root / "report_artifacts" / f"{identifier}.json").read_bytes()
        output = json.loads(saved)
        if (verification["artifact_sha256"] != _digest(saved) or output["run_id"] != run_id
                or output["published_text"] != original or output["report_context"]["reference_date"] != row["as_of"]):
            raise ValueError("原复盘报告与保存的回执无法对应。")
    except (OSError, AttributeError, KeyError, TypeError) as exc:
        raise ValueError("原复盘报告或回执暂时无法读取。") from exc
    return row, original, output


def _local_stamp(value: str, zone: ZoneInfo) -> datetime:
    stamp = datetime.fromisoformat(value)
    return stamp.astimezone(zone) if stamp.tzinfo else stamp.replace(tzinfo=zone)


def _check_legacy_ledger(prior: dict, period: ReviewPeriod) -> None:
    try:
        recent = {trade["trade_id"]: trade for trade in prior["recent_trades"]}
        closed = prior["recent_closed_trades"]
        zone = ZoneInfo(period.evidence["timezone"])

        def local_day(value: str) -> str:
            return _local_stamp(value, zone).date().isoformat()

        current = period.evidence["current"]
        current_ids = {trade["id"] for trade in current["trades"]}
        known_ids = {identity for identity, trade in recent.items()
                     if current["from_date"] <= local_day(trade["timestamp"]) <= current["through_date"]}
        if not known_ids <= current_ids:
            raise ValueError("原始回执有当期成交未能在账本找到。")
        covers_period = prior.get("trade_history_truncated") is False or any(
            local_day(trade["timestamp"]) < current["from_date"] for trade in recent.values()
        )
        if covers_period and known_ids != current_ids:
            raise ValueError("原始回执与账本的当期成交范围不一致。")
        for trade in current["trades"]:
            saved = recent.get(trade["id"])
            if saved and (any(saved[key] != trade[key] for key in ("symbol", "account", "side", "quantity", "price"))
                          or local_day(saved["timestamp"]) != local_day(trade["timestamp"])):
                raise ValueError("原始回执与账本的成交明细不一致。")
        closed_by_lot = {(lot.get("entry_trade_id"), lot.get("exit_trade_id")): lot for lot in closed}
        for lot in current["settlements"]:
            saved = closed_by_lot.get((lot["buy_id"], lot["sell_id"]))
            if saved and (saved.get("pnl") != lot["pnl_after_fees"] or saved.get("fees") != lot["fees"]):
                raise ValueError("重新计算的扣费后结算与原始回执不一致。")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("原始成交回执不足以核对重跑账本。") from exc


def _receipts(output: dict) -> dict[str, list]:
    result = {}
    for receipt in output["receipts"]:
        raw = receipt["result"]
        if receipt["sha256"] != _digest(raw.encode()):
            raise ValueError("原报告的回执校验失败。")
        try:
            item = json.loads(raw)
        except ValueError:
            item = raw
        result.setdefault(receipt["tool"], []).append(item)
    return result


def _reader_facts(weekly: bool, receipts: dict, candidates: dict) -> list[str]:
    if not weekly:
        if candidates.get("status") != "available":
            return []
        counts = candidates["outcome_counts"]
        return [f"原期保存 **{candidates['round_count']} 轮**候选评估记录。"
                f"其中入场条件不满足 {counts.get('conditions_not_met', 0)} 条，"
                f"证据不足 {counts.get('data_unavailable', 0)} 条，"
                f"尚无入场判断 {counts.get('decision_unrecorded', 0)} 条。"]
    facts = []
    for pulse in receipts.get("get_market_pulse", []):
        if not isinstance(pulse, dict):
            continue
        indices = [f"{item['date']} {item['name']} {item['change_pct']:+.2f}%"
                   for item in pulse.get("indices", [])
                   if item.get("date") and item.get("name") and isinstance(item.get("change_pct"), (int, float))]
        if indices:
            facts.append("原期指数行情：" + "，".join(indices) + "。")
    for flow in receipts.get("get_fund_flow", []):
        if not isinstance(flow, dict):
            continue
        entries = [f"{item['name']} {item['net_inflow_yi']:.2f} 亿元" for item in flow.get("industry_flow", [])[:3]
                   if item.get("name") and isinstance(item.get("net_inflow_yi"), (int, float))]
        if entries:
            stamp = (flow.get("_meta") or {}).get("data_as_of")
            interval = f"行情时点 {stamp}" if stamp else "行情时点未披露"
            facts.append(f"原期行业净流入榜单快照（{interval}）：" + "，".join(entries) + "。")
    return facts


def _replay_context(config: AppConfig, row: dict, output: dict) -> tuple[ReviewReplay, dict[str, StepOutput]]:
    weekly = row["workflow_id"] == "weekend_review"
    day = date.fromisoformat(row["as_of"])
    zone = ZoneInfo(output["report_context"]["reference_timezone"])
    saved = _receipts(output)
    receipt = {name: items[-1] for name, items in saved.items() if isinstance(items[-1], dict)}
    recorded_period = receipt.get(TOOL)
    portfolio = receipt.get("analyze_portfolio")
    issued = _local_stamp(row["created_at"], zone)
    cutoff = issued
    if recorded_period:
        cutoff = min(issued, _local_stamp(recorded_period["cutoff_exclusive"], zone))
    elif portfolio and portfolio.get("trades_as_of"):
        cutoff = min(issued, _local_stamp(portfolio["trades_as_of"], zone))
    else:
        raise ValueError("原运行的账本读数时点未能核实。")
    if zone.key != config.scheduler.timezone:
        config = replace(config, scheduler=replace(config.scheduler, timezone=zone.key))
    period = ReviewPeriod.read(config, day, weekly=weekly, cutoff=cutoff)
    if not period.evidence["available"]:
        raise ValueError("无法按原报告日期核对账本。")
    if recorded_period:
        # A newer original already owns the complete period snapshot.
        for key in ("from_date", "through_date", "current", "prior", "holdings"):
            if recorded_period.get(key) != period.evidence.get(key):
                raise ValueError("当前账本与原运行的期间快照不一致。")
    else:
        _check_legacy_ledger(portfolio, period)
    execution = receipt.get("task_run_ledger", {"available": False, "reason": "原任务运行记录缺失"})
    if execution.get("available") and (execution.get("from_date") != period.evidence["from_date"]
                                      or execution.get("through_date") != day.isoformat()):
        raise ValueError("原任务执行记录与复盘期间不符。")
    receipts = {name: saved[name] for name in (
        "get_market_pulse", "get_fund_flow", "get_risk_status", "builtin.reflect_decisions",
    ) if name in saved}
    if decisions := saved.get("search_decisions"):
        fields = ("symbol", "account", "side", "decided_at", "quantity", "price", "status", "resolved_at")
        receipts["search_decisions"] = [
            [{key: item[key] for key in fields if key in item} for item in items if isinstance(item, dict)]
            for items in decisions if isinstance(items, list)
        ]
    if notes := saved.get("recall_instrument"):
        # Longitudinal notes mix dates and use relative wording such as “today”.
        # Keep the explicitly dated observations here. The original artifact
        # still contains the full archived notes.
        dated = re.compile(rf"^\s*(?:【|#+ )?{day.isoformat()}[ T]")
        receipts["recall_instrument"] = {
            "scope": "原期注明日期的备忘，只说明当时记下的观察与决策，成交以账本为准。",
            "observations": [line for item in notes if isinstance(item, str)
                             for line in item.splitlines() if dated.match(line)],
        }
    if (bars := receipt.get("get_bars")) and not bars.get("error"):
        observations = [item for item in bars.get("bars", []) if _local_stamp(item["timestamp"], zone) <= cutoff]
        if observations:
            receipts["get_bars"] = {**bars, "bars": observations, "as_of": observations[-1]["timestamp"],
                                    "count": len(observations), "returned_count": len(observations)}
            if bars.get("timeframe") == "1d" and len(observations) >= 2:
                previous, last = observations[-2:]
                if (all(isinstance(value, (int, float)) for value in
                        (previous.get("close"), last.get("close"), last.get("open")))
                        and previous["close"] > 0):
                    receipts["get_bars"]["last_close_comparison"] = {
                        "prior_date": previous["timestamp"][:10], "prior_close": previous["close"],
                        "date": last["timestamp"][:10], "close": last["close"],
                        "close_to_close_pct": round((last["close"] / previous["close"] - 1) * 100, 2),
                        "intraday_candle": "阴线" if last["close"] < last["open"]
                        else "阳线" if last["close"] > last["open"] else "平盘线",
                    }
    if (chips := receipt.get("get_chip_distribution")) and not chips.get("error") and chips.get("date"):
        if date.fromisoformat(chips["date"]) <= cutoff.date():
            receipts["get_chip_distribution"] = chips
    if (alerts := receipt.get("check_exit_signals")) and not alerts.get("error"):
        receipts["check_exit_signals"] = alerts
    if portfolio:
        receipts["analyze_portfolio"] = {
            "记录时间": cutoff.isoformat(),
            "说明": "原运行账户与持仓估值快照；账户汇总为累计口径，估值与行情时点依各自回执。",
            **{key: portfolio[key] for key in (
                "positions", "account_summaries", "total_market_value", "total_account_capital",
                "total_available_cash", "total_positions", "concentration_basis", "concentration_top5",
            ) if key in portfolio},
        }
    source_steps = {"weekly_summary": "builtin.write_weekly_summary", "weekly_research_artifacts": "builtin.update_research_artifacts"} if weekly else {
        "pnl_review": "builtin.review_pnl", "signal_tracking": "builtin.update_signal_tracker",
        "research_artifacts": "builtin.update_research_artifacts",
    }
    upstream = {step: StepOutput(item.get("message", ""), item["data"])
                for step, name in source_steps.items() if (item := receipt.get(name)) and isinstance(item.get("data"), dict)}
    plan = {}
    if not weekly:
        saved_plan = read_morning_plan(config.data_dir, day.isoformat(), cutoff=cutoff)
        plan = {"status": saved_plan["status"], "analysis": None,
                "说明": "仅使用晨间计划的结构化候选；原文中的行情、指标及未结构化条件不用于盘后事实核对。"}
        if candidate_plan := saved_plan.get("short_stock_candidates"):
            plan["候选"] = candidate_plan
    candidates = row["data"].get("short_stock_daily_review") or {"status": "missing", "rounds": []}
    outline = tuple(line for line in output["published_text"].splitlines()
                    if line.startswith(("# ", "## ")) and line.strip() != "## 短线股票候选复盘")
    scope_sources = {
        "receipts": receipts, "upstream": {step: output.data for step, output in upstream.items()},
        "execution_counts": {key: value for key, value in execution.items() if key != "recent_runs"},
        "candidate_counts": {key: value for key, value in candidates.items() if key != "rounds"},
        "candidate_rounds": [{key: round_[key] for key in ("created_at", "discovery_status", "candidates")
                              if key in round_} for round_ in candidates["rounds"]],
        "morning_plan_background": plan,
        "reader_facts": _reader_facts(weekly, receipts, candidates),
        "outline": outline,
    }
    return ReviewReplay(replace(period, replay_sources=scope_sources), execution, receipts, candidates, outline), upstream


def _generated_body(record: dict) -> str:
    raw = record["generated_report"]
    if record["generated_sha256"] != _digest(raw.encode()):
        raise ValueError("重跑报告的内容校验失败。")
    saved = json.loads(raw)
    if (record["schema_version"] != 2 or saved["run_id"] != record["generation_id"] or saved["run_id"] == record["run_id"]
            or saved["reader_body"] != saved["published_text"]
            or saved["period_scope_review"]["status"] != "passed"
            or saved["verification"]["status"] != "not_reviewed"):
        raise ValueError("重跑报告尚未通过范围核对。")
    return saved["published_text"]


def generate_review_correction(config: AppConfig, run_id: str, *, work_dir: Path | None = None) -> dict:
    """Run the same primary operation with frozen inputs and no available tools."""
    _record_path(config.data_dir, run_id)
    row, original, output = _original(config.data_dir, run_id)
    replay, upstream = _replay_context(config, row, output)
    base = Path(tempfile.mkdtemp(prefix="compass-review-replay-", dir=work_dir))
    isolated = replace(config, data_dir=base / "data", memory_dir=base / "memory", data_provider="sample",
                       agent=replace(config.agent, learning_enabled=False, llm_session_titles=False),
                       scheduler=replace(config.scheduler, enabled=False, timezone=replay.period.evidence["timezone"]),
                       mobile=replace(config.mobile, enabled=False))
    from trade_compass_agent.runtime.tools.builtin_operations import agent_eod_reflection, agent_strategy_review
    from trade_compass_agent.llm.providers import llm_response_contract

    operation = agent_strategy_review if replay.period.weekly else agent_eod_reflection
    generation_id = str(uuid4())
    ctx = StepContext(config=isolated, date=replay.period.day, upstream=upstream,
                      run_id=generation_id, step_timeout_seconds=1800, review_replay=replay)
    ctx.report_evidence.extend((name, json.dumps(value, ensure_ascii=False))
                               for name, value in replay.receipts.items())
    try:
        with llm_response_contract(max_tokens=10240, precise=True):
            result = asyncio.run(operation(ctx)).data
        reference = result["verification"]
        saved = (isolated.data_dir / "report_artifacts" / f"{reference['artifact_id']}.json").read_bytes()
        if reference["artifact_sha256"] != _digest(saved):
            raise ValueError("重跑报告与保存的回执无法对应。")
        record = {"schema_version": 2, "run_id": run_id, "original_text_sha256": _digest(original.encode()),
                  "original_artifact": row["data"]["verification"], "generation_id": generation_id,
                  "generated_sha256": _digest(saved), "generated_report": saved.decode()}
        if _generated_body(record) != result["analysis"] or result["degraded"]:
            raise ValueError("重跑报告未完整交付。")
    except (StepExecutionError, OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"重跑未形成可关联的更正。证据保存在 {base}。{exc}") from exc
    return record


def save_review_correction(config: AppConfig, record: dict, *, supersedes: str | None = None) -> str:
    """Attach this exact successful run atomically after rechecking the source."""
    run_id = record["run_id"]
    path = _record_path(config.data_dir, run_id)
    text = _generated_body(record)
    with file_transaction(path.with_suffix(".lock")):
        row, original, original_report = _original(config.data_dir, run_id)
        reference = json.loads(record["generated_report"])["report_context"]
        if (record["original_text_sha256"] != _digest(original.encode())
                or record["original_artifact"] != row["data"]["verification"]
                or reference["reference_date"] != row["as_of"]
                or reference["reference_timezone"] != original_report["report_context"]["reference_timezone"]):
            raise ValueError("原报告已变化，更正未保存。")
        if path.exists():
            previous = path.read_text(encoding="utf-8")
            existing = json.loads(previous)
            if existing == record:
                return text
            if supersedes is None or _digest(previous.encode()) != supersedes:
                raise ValueError("现有更正与待替换版本不一致。")
            revision = path.parent / "revisions" / run_id / f"{supersedes}.json"
            atomic_write(revision, previous)
        elif supersedes is not None:
            raise ValueError("待替换的更正记录已不存在。")
        atomic_write(path, json.dumps(record, ensure_ascii=False))
    return text


def correct_review(config: AppConfig, run_id: str, *, apply: bool = False) -> str:
    path = _record_path(config.data_dir, run_id)
    if apply and path.is_file():
        record = json.loads(path.read_text(encoding="utf-8"))
        return save_review_correction(config, record)
    record = generate_review_correction(config, run_id)
    return save_review_correction(config, record) if apply else _generated_body(record)


def with_review_correction(root: Path, run_id: str, original: str) -> str:
    """Show the dated correction above the preserved original run text."""
    try:
        path = _record_path(root, run_id)
        record = json.loads(path.read_text(encoding="utf-8"))
        if (record["run_id"] == run_id and record["original_text_sha256"] == _digest(original.encode())):
            if record["schema_version"] == 2:
                return "## 报告更正 · 按原期重跑\n\n" + _generated_body(record) + "\n\n---\n\n" + original
            if record["schema_version"] == 1 and isinstance(record["text"], str) and record["text"].strip():
                return record["text"] + "\n\n---\n\n" + original
    except (OSError, ValueError, KeyError, TypeError):
        pass  # Missing or mismatched corrections never hide the original record.
    return original
