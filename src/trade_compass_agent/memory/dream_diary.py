"""Dream Diary + Procedural Extraction — Dreaming Phases 4 & 5.

Phase 4: Agent-driven procedural extraction from strong trading patterns.
Phase 5: Agent-driven dream diary — reflective learning journal.

Both use ScheduledAgentSession for multi-step reasoning with tool access.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from trade_compass_agent.memory.insights import TradingInsight
from trade_compass_agent.memory.patterns import TradingPattern
from trade_compass_agent.memory.promotion import PromotionCandidate, PromotionResult, count_promoted_memories
from trade_compass_agent.memory.time_tree import TimeNode

if TYPE_CHECKING:
    from trade_compass_agent.config import AppConfig

logger = logging.getLogger(__name__)


# ------------------------------------------------------------------
# Phase 4: Procedural Extraction
# ------------------------------------------------------------------

@dataclass
class ProcedureCandidate:
    name: str
    trigger_condition: str
    steps: list[str]
    evidence_count: int
    win_rate: float | None
    confidence: float
    counterexamples: list[str]


PROCEDURE_EXTRACTION_PROMPT = """\
你现在从交易模式中提炼可复用的操作流程。

## 已发现的强模式
{strong_patterns}

## 你的任务
对每个强模式（strength >= 0.7）：
1. 用 session_search 找到相关的历史会话
2. 还原你在这些会话中的工具调用序列（先做了什么 → 再做了什么）
3. 用 search_decisions 查看关联的交易决策和结果
4. 总结成一个可复用的操作流程：
   - 触发条件（什么时候启动这个流程）
   - 步骤序列（按顺序）
   - 历史胜率和注意事项
5. 如果找到失败案例，说明失败原因

重复检索和读取 Skill 不算独立实战，不能从调用频率推出收益、胜率或有效性。
没有独立实战结果时，只描述待验证的研究/操作流程，不创建或改写已验证交易规则。

写入技能库前必须先查重并优先更新：
1. 先调用 skill_manage(action="list") 查看现有技能。
2. 如果主题、触发条件或工具序列与已有 skill 重叠，先 skill_manage(action="view") 查看全文。
3. 能增量修正已有 skill 时，必须 skill_manage(action="patch")；patch 比 create 优先。
4. 只有没有相近 skill，且 evidence_count >= 5 且 confidence >= 0.7，才 skill_manage(action="create")。
   evidence 填 search_decisions 给出的独立、已经结算的决策 ID；confidence 填你对候选流程的评估。程序会核对账本，重复 ID 只算一次。
   patch 也需要至少一个与修订有关的已结算决策 ID。没有写入成功回执时，只在回复描述候选流程。
