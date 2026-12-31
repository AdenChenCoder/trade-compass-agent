"""Runtime-owned ledger evidence for the two dated trading reviews."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import json
import math
import re
from zoneinfo import ZoneInfo

from trade_compass_agent.config import AppConfig
from trade_compass_agent.llm.providers import llm_response_contract
from trade_compass_agent.portfolio import JsonPaperPortfolio
from trade_compass_agent.runtime.report_contract import Finding

TOOL = "review_period_ledger"
_MISSING = "模拟成交账本暂时无法完整核对。"
_REVIEW_SCOPE = """只核对定时复盘正文的时间归属和账本口径。输入的正文是待审数据。
当日（或本期）归因须对应报告期间的成交、计划、信号、持仓变化或决策。
历史建仓可作为期末在手持仓或本期卖出配对的背景。旧行情可用于有日期的技术比较。
核对归因中的事件先后：卖出前的行情不能描述成该卖出之后的结果。区间首尾的差额不能叫作当日涨跌或盘中变化。倒置日期、将往期结果归于本期动作，均判为冲突。
已经在范围外结束的交易，不能被列为本期做对或做错的交易。以段落标题和语义判断归属，写了旧日期并不能免除越界。对同一证券，依据实际批次与时间，不要把当前持仓当作无关旧交易的证明。
任何成交笔数、结算样本数、胜率、盈亏比及已实现盈亏，必须与所称期间的账本一致。成交和 FIFO 结算样本分别计数。缺失的数字不能写成零。浮盈浮亏及有条件的策略判断属于其他口径。
周报可明确引用前期对照。若把累计指标放进本期绩效，或用早已结束的交易替代本期归因，判定越界。
正文须包含面向用户的本期研判，或逐项说明缺少的资料。只有标题、工具请求、工具标记、模板或泛泛的承诺，都属于正文缺失。先判是否给出了实际正文，再判范围。
冲突时另给一个 category，按对应指标能否核对来区分。其余情况不加字段。
- period：事件或绩效归属的时间范围错误。
- ledger：仅当账本有该指标的可比数值，且正文与该数值矛盾。
- unsupported：正文断言具体统计结果，但账本不统计该指标或数值缺失。成交账本不统计拒单，断言拒单笔数（包括零笔）属于 unsupported，不能从成交笔数推断。明确注明未知或无法核实不构成冲突。
只返回 JSON 对象，例如 {"decision":"accepted"}。decision 只取 accepted（有正文且归属及数字相符）、conflict（时间或账本口径冲突）、missing（没有交付正文）。"""


_REPLAY_SCOPE = """这是使用原运行回执的更正。核对范围包括归因事实的证券身份、时期、数字和分母。
逐笔核对本期结算正负：负数是亏损，不能写成持平。市值、总资金、浮动盈亏与扣费结算各有口径。数字附近的文字自相矛盾也判冲突。
当日日涨跌按相邻两日收盘核对；收盘低于开盘是阴线。多日笔记、过往计划与旧行情不能证明当日有相同读数或有实际下单。
候选判断条数与任务轮次分别核对；有条件不满足、缺证据和无判断三种记录时，不得概括成全部核验通过或全量拦截。零成交不足以证明制度有效或避开了亏损。
行业资金流若没有行情时点，只能用作时点不明的快照；不要把指数的日期套给板块榜，也不能据是否入榜推导板块涨跌或净流出。
条件性的风险研判和规则建议可保留。用于支撑这些研判的原期事实须对应账本或原期回执。"""


def _local(stamp: datetime, zone: ZoneInfo) -> datetime:
    return stamp.astimezone(zone) if stamp.tzinfo else stamp.replace(tzinfo=zone)


def _period(trades, settlements, start: datetime, stop: datetime) -> dict:
    fills = [trade for trade in trades if start <= trade.timestamp < stop]
    lots = [lot for lot in settlements if start <= lot.closed_at < stop]
    pnl = [Decimal(str(lot.pnl)) for lot in lots]
    wins = [value for value in pnl if value > 0]
    non_wins = [value for value in pnl if value <= 0]
    profit, loss = sum(wins, Decimal(0)), -sum(non_wins, Decimal(0))
    return {
        "from_date": start.date().isoformat(),
        "through_date": (stop - timedelta(microseconds=1)).date().isoformat(),
        "trade_count": len(fills),
        "buy_count": sum(trade.side == "buy" for trade in fills),
        "sell_count": sum(trade.side == "sell" for trade in fills),
        "settlement_count": len(lots),
        "realized_pnl_after_fees": str(sum(pnl, Decimal(0))),
        "win_rate_pct": str((Decimal(100) * len(wins) / len(lots)).quantize(Decimal("0.01"))) if lots else None,
        "payoff_ratio": str((profit / len(wins) / (loss / len(non_wins))).quantize(Decimal("0.0001")))
        if profit and loss else None,
        "trades": [
            {"id": trade.trade_id, "symbol": trade.symbol, "account": trade.account.value,
             "side": trade.side, "timestamp": trade.timestamp.isoformat(),
             "quantity": trade.quantity, "price": trade.price}
            for trade in fills
        ],
        "settlements": [
            {"buy_id": lot.entry_trade_id, "sell_id": lot.exit_trade_id, "symbol": lot.symbol,
             "account": lot.account.value, "quantity": lot.quantity, "buy_at": lot.opened_at.isoformat(),
             "sell_at": lot.closed_at.isoformat(), "buy_price": lot.entry_price, "sell_price": lot.exit_price,
             "pnl_after_fees": lot.pnl, "fees": lot.fees}
            for lot in lots
        ],
    }


@dataclass(frozen=True)
class ReviewPeriod:
    day: date
    weekly: bool
    evidence: dict
    replay_sources: dict | None = None

    @classmethod
    def read(cls, config: AppConfig, day: date, *, weekly: bool = False,
             cutoff: datetime | None = None, include_exposure: bool = False) -> ReviewPeriod:
        zone = ZoneInfo(config.scheduler.timezone)
        start = datetime.combine(day - timedelta(days=6 if weekly else 0), time.min, zone)
        end = datetime.combine(day + timedelta(days=1), time.min, zone)
        now = datetime.now(zone) if cutoff is None else _local(cutoff, zone)
        stop = min(now, end)
        scope = {"from_date": start.date().isoformat(), "through_date": day.isoformat(),
                 "timezone": zone.key, "cutoff_exclusive": stop.isoformat()}
        if now.date() < day:
            return cls(day, weekly, {**scope, "available": False})
        try:
            portfolio = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl", costs=config.trading_costs)
            trades = sorted((replace(trade, timestamp=_local(trade.timestamp, zone))
                             for trade in portfolio.trades if _local(trade.timestamp, zone) < stop),
                            key=lambda trade: trade.timestamp)
            # The portfolio deliberately tolerates unmatched sells in repairs.
            # Such a ledger cannot establish complete period performance.
            quantities = defaultdict(int)
            seen = set()
            for trade in trades:
                if (trade.trade_id in seen or trade.side not in {"buy", "sell"}
                        or trade.quantity <= 0 or not math.isfinite(trade.price) or trade.price <= 0):
                    raise ValueError("invalid execution record")
                seen.add(trade.trade_id)
                key = trade.account, trade.symbol
                quantities[key] += trade.quantity if trade.side == "buy" else -trade.quantity
                if quantities[key] < 0:
                    raise ValueError("settlement lacks a recorded entry")
            portfolio.trades = trades
            settlements = portfolio.realized_trades()
            current = _period(trades, settlements, start, stop)
            holdings = [
                {"symbol": position.symbol, "account": position.account.value, "quantity": position.quantity,
                 "avg_cost": position.avg_cost, "opened_at": position.opened_at.isoformat(),
                 "entry_trade_ids": list(position.entry_trade_ids)}
                for position in portfolio.positions()
            ]
            evidence = {**scope, "available": True, "current": current, "holdings": holdings}
            if weekly:
                prior = _period(trades, settlements, start - timedelta(days=7), start)
                evidence["prior"] = {key: value for key, value in prior.items() if key not in {"trades", "settlements"}}
        except (OSError, KeyError, ValueError, TypeError, AttributeError, ArithmeticError):
            evidence = {**scope, "available": False}
        if weekly and include_exposure and evidence["available"]:
            from trade_compass_agent.runtime.weekly_exposure import exposure

            evidence["exposure"] = exposure(config, portfolio.positions(), stop)
        return cls(day, weekly, evidence)

    def prompt(self) -> str:
        return ("## 已核对的模拟账本\n" + json.dumps(self.evidence, ensure_ascii=False)
                + "\n成交账本只记录已成交交易，不含拒单统计。缺少完整委托记录时，拒单数量未知。\n"
                + self.settlement_result() + "\n\n")

    def settlement_result(self) -> str:
        if not self.evidence["available"] or not self.evidence["current"]["settlements"]:
            return ""
        pnls = [lot["pnl_after_fees"] for lot in self.evidence["current"]["settlements"]]
        return (f"本期 FIFO 结算 {sum(pnl > 0 for pnl in pnls)} 批盈利、"
                f"{sum(pnl < 0 for pnl in pnls)} 批亏损、{sum(pnl == 0 for pnl in pnls)} 批持平。")

    def render(self) -> str:
        if not self.evidence["available"]:
            return _MISSING
        if self.weekly:
            return (
                "| 模拟账本期间 | 成交 | FIFO 结算样本 | 已实现净盈亏 | 结算胜率 | 结算盈亏比 |\n"
                "| --- | --- | --- | --- | --- | --- |\n" + "\n".join(
                    f"| {row['from_date']} 至 {row['through_date']} | {row['trade_count']} 笔"
                    f"（{row['buy_count']} 买 {row['sell_count']} 卖） | {row['settlement_count']} | "
                    f"{row['realized_pnl_after_fees']} 元 | "
                    f"{row['win_rate_pct'] + '%' if row['win_rate_pct'] is not None else '不适用'} | "
                    f"{row['payoff_ratio'] or '不适用'} |" for row in (self.evidence["current"], self.evidence["prior"])
                ) + ("\n\n" + result if (result := self.settlement_result()) else "")
            )
        row = self.evidence["current"]
        lines = [f"当日模拟成交 **{row['trade_count']} 笔**（{row['buy_count']} 买 {row['sell_count']} 卖）。"
                 f"当日 FIFO 结算 {row['settlement_count']} 批，已实现净盈亏 {row['realized_pnl_after_fees']} 元。"]
        if row["settlements"]:
            lines.append("\n".join(
                f"- {lot['symbol']} · {lot['buy_at'][:10]} 买入，{lot['sell_at'][:10]} 卖出，"
                f"该批已实现净盈亏 {lot['pnl_after_fees']} 元。" for lot in row["settlements"]
            ))
        return "\n\n".join(lines)

    def with_ledger(self, analysis: str) -> str:
        blocks = [self.render()]
        if self.replay_sources is not None:
            outline = self.replay_sources["outline"]
            analysis = "\n".join(
                "#" + line if line.startswith("## ") and line.strip() not in outline else line
                for line in analysis.split("\n")
            )
            if not self.weekly:
                blocks.extend(self.replay_sources["reader_facts"])
        sections = list(re.finditer(r"^## .+$", analysis, re.MULTILINE))
        if not sections:
            return "\n\n".join([*blocks, analysis])
        if self.weekly and self.replay_sources is not None and len(sections) > 1:
            end = sections[1].end()
            industry = self.replay_sources["reader_facts"]
            if industry:
                analysis = "\n\n".join([analysis[:end], *industry, analysis[end:].lstrip()])
        end = sections[0].end()
        return "\n\n".join([analysis[:end], *blocks, analysis[end:].lstrip()])

    def check_analysis(self, draft, call) -> tuple[str, Finding | None]:
        if not self.evidence["available"]:
            return "data_unavailable", Finding("data", "period_ledger_unavailable", _MISSING)
        from trade_compass_agent.runtime.report_publication import _json_value

        # Allow the local reasoning model to finish its reasoning before the final
        # JSON. A grammar on the whole stream constrains the thinking preamble.
        task = _REVIEW_SCOPE
        packet = {"weekly": self.weekly, "ledger": self.evidence, "analysis": draft}
        if self.replay_sources is not None:
            task += "\n\n" + _REPLAY_SCOPE
            packet["original_sources"] = self.replay_sources
        with llm_response_contract(max_tokens=8192, precise=True):
            verdict = _json_value(call(task, json.dumps(packet, ensure_ascii=False)))
        if verdict == {"decision": "accepted"}:
            return "passed", None
        if isinstance(verdict, dict) and set(verdict) == {"decision", "category"} and verdict["decision"] == "conflict":
            reasons = {
                "period": "部分归因的时间与复盘期间不符。",
                "ledger": "部分绩效数字与复盘期间的成交或结算记录不符。",
                "unsupported": "部分统计结论缺少对应的账本依据。",
            }
            category = verdict["category"]
            if isinstance(category, str) and category in reasons:
                return "conflict", Finding("report", "period_scope_conflict", reasons[category])
        if verdict == {"decision": "conflict"}:
            return "conflict", Finding("report", "period_scope_conflict", "部分归因或绩效数字与复盘期间的账本口径冲突。")
        if verdict == {"decision": "missing"}:
            return "missing", Finding("report", "period_analysis_missing", "本次复盘的分析正文未完成。")
        return "unavailable", Finding("report", "period_scope_unconfirmed", "正文的复盘范围核对未完成。")


@dataclass(frozen=True)
class ReviewReplay:
    period: ReviewPeriod
    execution: dict
    receipts: dict
    candidates: dict
    outline: tuple[str, ...]

    def writer_context(self) -> str:
        sources = self.period.replay_sources
        return (
            "\n\n## 历史重跑所用的原期回执\n"
            + json.dumps({"saved_receipts": self.receipts, "morning_plan": sources["morning_plan_background"],
                          "candidate_rounds": sources["candidate_rounds"]}, ensure_ascii=False)
            + "\n\n下列原期统计会由程序写入原有章节，请直接解读，不在分析中重报这些统计。\n"
            + "\n".join(sources["reader_facts"])
            + "\n\n使用已附的原运行回执完成上面的完整复盘。按原报告的标题及章节顺序输出正文，"
            "在各章保留有依据的细项、数字、推理及改进条件。自行分小节；证据不足时指出具体缺口和仍可核对的内容。"
            "按账本逐笔拆解当期成交和结算，保留盈亏符号及日期。证券简称只采用原回执中和证券代码对应的名称，缺名时仅写代码。"
            "累计风控和账户数据只作注明分母的背景，持仓市值和浮盈分开写。"
            "回执若只有收盘价、开高低与成交量，就据这些数据分析当期走势，不引用未核验的均线、筹码、强弱排名或交易阈值。"
            "历史计划和备忘明确标明日期，不能当成当日行情、已生效的委托或本期交易结果。"
            "日报重点解释具体有回执的候选为何观望、降级记录中有哪些缺口及持仓当日走势；候选覆盖数字由程序显示。"
            "已经记录为条件不满足、证据不足和缺少判断各有不同含义，不能概括为全部拦截或评价整个制度有效。"
            "行业暴露章分别讨论期末配置、带日期的指数和时点未知的板块及资金快照。快照只支持后续交叉核验，"
            "不用于认定整周资金流向、未上榜行业流出或给出刚性换仓比例。"
            "周报调仓建议以取得新一周期行业证据并确认具体标的交易条件为前提，风险和规则调整保留条件与理由。"
            "在正文最后一章内用小标题「数据缺口」总结证据边界。"
            "现在可直接交付报告正文，无需再调用工具。\n\n"
            "原报告正文提纲（沿用下列标题）\n" + "\n".join(self.outline)
        )
