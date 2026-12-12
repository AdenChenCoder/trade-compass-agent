"""Evidence-owned inputs and separately verifiable judgments for a premarket brief."""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from trade_compass_agent.data.corporate_calendar import issuer_coverage_gaps, render_corporate_calendar
from trade_compass_agent.data.issuer_calendar import GAPS, amount_text, valid_confirmation
from trade_compass_agent.data.providers import ProviderError, split_symbol
from trade_compass_agent.domain import AccountKind
from trade_compass_agent.runtime.bot_report_contract import (
    SECTION_LABELS, EvidenceCatalog, Fact, Finding, Inference, Observation, ReportDocument, render_document,
)


_SECTIONS = {"priority": "assessment", "risk": "risk_actions", "positions": "plan"}
_LABELS = {**SECTION_LABELS, "plan": "持仓建议"}
_PORTFOLIO_TOOL = "builtin.scan_portfolio_exits"
_ACCOUNT_LABELS = {
    AccountKind.SHORT_STOCK: "短线股票", AccountKind.ETF_ROTATION: "ETF 轮动",
    AccountKind.MID_TERM: "中线", AccountKind.LONG_TERM: "长线", AccountKind.MIXED: "混合",
}
_INTERNAL_REF = re.compile(r"(?<![A-Za-z0-9_])f[1-9][0-9]*(?![A-Za-z0-9_])")
_MAX_NOTES = 8
_COVERAGE_EFFECTS = {
    "限售股上市流通": "无法据此判断解禁标的、规模或潜在供给压力",
    "财报预约": "无法确认对应范围和报告期的披露安排",
    "预约披露财报": "无法确认对应范围的披露安排",
    "财报已披露": "无法确认对应范围有哪些财报已经披露",
    "分红股权登记": "无法判断对应范围内哪些标的进入股权登记",
    "除权除息": "无法据此区分除权除息调整与市场价格变动",
    "分红登记、除权除息": "无法核对分红登记或除权除息对相关标的的影响",
}
_PRIORITIES = {
    "calendar_report_due_date": ("财报披露", "跟踪披露时点和后续改期，披露后用原文复核已有判断"),
    "calendar_report_disclosed_date": ("财报复核", "阅读实际披露的财报，核对与上一期相比的重要变化"),
    "calendar_unlock_date": ("解禁与承接", "核对流通规模和适用条件，再观察成交与资金承接"),
    "calendar_dividend_record_date": ("股权登记", "核对登记范围及权益分派条件"),
    "calendar_dividend_ex_date": ("除权除息与价差", "先核对复权口径，再观察复权后的价格和成交承接"),
    "close": ("隔夜收盘与开盘响应", "观察 A 股开盘后的量价响应，核对隔夜情绪是否传导"),
    "change_pct": ("隔夜情绪传导", "观察 A 股开盘后的量价响应，核对隔夜情绪是否传导"),
    "quantity": ("模拟持仓", "核对持仓标的的有效报价及对应预警条件"),
}
_RISKS = {
    "calendar_report_due_date": "预约可能改期。判断业绩变化前应核对实际披露和报告期。",
    "calendar_report_disclosed_date": "单期数据可能受一次性因素影响。比较可比期间及同口径数据后再更新判断。",
    "calendar_unlock_date": "解禁只改变可流通范围。实际卖出和资金承接仍要另行核对。",
    "calendar_dividend_record_date": "分派权益取决于公告列明的登记条件。估算前应核对适用账户和记录日。",
    "calendar_dividend_ex_date": "除权折算可能造成名义价差。确认复权口径后再判断是否出现真实卖压。",
    "close": "隔夜收盘反映上一美股交易时段。若 A 股开盘量价走势分化，应按本地表现重新评估。",
    "change_pct": "隔夜快照只提供情绪线索。若 A 股开盘后的成交与价格走势分化，应按本地量价重新评估。",
    "quantity": "缺少有效行情时，持仓估值和预警可能失真。等报价可核对再评估相关条件。",
}
_COMPOSE_GUIDANCE = (
    "你负责解释盘前事实对用户判断的影响。只返回符合schema的JSON。"
    "从priority_choices中选择当天最值得关注的依据编号，按优先级放入priority_refs。"
    "从risk_choices选择最能影响判断的依据编号放入risk_refs。优先选择不同类型的事项。"
    "程序会列出已核对的观察事实和基础核对事项。基于选中的有效证据，分别提供一到两条有针对性的关注和风险研判。"
    "非空持仓在position_plans中逐个选择position_choices内的持仓编号。"
    "一般观察用observe。需要结合该标的当日事项复核时用review_event，event_ref只能从该持仓的event_refs选。"
    "报价未核对时，持仓建议只给出待核价的条件。持仓相同证券也按账户分别处理。"
    "在notes中用priority写关注研判，refs至少包含一个被选中的关注依据；用risk写风险研判。"
    "priority和risk的condition填待观察的现象，省去开头的‘若’；judgment填该现象出现后应怎样更新判断。"
    "条件和判断只写待核对的分支，不写证据编号、已经发生的事实或行情数值。程序按refs展示已有依据。"
    "positions的text可补充一个可独立阅读的持仓条件判断。"
    "事实按fact_columns读取，fact_groups中含来源和口径，observations按列提供编号、值和日期。"
    "refs逐字引用表里的短编号。涉及单一证券时选择它自己的依据。"
)
_COMPOSE_EVIDENCE = (
    "资料不全时，用仍有效的证据提出有边界的判断。区分快照与正式收盘。避免编造行业事实、数值、价格位或交易结果。"
    "系统核对的持仓状态和缺口影响已列在checks，不在条目中重述。"
)
COMPOSE_PREMARKET = _COMPOSE_GUIDANCE + (
    "例如基于指数快照，condition填‘A股高开后回吐涨幅且承接偏弱’，judgment填‘收窄外盘情绪传导的判断，转看本地量价’。"
    "基于除息事项，condition填‘复权后仍下行且放量’，judgment填‘再核对是否存在独立卖压，减少对名义价差的依赖’。"
) + _COMPOSE_EVIDENCE + (
    "late为true时只能提出回顾性复核重点和解释风险。没有依据的栏目留空。"
)
COMPOSE_PREMARKET_LATE = _COMPOSE_GUIDANCE + _COMPOSE_EVIDENCE + (
    "这是盘前简报补验。calendar_checked_at是本次上海时间的核对时点，按简报对应的交易日回查。"
    "两栏都填写回查已经过去的交易时段所需的条件和解释。position_plans留空。"
    "指数收盘及快照只说明隔夜外盘。A股当天实际开盘和承接需要本地记录。缺少本地资料时用条件表述，保留传导尚待核对的边界。"
    "例如基于隔夜指数，condition填‘回查当日开盘后发现涨幅很快回吐且成交承接偏弱’，"
    "judgment填‘降低外盘情绪持续传导的判断，按实际本地量价复核’。"
    "基于除息，condition填‘回查发现复权后价差收窄’，judgment填‘将名义价差中的除息影响与实际卖压分开核对’。"
    "只解释已过去时段的结果和仍需核对的证据。没有依据的栏目留空。"
)