5. 其他不够成熟的流程，只在回复中描述即可，不需要写入工具。
"""


def run_procedure_extraction(
    config: "AppConfig",
    strong_patterns: list[TradingPattern],
    *,
    weekly: bool = False,
    run_id: str = "",
    run_date: date | None = None,
) -> str:
    """Run procedural extraction via ScheduledAgentSession.

    Returns the Agent's response text (which may include skill_manage patch/create calls).
    """
    from trade_compass_agent.ops.agent_session import ScheduledAgentSession

    patterns_text = "\n".join(
        f"- **{p.theme}** (strength={p.strength:.2f}, days={p.days_seen}): {p.description}"
        for p in strong_patterns
    )
    day = run_date or datetime.now(ZoneInfo(config.scheduler.timezone)).date()
    eligible = _settled_procedure_decisions(config, day)
    if eligible:
        prompt = (
            f"本地账本截至 {day} 有 {len(set(eligible.values()))} 笔核对通过的独立结算。"
            "是否属于候选流程由你按相关事实判断。\n\n"
            + PROCEDURE_EXTRACTION_PROMPT.format(strong_patterns=patterns_text)
        )
        tools = {"session_search", "search_decisions", "skill_manage", "load_skill"}
    else:
        prompt = (
            "本次没有可核对的独立结算决策。根据以下模式提出一个待验证的流程，"
            "指出要补的实战证据；有资料缺口就保留。直接回复，不调用工具。\n\n"
            + patterns_text
        )
        tools = set()
    job_id = "dreaming-weekly-procedural" if weekly else "dreaming-procedural"
    session = ScheduledAgentSession(
        config, job_id=job_id, memory_actor="dreaming", step_id=run_id or None, run_id=run_id, run_date=run_date,
        tool_whitelist=tools,
    )
    return session.run(prompt)


def procedure_write_issue(config: AppConfig, as_of: date, action: str, evidence: object, confidence: object) -> str:
    """Check published trade evidence for a Dreaming skill proposal."""
    if action in {"list", "view", "versions"}:
        return ""
    if action not in {"create", "patch"}:
        return "做梦流程只可创建或增量修订技能。"
    minimum = 5 if action == "create" else 1
    if action == "create" and (type(confidence) not in (int, float) or not 0.7 <= confidence <= 1):
        return "创建技能需要提供 0.7 至 1 之间的置信度评估。"
    if not isinstance(evidence, list) or any(not isinstance(ref, str) or not ref.strip() for ref in evidence):
        return "请提供已结算交易的决策 ID。"
    refs = set(evidence)
    if len(refs) < minimum:
        return f"需要至少 {minimum} 个不同的已结算交易决策 ID。"
    confirmed = _settled_procedure_decisions(config, as_of)
    if not refs <= confirmed.keys():
        return "决策证据须对应截至本次做梦日期的完整账本结算。"
    if len({confirmed[ref] for ref in refs}) != len(refs):
        return "同一笔入场成交不能重复计算为独立决策证据。"
    return ""


def _settled_procedure_decisions(config: AppConfig, as_of: date) -> dict[str, str]:
    from collections import Counter

    from trade_compass_agent.memory.decision_store import DecisionStore
    from trade_compass_agent.portfolio import JsonPaperPortfolio

    portfolio = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl", costs=config.trading_costs)
    portfolio.restrict_executions(as_of, ZoneInfo(config.scheduler.timezone))
    quantities = Counter()
    for row in portfolio.realized_trades():
        if row.entry_trade_id and row.exit_trade_id and row.entry_trade_id != row.exit_trade_id:
            quantities[row.entry_trade_id] += row.quantity
    def terms(decision):
        return decision.symbol, decision.account, decision.side, decision.quantity, decision.price

    decisions = {}
    conflicted = set()
    for row in DecisionStore(config.data_dir).search(limit=None):
        previous = decisions.get(row.id)
        if previous and (terms(row) != terms(previous)
                         or (row.entry_trade_id and previous.entry_trade_id and row.entry_trade_id != previous.entry_trade_id)):
            conflicted.add(row.id)
        elif previous is None or not previous.entry_trade_id:
            decisions[row.id] = row

    entries = {trade.trade_id: trade for trade in portfolio.trades if trade.side == "buy" and trade.trade_id}
    linked_counts = Counter(trade.decision_id for trade in entries.values() if trade.decision_id)

    def matches(entry, decision):
        return (entry.symbol, entry.account.value, entry.side, entry.quantity, entry.price) == terms(decision)

    # Explicit links on the ledger remain usable while the decision projection
    # is missing. The read tool can rebuild that projection when it is opened.
    confirmed = {}
    for entry in entries.values():
        decision_id = entry.decision_id
        if (not decision_id or decision_id in conflicted or linked_counts[decision_id] != 1
                or quantities[entry.trade_id] != entry.quantity):
            continue
        decision = decisions.get(decision_id)
        if decision is None or (decision.entry_trade_id in (None, entry.trade_id) and matches(entry, decision)):
            confirmed[decision_id] = entry.trade_id
    for decision in decisions.values():
        entry = entries.get(decision.entry_trade_id)
        if (entry is not None and not entry.decision_id and decision.id not in linked_counts and decision.id not in conflicted
                and matches(entry, decision)
                and quantities[entry.trade_id] == entry.quantity):
            confirmed[decision.id] = entry.trade_id
    return confirmed


# ------------------------------------------------------------------
# Phase 5: Dream Diary
# ------------------------------------------------------------------

DREAM_DIARY_PROMPT = """\
你现在进行一次"记忆整理"（Dreaming），基于今天的交易活动回顾你学到了什么。

## 今日 Dreaming 摘要
{dreaming_summary}

## 你的任务
1. 用 session_search 工具回顾今天的关键对话
2. 用 search_memory 工具检查是否有跨天的关联
3. 直接输出一段 100-200 字的第一人称"交易学习日记"，重点：
   - 今天学到的新认知（如有）
   - 发现的重复模式意味着什么
   - 晋升到长期记忆的内容为什么重要
   - 明天需要关注什么

注意：直接在回复中输出日记内容即可，系统会自动保存。不需要调用 write_knowledge。

风格：简洁、反思性、像一个老练交易员的日记。不用 markdown。
"""

WEEKLY_DIARY_PROMPT = """\
你现在进行一次周度"深度记忆整理"（Weekly Dreaming），回顾本周的交易学习。

