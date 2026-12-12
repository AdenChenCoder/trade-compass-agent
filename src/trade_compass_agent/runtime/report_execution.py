"""Execution outcomes derived only from operation receipts, never report prose."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from trade_compass_agent.runtime.report_contract import Finding


class TradeFill(BaseModel):
    """The shared fill identity; extra producer diagnostics are retained separately."""
    model_config = ConfigDict(strict=True, extra="ignore", allow_inf_nan=False)
    trade_id: str = Field(min_length=1)
    symbol: str = Field(min_length=1)
    account: str = Field(min_length=1)
    side: Literal["buy", "sell"]
    quantity: int = Field(gt=0)
    price: float = Field(gt=0)
    timestamp: str

    @field_validator("timestamp")
    @classmethod
    def dated_fill(cls, value):
        datetime.fromisoformat(value)
        return value


def confirmed_fill(data):
    if not isinstance(data, dict) or data.get("status") != "executed" or any(
        data.get(key) for key in ("error", "execution_unconfirmed", "trade_rejected")
    ):
        return None
    try:
        return TradeFill.model_validate(data).model_dump()
    except ValidationError:
        return None


@dataclass
class ExecutionEvidence:
    records: list[dict] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    trade_table: str = ""
    trade_attempted: bool = False

    def render(self):
        messages = [row["message"] for row in self.records]
        if any(row["status"] == "executed" for row in self.records):
            messages.insert(0, "本轮已成交，逐笔结果见下表。")
        return ("\n\n## 执行记录\n\n" + "\n\n".join(messages) if messages else "") + self.trade_table


def execution_evidence(tool_results):
    from trade_compass_agent.runtime.verifier import trade_receipt_section
    from trade_compass_agent.runtime.tools.research_tasks import RESEARCH_TASK_NAMES, research_task_receipts
    result = ExecutionEvidence()
    table_receipts, fills = [], {}
    for index, (name, raw) in enumerate(tool_results):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        if name == "analyze_portfolio":
            # Historical ledger rows remain historical even when read this turn.
            rows = []
            history = data.get("recent_trades")
            for row in history if isinstance(history, list) else []:
                try:
                    rows.append(TradeFill.model_validate(row).model_dump())
                except ValidationError:
                    continue
            table_receipts.append((name, json.dumps({**data, "recent_trades": rows})))
            continue
        if name in RESEARCH_TASK_NAMES:
            records, findings = research_task_receipts(name, data)
            result.records.extend({**row, "receipt_index": index} for row in records)
            result.findings.extend(findings)
            continue
        if name == "batch_paper_trades":
            result.trade_attempted = True
            rows = data.get("results")
            if not isinstance(rows, list) or not rows:
                rows = [{}]
            children = execution_evidence([("place_paper_trade", json.dumps(row)) for row in rows])
            result.records.extend({**row, "receipt_index": index} for row in children.records)
            result.findings.extend(children.findings)
            continue
        if name not in {"place_paper_trade", "write_memory"}:
            continue
        status, message = "unknown", "操作结果尚未确认，请核对记录后再决定是否重试。"
        fill = None
        if name == "place_paper_trade":
            result.trade_attempted = True
            fill = confirmed_fill(data)
            if fill:
                status = "executed"
                side = {"buy": "买入", "sell": "卖出"}[fill["side"]]
                message = (f"已成交：{fill['symbol']}，{side}{fill['quantity']}股，成交价{fill['price']}元/股，"
                           f"账户{fill['account']}，{fill['timestamp']}；成交编号 {fill['trade_id']}。")
                if (data.get("realized_pnl_basis") == "fifo_after_entry_and_exit_fees"
                        and isinstance(data.get("realized_pnl"), (int, float))
                        and not isinstance(data["realized_pnl"], bool)
                        and math.isfinite(data["realized_pnl"])):
                    message += f" 本次卖出FIFO净结算盈亏{data['realized_pnl']}元（已分摊买卖费用）。"
            elif data.get("status") == "not_submitted" and data.get("execution_started") is False:
                status, message = "not_submitted", "本次订单未提交。"
            elif (data.get("trade_rejected") is True or data.get("status") == "rejected") and data.get("error") and not data.get("execution_unconfirmed"):
                status, message = "rejected", "本次未成交：" + str(data["error"])
        else:
            if (data.get("path") and data.get("content_hash")
                    and not any(data.get(key) for key in ("error", "fact_check_failed", "execution_unconfirmed"))):
                status, message = "saved", "记忆已保存。"
            elif data.get("fact_check_failed") or data.get("error_type") == "invalid_scope":
                status, message = "rejected", "记忆未保存：内容或保存位置未通过校验。"
        if status == "unknown":
            result.findings.append(Finding("execution", "outcome_unknown", message))
        result.records.append({"receipt_index": index, "tool": name, "status": status, "message": message,
                               **({"trade": fill} if fill else {}),
                               **({"settlement": {"realized_pnl": data["realized_pnl"],
                                   "realized_pnl_basis": data["realized_pnl_basis"]}} if fill
                                   and data.get("realized_pnl_basis") == "fifo_after_entry_and_exit_fees"
                                   and type(data.get("realized_pnl")) in {int, float}
                                   and math.isfinite(data["realized_pnl"]) else {})})
    # Deduplicate across single and batch receipts. Conflicting identities cannot
    # silently overwrite one another or be published as two successful fills.
    conflicts = set()
    for row in result.records:
        fill = row.get("trade")
        if fill:
            identity = fill["trade_id"]
            if identity in fills and fills[identity] != fill:
                conflicts.add(identity)
            fills[identity] = fill
    kept, seen = [], set()
    for row in result.records:
        fill = row.get("trade")
        if fill:
            identity = fill["trade_id"]
            if identity in seen:
                continue
            seen.add(identity)
            if identity in conflicts:
                message = f"成交编号 {identity} 的回执内容不一致，请核对账本。"
                result.findings.append(Finding("execution", "conflicting_receipt", message))
                row = {**row, "status": "unknown", "message": message}
                row.pop("trade")
            else:
                table_receipts.append(("place_paper_trade", json.dumps({**fill, "status": "executed"})))
        kept.append(row)
    result.records = kept
    result.trade_table = trade_receipt_section(table_receipts)
    return result
