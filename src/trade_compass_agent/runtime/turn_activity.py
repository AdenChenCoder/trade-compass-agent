"""Public activity shown alongside one Agent reply."""

from __future__ import annotations

import re

from trade_compass_agent.runtime.types import TurnEvent

_PHASES = {
    "model": "正在分析请求",
    "evidence": "正在根据工具结果继续分析",
    "summary": "正在整理已有结果",
    "context": "正在整理对话上下文",
    "compose": "正在组织最终回复",
    "reply": "正在撰写回复",
    "saving": "正在保存回复",
}
_TOOL_LABELS = {
    "bot_decide": "提交处理建议",
    "bot_read_source": "查阅原始资料",
    "bot_inspect_pdf_source": "检查 PDF 资料",
    "bot_read_artifact": "查阅研究成果",
    "bot_read_lab": "查看实验记录",
    "bot_create_lab": "创建研究实验",
    "bot_run_experiment": "运行研究实验",
    "bot_review_experiment": "复核实验结果",
    "bot_read_portfolio_snapshot": "查看持仓快照",
    "bot_read_signal_evaluations": "查阅信号评估",
    "bot_read_skill": "读取研究指引",
    "bot_read_watchlists_and_catalysts": "查看自选与关注事件",
    "bot_read_work_events": "查看工作动态",
    "bot_close_observations": "查询收盘观察记录",
    "bot_tool_info": "查询可用操作",
    "bot_use_tool": "执行研究操作",
    "get_bars": "查询历史行情",
    "batch_get_bars": "查询多只股票的历史行情",
    "get_market_pulse": "查看市场概况",
    "sina_realtime_quote": "查询实时行情",
    "get_fundamentals": "查询公司基本面",
    "batch_get_fundamentals": "查询多只股票的基本面",
    "get_events": "查阅公司公告与事件",
    "web_search": "搜索公开资料",
    "fetch_url": "查阅网页资料",
    "load_skill": "读取研究指引",
    "analyze_portfolio": "分析持仓",
    "dispatch_specialists": "委派研究任务",
    "dispatch_subagents": "拆分研究子任务",
    "place_paper_trade": "处理模拟交易请求",
    "batch_paper_trades": "处理批量模拟交易请求",
}
_IDENTIFIER = re.compile(r"[a-zA-Z0-9_.-]{1,80}")


def _tool_label(data: dict) -> str:
    name = data["tool"]
    label = _TOOL_LABELS.get(name)
    if label is None:
        label = f"调用 {name}" if _IDENTIFIER.fullmatch(name) else "调用工具"
    arguments = data.get("arguments", {})
    symbol = arguments.get("symbol") if isinstance(arguments, dict) else None
    if isinstance(symbol, str) and re.fullmatch(r"(?:(?:sh|sz|bj))?\d{6}(?:\.(?:SH|SZ|BJ))?", symbol):
        return f"{label} · {symbol}"
    return label


class TurnActivity:
    def __init__(self, turn_id: str) -> None:
        self.turn_id = turn_id
        self.revision = 0
        self.entries: dict[str, dict] = {}
        self.phase: str | None = None
        self._outcome: str | None = None
        self._data_insufficient = False

    def record(self, event: TurnEvent) -> bool:
        if self._outcome is not None:
            return False
        data = event.data
        if event.event == "status" and data.get("phase") in _PHASES:
            self.phase = data["phase"]
        elif event.event == "delta" and not data.get("final") and self.phase != "reply":
            self.phase = "reply"
        elif event.event in {"tool_start", "tool_end", "specialist_started", "specialist_done"}:
            activity_id = data.get("activity_id")
            if not isinstance(activity_id, str) or not activity_id:
                return False
            key = f"{'specialist' if event.event.startswith('specialist') else 'tool'}:{activity_id}"
            if event.event in {"tool_start", "specialist_started"}:
                if key in self.entries:
                    return False
                specialist = data.get("specialist", "")
                label = (f"研究任务 · {specialist}" if isinstance(specialist, str) and _IDENTIFIER.fullmatch(specialist)
                         else "研究任务") if event.event == "specialist_started" else _tool_label(data)
                self.entries[key] = {"id": key, "label": label, "status": "running"}
                self.phase = None
            elif key in self.entries:
                entry = self.entries[key]
                status = data.get("activity_status", data.get("status"))
                entry["status"] = status if status in {"ok", "error", "partial", "stopped", "unknown"} else "unknown"
                summary = data.get("result_summary")
                if isinstance(summary, str) and summary:
                    entry["result_summary"] = summary
                duration = data.get("duration_ms")
                if isinstance(duration, int) and duration >= 0:
                    entry["duration_ms"] = duration
            else:
                return False
        else:
            return False
        self.revision += 1
        return True

    def finish(self, outcome: str, data_insufficient: bool = False) -> dict | None:
        if self._outcome is None:
            self._outcome = outcome
            self._data_insufficient = data_insufficient
            self.revision += 1
        return self.snapshot()

    def snapshot(self, outcome: str | None = None, data_insufficient: bool = False) -> dict | None:
        preview = outcome is not None and self._outcome is None
        outcome = self._outcome or outcome or "running"
        if outcome != "running" and not self.entries and outcome == "done":
            return None
        entries = [dict(entry) for entry in self.entries.values()]
        if outcome != "running":
            for entry in entries:
                if entry["status"] == "running":
                    entry["status"] = "unknown"
        return {
            "turn_id": self.turn_id,
            "revision": self.revision + int(preview),
            "entries": entries,
            "phase": _PHASES.get(self.phase) if outcome == "running" else None,
            "phase_kind": self.phase if outcome == "running" else None,
            "outcome": outcome,
            "data_insufficient": data_insufficient if preview else self._data_insufficient,
        }