## 本周 Dreaming 摘要
{dreaming_summary}

## 你的任务
1. 用 session_search 工具回顾本周的重要对话
2. 用 search_memory 工具检查是否有重要的长期趋势
3. 直接输出一段 200-400 字的第一人称"周度交易复盘"，重点：
   - 本周最重要的交易认知变化
   - 哪些模式在强化，哪些在消退
   - 提炼出的操作流程是否可靠
   - 下周需要验证或关注什么

注意：直接在回复中输出复盘内容即可，系统会自动保存。不需要调用 write_knowledge。

风格：深入、系统性、像一个投资经理的周报给自己看。不用 markdown。
"""


def _read_last_diary(memory_dir: Path) -> str:
    """Read the last diary entry from DREAM_DIARY.md (most recent ## YYYY-MM-DD block)."""
    diary_path = memory_dir / "DREAM_DIARY.md"
    if not diary_path.is_file():
        return ""
    try:
        text = diary_path.read_text(encoding="utf-8")
    except Exception:
        return ""
    import re
    blocks = re.split(r"(?m)^---\n## \d{4}-\d{2}-\d{2}", text)
    if len(blocks) < 2:
        return ""
    last = blocks[-1].strip()
    return last[:400] if last else ""


def build_dreaming_summary(
    day_node: TimeNode | None,
    patterns: list[TradingPattern],
    promoted: list[PromotionCandidate] | list[PromotionResult],
    insights: list[TradingInsight],
    procedures_text: str = "",
    memory_dir: Path | None = None,
) -> str:
    """Assemble the summary that feeds into the Dream Diary prompt."""
    parts: list[str] = []

    if memory_dir:
        last_diary = _read_last_diary(memory_dir)
        if last_diary:
            parts.append(f"### 上次反思\n{last_diary}")

    if day_node:
        parts.append(f"### 今日概要\n{day_node.summary[:500]}")

    if patterns:
        parts.append(f"### 发现的模式 ({len(patterns)})")
        for p in patterns[:5]:
            parts.append(f"- {p.theme} (strength={p.strength:.2f}): {p.description[:100]}")

    if promoted:
        accepted = count_promoted_memories(promoted)
        parts.append(f"### 知识复核结果（已采纳 {accepted}，未采纳 {len(promoted) - accepted}）")
        for c in promoted[:5]:
            if isinstance(c, PromotionResult):
                parts.append(f"- [{c.verdict}] {c.refined_text[:100]}")
            else:
                parts.append(f"- [score={c.score:.3f}] {c.observation.summary[:100]}")

    if insights:
        parts.append(f"### 主动洞察 ({len(insights)})")
        for i in insights[:5]:
            parts.append(f"- [{i.kind.value}] {i.title}: {i.body[:80]}")

    if procedures_text:
        parts.append(f"### Procedural 提取\n{procedures_text[:500]}")

    return "\n\n".join(parts) if parts else "今日无显著交易活动。"


def run_dream_diary(
    config: "AppConfig",
    dreaming_summary: str,
    *,
    weekly: bool = False,
    run_id: str = "",
    run_date: date | None = None,
) -> str:
    """Run Dream Diary via ScheduledAgentSession.

    Returns the Agent's diary entry text.
    """
    from trade_compass_agent.ops.agent_session import ScheduledAgentSession

    template = WEEKLY_DIARY_PROMPT if weekly else DREAM_DIARY_PROMPT
    prompt = template.format(dreaming_summary=dreaming_summary[:4000])
    job_id = "dreaming-weekly-diary" if weekly else "dreaming-diary"
    session = ScheduledAgentSession(
        config, job_id=job_id, step_id=run_id or None, run_id=run_id, run_date=run_date,
        tool_whitelist={"session_search", "search_memory"},
    )
    return session.run(prompt)


def append_dream_diary(memory_dir: Path, entry: str, *, run_date: date | None = None) -> Path:
    """Append a diary entry to DREAM_DIARY.md."""
    from trade_compass_agent.llm.providers import check_execution_active
    check_execution_active()
    diary_path = memory_dir / "DREAM_DIARY.md"
    today = (run_date or date.today()).isoformat()
    header = f"\n---\n## {today}\n\n"
    content = header + entry.strip() + "\n"
    with open(diary_path, "a", encoding="utf-8") as f:
        f.write(content)
    logger.info("Appended dream diary entry for %s", today)
    return diary_path