class PremarketNote(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    role: Literal["priority", "risk", "positions"]
    text: str = Field(min_length=1, max_length=160)
    refs: list[str] = Field(min_length=1, max_length=5)


class PremarketConditionalNote(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    role: Literal["priority", "risk"]
    condition: str = Field(min_length=1, max_length=60)
    judgment: str = Field(min_length=1, max_length=80)
    refs: list[str] = Field(min_length=1, max_length=5)

    def as_note(self) -> PremarketNote:
        condition = self.condition.strip().removeprefix("若").strip().rstrip("，。；")
        judgment = self.judgment.strip().rstrip("。")
        if not condition or not judgment:
            raise ValueError("空条件或判断")
        return PremarketNote(role=self.role, refs=self.refs, text=f"若{condition}，{judgment}。")


class PremarketPositionNote(PremarketNote):
    role: Literal["positions"]


class PremarketPositionPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    holding_ref: str
    action: Literal["observe", "review_event"]
    event_ref: str | None = None


class PremarketProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    priority_refs: list[str] = Field(max_length=3)
    risk_refs: list[str] = Field(max_length=3)
    notes: list[PremarketConditionalNote | PremarketPositionNote] = Field(max_length=_MAX_NOTES)
    position_plans: list[PremarketPositionPlan] = Field(default_factory=list)


@dataclass(frozen=True)
class PremarketHolding:
    quantity: Fact
    security: str
    valuation: Fact | None

    @property
    def label(self) -> str:
        return f"{self.security} · {_ACCOUNT_LABELS[AccountKind(self.quantity.account)]}账户"


def _current_holdings(receipt: dict, facts: list[Fact], positions: list) -> dict[str, PremarketHolding]:
    owned = {fact.pointer: fact for fact in facts if fact.receipt_id == receipt["id"]}
    holdings = []
    counts = Counter()
    for index, row in enumerate(positions):
        if not isinstance(row, dict):
            continue
        symbol = row.get("symbol")
        if not isinstance(symbol, str):
            continue
        try:
            account = AccountKind(row.get("account"))
            market, code = split_symbol(symbol)
        except (ValueError, ProviderError):
            continue
        security = f"{code}.{market.upper()}"
        counts[account.value, security] += 1
        if type(row.get("quantity")) is not int or row["quantity"] <= 0:
            continue
        pointer = f"/data/positions/{index}"
        quantity = owned.get(f"{pointer}/quantity")
        if quantity is None or (quantity.account, quantity.entity, quantity.value) != (account.value, symbol, str(row["quantity"])):
            continue
        valuation = (owned.get(f"{pointer}/last_price")
                     if row.get("price_is_fresh") is True and row.get("price_source") == "market" else None)
        holdings.append(PremarketHolding(quantity, security, valuation))
    return {item.quantity.id: item for item in holdings if counts[item.quantity.account, item.security] == 1}


@dataclass
class PremarketBrief:
    catalog: EvidenceCatalog
    calendar: dict
    position_count: Fact | None
    position_facts: dict[str, str]
    holdings: dict[str, PremarketHolding]
    references: dict[str, Fact]
    priority_choices: dict[str, str]
    observations: list[Observation]
    checks: list[dict]

    @classmethod
    def from_catalog(cls, catalog: EvidenceCatalog):
        calendars = [row for row in catalog.receipts if row["tool"] == "premarket_corporate_calendar"]
        if len(calendars) != 1:
            raise ValueError("premarket publication needs one owned calendar snapshot")
        calendar_receipt = calendars[0]
        calendar = json.loads(calendar_receipt["result"])
        portfolio = [row for row in catalog.receipts if row["tool"] == _PORTFOLIO_TOOL]
        # The portfolio scan owns the snapshot. Other, possibly older reads
        # cannot establish that the current portfolio is empty.
        count = None
        holding_facts = {}
        holdings = {}
        if len(portfolio) == 1:
            receipt = portfolio[0]
            data = json.loads(receipt["result"]).get("data", {})
            positions = data.get("positions") if isinstance(data, dict) else None
            number = data.get("position_count") if isinstance(data, dict) else None
            if isinstance(positions, list) and type(number) is int and number == len(positions):
                count = next((fact for fact in catalog.facts.values()
                              if fact.receipt_id == receipt["id"] and fact.pointer == "/data/position_count"
                              and fact.value == str(number)), None)
                if count is not None:
                    holdings = _current_holdings(receipt, list(catalog.facts.values()), positions)
                    owners = {holding.quantity.pointer.rsplit("/", 1)[0]: key for key, holding in holdings.items()}
                    holding_facts = {fact.id: owner for fact in catalog.facts.values()
                                     if fact.receipt_id == receipt["id"]
                                     and (owner := owners.get(fact.pointer.rsplit("/", 1)[0])) is not None}
        checks = []
        if not calendar["late"]:
            if count is None or count.value != str(len(holdings)):
                checks.append({"section": "持仓建议", "text": "当前模拟持仓未能核对，持仓建议待补充。",
                               "receipts": [row["id"] for row in portfolio]})
            elif count.value == "0":
                checks.append({"section": "持仓建议", "text": "当前模拟持仓无需调整。",
                               "facts": [count.id]})
        for i, row in enumerate(calendar["coverage"]):
            if row["state"] == "read" or row["category"] not in _COVERAGE_EFFECTS:
                continue
            period = f" · {row['period']}" if row.get("period") else ""
            checks.append({"section": "资料缺口的影响",
                           "text": f"{row['category']}（{row['scope']}{period}）覆盖不完整，{_COVERAGE_EFFECTS[row['category']]}。",
                           "receipts": [calendar_receipt["id"]], "pointer": f"/coverage/{i}"})
        if calendar["state"] in {"sample", "historical"}:
            checks.append({"section": "资料缺口的影响", "text": "缺少当日可核对日历，无法据此判断当日公司事项。",
                           "receipts": [calendar_receipt["id"]], "pointer": "/state"})
        for i, row, reason in issuer_coverage_gaps(calendar):
            checks.append({"section": "资料缺口的影响", "text": f"{row['security']} 的公司事项仍按列表安排处理。{reason}。",
                           "receipts": [calendar_receipt["id"]], "pointer": f"/events/{i}/issuer_confirmation/state"})
        markets = [receipt for receipt in catalog.receipts if receipt["tool"] == "builtin.check_global_markets"]
        market_day = None
        if len(markets) == 1:
            receipt = markets[0]
            data = json.loads(receipt["result"]).get("data")
            closes = data.get("us_index_closes") if isinstance(data, dict) else None
            if isinstance(closes, dict):
                market_day = closes.get("market_date")
            if isinstance(closes, dict) and closes.get("missing_indices"):
                names = "、".join(closes["missing_indices"])
                gap = f"{market_day}（美东）" if market_day else "最近已收市交易日"
                checks.append({"section": "资料缺口的影响",
                               "text": f"Tushare Pro 未能核对{gap}{names}的收盘，无法据此判断美股三大指数收盘方向是否一致。",
                               "receipts": [receipt["id"]], "pointer": "/data/us_index_closes/missing_indices"})
        facts = [fact for fact in catalog.facts.values() if fact.metric != "calendar_coverage" and (
            not fact.metric.startswith("calendar_") or fact.receipt_id == calendar_receipt["id"]
        )]
        references = {f"f{i}": fact for i, fact in enumerate(facts, 1)}
        market_receipt_ids = {markets[0]["id"]} if len(markets) == 1 else set()
        index_closes = [fact for fact in facts if fact.receipt_id in market_receipt_ids
                        and fact.pointer.startswith("/data/us_index_closes/rows/")
                        and fact.metric == "close" and json.loads(fact.scope or "{}").get("price_type") == "regular_close"]
        closed_indices = {fact.entity for fact in index_closes}
        index_quotes = [fact for fact in facts if fact.receipt_id in market_receipt_ids
                        and fact.pointer.startswith("/data/us_index_snapshot/quotes/")
                        and fact.metric == "change_pct" and fact.entity not in closed_indices
                        and (market_day is None or json.loads(fact.scope or "{}").get("market_date") == market_day)]
        index_observations = index_closes + index_quotes
        index_refs = {fact.id for fact in index_observations}
        priority_choices = {ref: _PRIORITIES[fact.metric][0] for ref, fact in references.items() if (
            (fact.metric in _PRIORITIES and fact.metric.startswith("calendar_")) or fact.id in index_refs
            or (fact.id in holdings and not calendar["late"])
        )}
        observations = [
            Observation(id=fact.id, ref=fact.id, type="fact", section="market") for fact in index_observations
        ]
        if count is not None:
            observations.append(Observation(id=count.id, ref=count.id, type="fact", section="positions"))
        return cls(catalog, calendar, count, holding_facts, holdings, references, priority_choices, observations, checks)

    @property
    def required_roles(self):
        return ("positions",) if (
            not self.calendar["late"] and self.position_count is not None and self.position_count.value != "0"
        ) else ()

    def review_receipts(self):
        """Keep issuer excerpts in the saved receipt; send scoped fields to review."""
        rows = []
        for event in self.calendar["events"]:
            row = {key: value for key, value in event.items() if key != "issuer_confirmation"}
            if confirmation := valid_confirmation(event):
                row["issuer_confirmation"] = {
                    **{key: confirmation[key] for key in ("state", "security", "kind", "day", "url", "notice_id")},
                    "page": confirmation["date_evidence"]["page"],
                }
                if amount_text(confirmation):
                    row["issuer_confirmation"]["amount"] = {
                        key: confirmation["amount"][key] for key in ("value", "per_shares", "page")
                    }
            elif isinstance(event.get("issuer_confirmation"), dict):
                state = event["issuer_confirmation"].get("state")
                row["issuer_confirmation"] = {"state": state if isinstance(state, str) and state in GAPS else "unmatched_date"}
            rows.append(row)
        calendar = json.dumps({**self.calendar, "events": rows}, ensure_ascii=False)
        return [{**receipt, "result": calendar} if receipt["tool"] == "premarket_corporate_calendar" else receipt
                for receipt in self.catalog.receipts]

    def payload(self, task):
        return {
            "task": task, "late": self.calendar["late"], "required_roles": self.required_roles,
            **({"calendar_checked_at": self.calendar.get("checked_at")} if self.calendar["late"] else {}),
            "checks": [{"section": check["section"], "text": check["text"]} for check in self.checks],
            "priority_choices": self.priority_choices,
            "risk_choices": {ref: _RISKS[self.references[ref].metric] for ref in self.priority_choices},
            "position_choices": {
                ref: {"holding": holding.label, "has_valuation": holding.valuation is not None,
                      "event_refs": [key for key, event in self.references.items() if self._event_matches(holding, event)]}
                for ref, fact in self.references.items() if (holding := self.holdings.get(fact.id)) is not None
                and not self.calendar["late"]
            },
            **self.catalog.model_table(candidates=self.references),
            "schema": PremarketProposal.model_json_schema(),
        }

    def _event_matches(self, holding: PremarketHolding, fact: Fact) -> bool:
        return (fact.metric.startswith("calendar_") and fact.metric in _PRIORITIES
                and fact.entity == holding.security and fact.value == self.calendar["day"])

    def _position_check(self, holding: PremarketHolding, event: Fact | None = None) -> dict:
        facts = [holding.quantity.id]
        if holding.valuation is None:
            text = "暂缓调整，当前报价待核对。估值和价格预警条件暂无法核实。开盘后核价，再检查持仓风险。"
        else:
            facts.append(holding.valuation.id)
            text = "暂按盘前估值继续观察。开盘后核对有效报价，再评估是否需要调整。"
        if event is not None:
            facts.append(event.id)
            label, action = _PRIORITIES[event.metric]
            if json.loads(event.scope or "{}").get("issuer_confirmation_required") is True:
                text += "先核对发行人公告。"
            text += f"本日关注{label}，{action}。"
        return {"section": "持仓建议", "selection": "position", "holding": holding.quantity.id,
                "text": f"{holding.label} · {text}", "facts": facts}

    def document(self, value):
        # Validate supplemental notes independently so one unusable note
        # cannot discard the selected priorities and account plans.
        notes = value.get("notes") if isinstance(value, dict) else None
        if isinstance(notes, list) and len(notes) <= _MAX_NOTES:
            proposal = PremarketProposal.model_validate({**value, "notes": []})
        else:
            proposal = PremarketProposal.model_validate(value)
            notes = proposal.notes
        accepted = []
        rejected = []
        self.checks = [check for check in self.checks if "selection" not in check]
        recorded_gaps = {check["text"] for check in self.checks if check["section"] == "资料缺口的影响"}
        attention_title = "补验关注事项" if self.calendar["late"] else "今日关注事项"
        for kind, refs, title in (("priority", proposal.priority_refs, attention_title), ("risk", proposal.risk_refs, "风险提示")):
            seen_indices = False
            for i, ref in enumerate(dict.fromkeys(refs), 1):
                if ref not in self.priority_choices:
                    rejected.append(Finding("analysis", "premarket_proposal_rejected", f"{title}缺少本轮可核对的依据",
                                            f"premarket-{kind}-{i}"))
                    continue
                fact = self.references[ref]
                if fact.metric in {"close", "change_pct"}:
                    if seen_indices:
                        continue
                    seen_indices = True
                label, action = _PRIORITIES[fact.metric]
                if self.calendar["late"] and fact.metric in {"close", "change_pct"}:
                    action = "复核开盘后的量价响应，区分实际走势与隔夜情绪线索"
                text = _RISKS[fact.metric] if kind == "risk" else action + "。"
                evidence = [fact.id]
                if fact.metric == "close":
                    change_pointer = fact.pointer.rsplit("/", 1)[0] + "/change_pct"
                    change = next((candidate for candidate in self.references.values()
                                   if candidate.receipt_id == fact.receipt_id and candidate.pointer == change_pointer
                                   and candidate.entity == fact.entity and candidate.observed_at == fact.observed_at
                                   and candidate.metric == "change_pct" and candidate.unit == "%"), None)
                    if change is not None:
                        text = f"{fact.observed_at} 美东交易日涨跌幅 {change.display_value()}%。{text}"
                        evidence.append(change.id)
                if json.loads(fact.scope or "{}").get("issuer_confirmation_required") is True:
                    text = "先核对发行人公告。" + text
                subject = self.holdings[fact.id].label if fact.id in self.holdings else fact.subject
                self.checks.append({"section": title, "text": f"{subject} · {label}。{text}",
                                    "facts": evidence, "selection": kind})
        planned = set()
        for i, plan in enumerate(proposal.position_plans, 1):
            anchor = self.references.get(plan.holding_ref)
            holding = self.holdings.get(anchor.id) if anchor is not None else None
            event = self.references.get(plan.event_ref) if plan.event_ref else None
            if (self.calendar["late"] or holding is None or holding.quantity.id in planned
                    or (plan.action == "observe" and plan.event_ref is not None)
                    or (plan.action == "review_event" and (event is None or not self._event_matches(holding, event)))):
                rejected.append(Finding("analysis", "premarket_proposal_rejected", "持仓建议的账户、标的或事项依据无法核对",
                                        f"premarket-position-{i}"))
                continue
            self.checks.append(self._position_check(holding, event))
            planned.add(holding.quantity.id)
        priority_facts = {check["facts"][0] for check in self.checks if check.get("selection") == "priority"}
        for i, raw_note in enumerate(notes, 1):
            item_id = f"premarket-note-{i}"
            try:
                if isinstance(raw_note, dict) and "text" in raw_note:
                    note = PremarketNote.model_validate(raw_note)
                else:
                    note = PremarketConditionalNote.model_validate(raw_note).as_note()
            except ValueError:
                rejected.append(Finding("analysis", "premarket_proposal_rejected", "补充研判缺少可核对的正文或依据", item_id))
                continue
            if note.text.strip() in recorded_gaps:
                rejected.append(Finding("analysis", "premarket_proposal_rejected", "补充研判重复已列出的资料缺口", item_id))
                continue
            if _INTERNAL_REF.search(note.text):
                rejected.append(Finding("analysis", "premarket_proposal_rejected", "补充研判正文含内部引用编号", item_id))
                continue
            if (note.role == "positions" and note.role not in self.required_roles) or not all(
                ref in self.references for ref in note.refs
            ):
                rejected.append(Finding("analysis", "premarket_proposal_rejected", "盘前研判的适用范围或依据无法核对", item_id))
                continue
            facts = [self.references[ref] for ref in note.refs]
            if note.role == "priority" and priority_facts.isdisjoint(fact.id for fact in facts):
                rejected.append(Finding("analysis", "premarket_proposal_rejected", "关注研判缺少已选的事项依据", item_id))
                continue
            if note.role == "positions":
                anchors = {self.position_facts[fact.id] for fact in facts if fact.id in self.position_facts}
                holding = self.holdings[next(iter(anchors))] if len(anchors) == 1 else None
                if holding is None or any(fact.metric.startswith("calendar_") and not self._event_matches(holding, fact)
                                          for fact in facts):
                    rejected.append(Finding("analysis", "premarket_proposal_rejected", "持仓研判缺少对应账户和标的的依据", item_id))
                    continue
            accepted.append(Inference(id=item_id, section=_SECTIONS[note.role], type="inference", text=note.text,
                                      refs=[self.catalog.model_references[fact.id] for fact in facts]))
        items = [*self.observations, *(item for section in _SECTIONS.values() for item in accepted if item.section == section)]
        return ReportDocument(schema_version=1, items=items), rejected

    def missing(self, inferences):
        sections = {item.section for item in inferences}
        findings = []
        checked = {check["holding"] for check in self.checks if check.get("selection") == "position"}
        if not self.calendar["late"]:
            for key, holding in self.holdings.items():
                if key not in checked and holding.valuation is None:
                    self.checks.append(self._position_check(holding))
                    checked.add(key)
        if not self.calendar["late"] and set(self.holdings) - checked:
            findings.append(Finding("report", "premarket_judgment_missing", "部分持仓建议尚未通过核验"))
        if not any(check.get("selection") == "priority" for check in self.checks):
            findings.append(Finding("report", "premarket_judgment_missing", "关注事项尚未通过核验"))
        if "risk_actions" not in sections and not any(check.get("selection") == "risk" for check in self.checks):
            findings.append(Finding("report", "premarket_judgment_missing", "风险提示尚未通过核验"))
        if not self.calendar["late"] and (self.position_count is None or self.position_count.value != str(len(self.holdings))):
            findings.append(Finding("data", "premarket_holdings_unavailable", "当前模拟持仓未能核对"))
        if (self.calendar["state"] in {"sample", "historical"} or
                any(row["state"] != "read" for row in self.calendar["coverage"]) or
                next(issuer_coverage_gaps(self.calendar), None) is not None):
            findings.append(Finding("data", "premarket_calendar_incomplete", "盘前日历仍有覆盖缺口，详情见持仓与自选日历。"))
        if any(check.get("pointer") == "/data/us_index_closes/missing_indices" for check in self.checks):
            findings.append(Finding("data", "premarket_us_closes_incomplete", "Tushare Pro 美股日线收盘仍有覆盖缺口。"))
        return findings

    def render(self, document, rendered, findings):
        sections = {}
        for check in self.checks:
            sections.setdefault(check["section"], []).append(check["text"])
        title = "补验关注事项" if self.calendar["late"] else "今日关注事项"
        front_sections = {"assessment": title, "risk_actions": "风险提示"}
        other_items = []
        for item in document.items:
            if isinstance(item, Inference) and item.section in front_sections and item.id in rendered:
                sections.setdefault(front_sections[item.section], []).append(rendered[item.id])
            else:
                other_items.append(item)
        labels = {**_LABELS, "plan": "补充持仓研判"} if "持仓建议" in sections else _LABELS
        front = {name: sections.pop(name) for name in (title, "风险提示") if name in sections}
        parts = ["## " + name + "\n\n" + "\n".join("- " + line for line in rows) for name, rows in front.items()]
        parts.append(render_document(document.model_copy(update={"items": other_items}), rendered, findings, labels=labels))
        parts.extend("## " + name + "\n\n" + "\n".join("- " + line for line in rows)
                     for name, rows in sections.items())
        return "\n\n".join(part for part in parts if part)

    def coverage_text(self, document, rendered):
        return self.render(document, rendered, []) + "\n\n" + render_corporate_calendar(self.calendar)

    @property
    def coverage_task(self) -> str:
        # Runtime checks bind account plans and known source limitations to their receipts.
        day = self.calendar["day"]
        focus = "带日期的补验关注事项和风险回顾" if self.calendar["late"] else "今日关注事项和风险提示"
        return f"在 {day} 的盘前简报中提供{focus}。"
