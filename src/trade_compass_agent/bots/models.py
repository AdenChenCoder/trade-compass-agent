"""Versioned Bot contracts shared by UI, tools, workers and CLI."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_serializer, model_validator

from trade_compass_agent.domain import AccountKind


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class Capabilities(Contract):
    market_data: bool = True
    web_research: bool = True
    quantitative_research: bool = True
    private_memory: bool = True
    portfolio_readonly: bool = False
    watchlists_and_catalysts: bool = False
    signal_evaluations: bool = False
    pdf_filing_evidence: bool = False
    experimental_lab: bool = False
    # Additional tools require a reviewed execution adapter, not an arbitrary name.


def primary_capabilities() -> Capabilities:
    return Capabilities(
        market_data=True,
        web_research=True,
        quantitative_research=True,
        private_memory=True,
        portfolio_readonly=True,
        watchlists_and_catalysts=True,
        signal_evaluations=True,
        pdf_filing_evidence=True,
        experimental_lab=True,
    )


class Budget(Contract):
    """Retain the legacy settings format. run_seconds only bounds explicitly approved delegations."""

    runs_per_day: int = Field(24, ge=1, le=200)
    run_seconds: int = Field(900, ge=10, le=900)
    tool_calls: int = Field(20, ge=1, le=100)
    continuation_limit: int = Field(4, ge=0, le=20)


class BotSpec(Contract):
    schema_version: Literal[1] = 1
    name: str = Field(min_length=1, max_length=80)
    instructions: str = Field(min_length=1, max_length=12000)
    capabilities: Capabilities = Field(default_factory=Capabilities)
    budget: Budget = Field(default_factory=Budget)
    autonomy_enabled: bool = True

    @field_validator("name", "instructions")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("内容不能为空白")
        return value.strip()


PRIMARY_BOT_SPEC = BotSpec(
    name="罗盘幕僚",
    instructions="作为我的投资幕僚，持续关注持仓、自选、策略笔记和待办事项；用权威证据核实观点，无实质变化时不打扰，需要我拍板或主账户调仓时生成带依据与期限的确认卡片或订单卡片。",
    capabilities=primary_capabilities(),
)


class CreateBot(BotSpec):
    request_id: str = Field(min_length=8, max_length=128)


class UpdateBot(BotSpec):
    expected_revision: int = Field(ge=1)
    request_id: str = Field(min_length=8, max_length=128)


class SourceInput(Contract):
    name: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=3000000)
    media_type: Literal["text/plain", "text/markdown", "application/pdf", "image/png", "image/jpeg", "image/webp"] = "text/plain"
    collection: str = Field("notes", pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    logical_id: str = Field(default="", max_length=128)


class TaskContext(Contract):
    job_id: str = Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$")
    run_id: str = Field(min_length=1, max_length=200, pattern=r"^[a-zA-Z0-9_-]+$")
    step_id: str = Field(min_length=1, max_length=200)


class WorkflowAssignment(Contract):
    request_id: str = Field(min_length=8, max_length=128)
    expected_revision: int = Field(ge=0)
    bot_id: str | None = Field(default=None, min_length=1, max_length=100)


class WorkflowResearchAction(Contract):
    kind: Literal["finish_work", "ask_user", "continue_work", "wait"]
    text: str = Field(default="", max_length=30000)
    question: str = Field(default="", max_length=4000)
    choices: list[str] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def validate_outcome(self):
        if self.kind == "ask_user" and not self.question.strip():
            raise ValueError("需要具体的问题")
        if self.kind == "finish_work" and not self.text.strip():
            raise ValueError("完成研究需要研究正文")
        return self


DelegationDataQuotes = Annotated[list[Annotated[str, Field(min_length=1, max_length=160)]], Field(max_length=6)]


class DelegationResearchAction(WorkflowResearchAction):
    kind: Literal["finish_work", "ask_user"]
    requested_data_quotes: DelegationDataQuotes = Field(default_factory=list,
        description="仅 ask_user 时填写。逐字摘录当前用户委托中尚无法核实的数据项，每项取最短完整片段。仅在委托原话里选择，不复制资料原文、不改写。")


class QuestionReply(Contract):
    attention_id: str = Field(min_length=1, max_length=100)
    expected_revision: int = Field(ge=1)


class SpecialistMention(Contract):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    start: int = Field(ge=0, lt=50000)


class MessageInput(Contract):
    request_id: str = Field(min_length=8, max_length=128)
    content: str = Field(min_length=1, max_length=50000)
    sources: list[SourceInput] = Field(default_factory=list, max_length=10)
    work_id: str | None = None
    expected_work_revision: int | None = Field(default=None, ge=1)
    task_context: TaskContext | None = None
    reply_to_question: QuestionReply | None = None
    specialist_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")

    specialist_mentions: list[SpecialistMention] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_question_reply(self):
        if self.reply_to_question is not None:
            if self.work_id is not None or self.expected_work_revision is not None:
                raise ValueError("回复问题时由原问题确定工作")
            if not self.content.strip():
                raise ValueError("需要具体的答复")
        if self.specialist_id and self.specialist_mentions:
            raise ValueError("请使用一种 Bot 点名格式")
        has_specialist = bool(self.specialist_id or self.specialist_mentions)
        if has_specialist and (
            self.work_id is not None or self.expected_work_revision is not None
            or self.task_context is not None or self.reply_to_question is not None
        ):
            raise ValueError("请在牛来的对话中另发一条消息来点名专员")
        if has_specialist and not self.content.strip():
            raise ValueError("请填写要交给专员的话")
        return self


class Trigger(Contract):
    kind: Literal["source_changed", "daily", "weekly", "once"]
    collection: str = Field("notes", pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    time: str = Field("16:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    weekday: int = Field(4, ge=0, le=6)
    timezone: str = "Asia/Shanghai"
    at: datetime | None = None

    @model_validator(mode="after")
    def validate_time(self):
        ZoneInfo(self.timezone)
        if self.kind == "once" and (self.at is None or self.at.tzinfo is None):
            raise ValueError("一次跟进需要包含时区的时间")
        return self


class PriceTrigger(Contract):
    kind: Literal["price_condition"]
    symbol: str = Field(pattern=r"^[0-9]{6}$")
    comparison: Literal["price_above", "price_below"] = Field(
        description="price_above: 大于或等于；price_below: 小于或等于"
    )
    threshold: float = Field(gt=0, allow_inf_nan=False)


class PullbackWatch(Contract):
    kind: Literal["pullback"]
    floor: float = Field(gt=0, allow_inf_nan=False)
    ceiling: float = Field(gt=0, allow_inf_nan=False)
    floor_basis: Literal["low", "close"] = "low"
    confirmation_bars: int = Field(1, ge=1, le=10, description="触达之后收在区间上方的连续完整分钟数")

    @model_validator(mode="after")
    def ordered(self):
        if self.floor >= self.ceiling:
            raise ValueError("回踩区间下沿必须小于上沿")
        return self


class BreakoutWatch(Contract):
    kind: Literal["breakout"]
    threshold: float = Field(gt=0, allow_inf_nan=False)
    confirmation_bars: int = Field(2, ge=1, le=10, description="连续收在价位上方的完整分钟数")
    min_volume_ratio: float | None = Field(None, gt=1, allow_inf_nan=False, description="要求放量时必填，采用此前三个交易日同分钟平均成交量")


IntradayWatchRule = Annotated[PullbackWatch | BreakoutWatch, Field(discriminator="kind")]


class IntradayWatch(Contract):
    symbol: str = Field(pattern=r"^[0-9]{6}$")
    user_quote: str = Field(min_length=3, max_length=4000, description="逐字引用本轮交办里包含证券代码和价位的原话。")
    rules: list[IntradayWatchRule] = Field(min_length=1, max_length=2)
    expires_at: datetime | None = None

    def registration_identity(self):
        # Independent conditions run by kind. Keep the original order and quote for display.
        identity = self.model_dump(mode="json", exclude={"user_quote"})
        identity["rules"].sort(key=lambda rule: rule["kind"])
        if self.expires_at is not None:
            identity["expires_at"] = self.expires_at.astimezone(timezone.utc).isoformat()
        return identity

    @model_validator(mode="after")
    def distinct_rules(self):
        if len({rule.kind for rule in self.rules}) != len(self.rules):
            raise ValueError("同一盯盘任务内的条件类型不得重复")
        if self.expires_at is not None and self.expires_at.utcoffset() is None:
            raise ValueError("盯盘截止时间需要时区")
        return self


class AnnouncementTrigger(Contract):
    kind: Literal["announcement"]
    symbol: str = Field(pattern=r"^[0-9]{6}$")


class HoldingAnnouncementsTrigger(Contract):
    kind: Literal["holding_announcements"]
    account: AccountKind | None = Field(default=None, description="空值表示全部本机模拟账户")
    review_documents: bool = Field(False, description="明确授权读取公告正文并在回放核对重要性")

    @model_serializer(mode="wrap")
    def compact_scope(self, serialize):
        scope = serialize(self)
        if not self.review_documents:
            scope.pop("review_documents", None)
        return scope


class HoldingSuspensionTrigger(Contract):
    kind: Literal["holding_suspension"]
    account: AccountKind | None = Field(default=None, description="空值表示全部本机模拟账户")


class WorkEventsTrigger(Contract):
    kind: Literal["work_events"]
    work_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    symbols: list[str] = Field(default_factory=list, max_length=20)
    lab_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")

    @model_validator(mode="after")
    def validate_scope(self):
        if bool(self.symbols) == bool(self.lab_id):
            raise ValueError("工作订阅需要证券清单或关联实验仓的当前持仓")
        if len(set(self.symbols)) != len(self.symbols) or any(
            len(symbol) != 6 or not symbol.isascii() or not symbol.isdigit() for symbol in self.symbols
        ):
            raise ValueError("证券清单需要不重复的六位代码")
        return self


class SignalReviewTrigger(Contract):
    kind: Literal["signal_review"]
    symbol: str | None = Field(default=None, pattern=r"^[0-9]{6}$")
    horizons: list[Literal[1, 3, 5]] = Field(default_factory=lambda: [1, 3, 5], min_length=1, max_length=3)

    @field_validator("horizons")
    @classmethod
    def ordered_horizons(cls, value):
        if len(value) != len(set(value)):
            raise ValueError("观察周期需要互不重复")
        return sorted(value)


class CloseReviewTrigger(Contract):
    kind: Literal["close_review"]


class AccountDrawdownTrigger(Contract):
    kind: Literal["account_drawdown"]
    account: AccountKind
    threshold_pct: float = Field(gt=0, le=100, allow_inf_nan=False, description="正数百分比，例如 5 表示从观察期间净值峰值回撤 5%")


class HoldingStopTrigger(Contract):
    kind: Literal["holding_stop"]
    account: AccountKind
    symbol: str = Field(pattern=r"^[0-9]{6}$")
    stop_price: float = Field(gt=0, allow_inf_nan=False, description="持仓的止损观察价，单位人民币元")


RiskTrigger = AccountDrawdownTrigger | HoldingStopTrigger


class HoldingObservationPair(Contract):
    kind: Literal["holdings_and_drawdown"]
    announcement_account: AccountKind | None
    review_documents: bool
    drawdown_account: AccountKind | None
    drawdown_pct: float | None = Field(gt=0, le=100, allow_inf_nan=False)


class ResponsibilitySpec(Contract):
    objective: str = Field(min_length=1, max_length=8000)
    trigger: Trigger | PriceTrigger | AnnouncementTrigger | HoldingAnnouncementsTrigger | HoldingSuspensionTrigger | WorkEventsTrigger | SignalReviewTrigger | CloseReviewTrigger | RiskTrigger
    notify_when: Literal["material_change", "every_result"] = "material_change"

    @model_validator(mode="after")
    def close_review_delivery(self):
        if isinstance(self.trigger, CloseReviewTrigger) and self.notify_when != "material_change":
            raise ValueError("收盘复查只在判断变化时更新")
        return self


class ResponsibilityInput(ResponsibilitySpec):
    request_id: str = Field(min_length=8, max_length=128)


class PriceAlertChange(Contract):
    request_id: str = Field(min_length=8, max_length=128)
    expected_revision: int = Field(ge=1)
    action: Literal["request", "revoke"]


class PriceAnalysisChange(PriceAlertChange):
    expected_generation: int = Field(ge=0)


class PriceObservationApproval(Contract):
    responsibility_id: str
    responsibility_revision: int
    bot_revision: int
    condition: PriceTrigger
    objective: str
    window_start: str
    window_end: str
    valid_records: int
    hits: int


class PriceAlertApproval(PriceObservationApproval):
    price_alert: Literal[True] = True


class PriceAnalysisApproval(PriceObservationApproval):
    price_analysis: Literal[True] = True
    generation: int


class AnnouncementAlertApproval(Contract):
    announcement_alert: Literal[True] = True
    responsibility_id: str
    responsibility_revision: int
    alert_revision: int
    bot_revision: int
    condition: HoldingAnnouncementsTrigger
    window_start: str
    window_end: str
    reviewed: int
    would_alert: int


class RiskAlertApproval(Contract):
    risk_alert: Literal[True] = True
    responsibility_id: str
    responsibility_revision: int
    bot_revision: int
    condition: RiskTrigger
    account_name: str
    objective: str
    window_start: str
    window_end: str
    valid_records: int
    hits: int


class SuspensionAlertApproval(Contract):
    suspension_alert: Literal[True] = True
    responsibility_id: str
    responsibility_revision: int
    bot_revision: int
    condition: HoldingSuspensionTrigger
    objective: str
    window_start: str
    window_end: str
    valid_records: int
    hits: int


class ControlInput(Contract):
    request_id: str = Field(min_length=8, max_length=128)
    expected_revision: int = Field(ge=1)
    action: Literal[
        "pause_autonomy",
        "resume_autonomy",
        "pause_all",
        "resume_all",
        "archive",
        "restore",
        "stop_work",
        "resume_work",
        "retry_model",
        "end_responsibility",
        "set_primary",
        "archive_lab",
    ]
    target_id: str | None = None


class DecisionAttachment(Contract):
    kind: Literal["standing_decision", "do_not_do"] = "standing_decision"
    scope_type: Literal["global", "symbol", "responsibility", "action_category", "attention_key"] = "global"
    scope_value: str = Field(default="", max_length=160)
    user_quote: str = Field(min_length=1, max_length=2000)


class ResolveAttentionInput(Contract):
    request_id: str = Field(min_length=8, max_length=128)
    expected_revision: int = Field(ge=1)
    decision: Literal["answer", "approve", "reject", "modify", "withdraw", "retry_skill"] = "answer"
    answer: str = Field(default="", max_length=20000)
    quantity: int | None = Field(default=None, gt=0, le=100_000_000)
    price_min: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    price_max: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    expires_at: datetime | None = None
    record_decision: DecisionAttachment | None = None

    @model_validator(mode="after")
    def validate_resolution(self):
        if self.decision == "answer" and not self.answer.strip():
            raise ValueError("需要具体的答复")
        if self.decision == "retry_skill" and (self.answer or any(value is not None for value in (
            self.quantity, self.price_min, self.price_max, self.expires_at, self.record_decision,
        ))):
            raise ValueError("重试保存仅使用你原先同意的内容")
        if self.decision == "modify":
            if (self.price_min is None) != (self.price_max is None):
                raise ValueError("修改价格区间时须同时提供下限和上限")
            if self.price_min is not None and self.price_max is not None and self.price_min > self.price_max:
                raise ValueError("价格区间下限不能高于上限")
            if self.quantity is None and self.price_min is None and self.expires_at is None:
                raise ValueError("修改订单至少需要调整股数、价格区间或截止时间之一")
        return self


ResolveInput = ResolveAttentionInput


class MemoryInput(Contract):
    request_id: str = Field(min_length=8, max_length=128)
    content: str = Field(min_length=1, max_length=4000)
    expected_revision: int | None = Field(default=None, ge=1)
    pinned: bool = True


class RevisionCommand(Contract):
    request_id: str = Field(min_length=8, max_length=128)
    expected_revision: int = Field(ge=1)


class Claim(Contract):
    id: str = Field(min_length=1, max_length=80)
    statement: str = Field(min_length=1, max_length=4000)
    source_id: str
    quote: str = Field(min_length=1, max_length=4000)
    conditions: list[str] = Field(default_factory=list, max_length=30)
    risks: list[str] = Field(default_factory=list, max_length=30)
    testability: Literal["quantifiable", "needs_definition", "source_check", "unsupported"]
    assessment: Literal["supported", "contradicted", "insufficient", "not_testable"]
    reason: str = Field(min_length=1, max_length=4000)
    experiment_ids: list[str] = Field(default_factory=list, max_length=30)


class StudyDocument(Contract):
    schema_version: Literal[1] = 1
    title: str = Field(min_length=1, max_length=200)
    claims: list[Claim] = Field(min_length=1, max_length=100)
    assumptions: list[str] = Field(default_factory=list, max_length=100)
    limitations: list[str] = Field(default_factory=list, max_length=100)
    change_reason: str = Field(default="", max_length=4000)


class OrderDraft(Contract):
    account: Literal["short_stock", "etf_rotation", "mid_term", "long_term", "mixed"] = "short_stock"
    symbol: str = Field(pattern=r"^[0-9]{6}$")
    name: str = Field(default="", max_length=80)
    side: Literal["buy", "sell"]
    quantity: int = Field(gt=0, le=100_000_000)
    price_min: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    price_max: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    expires_at: datetime | None = None
    rationale: str = Field(min_length=1, max_length=4000)
    risks: list[str] = Field(default_factory=list, max_length=20)
    evidence_refs: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("rationale")
    @classmethod
    def nonblank_rationale(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("订单理由不能为空白")
        return value.strip()

    @model_validator(mode="after")
    def validate_band(self):
        if (self.price_min is None) != (self.price_max is None):
            raise ValueError("自定义价格区间须同时给出下限和上限")
        if self.price_min is not None and self.price_max is not None and self.price_min > self.price_max:
            raise ValueError("价格区间下限不能高于上限")
        return self


CloseObservationRef = Annotated[str, Field(pattern=r"^observation-[a-f0-9]{16}$")]


class CloseJudgment(Contract):
    assessment: Literal["supported", "contradicted", "mixed", "insufficient"]
    supporting: list[CloseObservationRef] = Field(default_factory=list, max_length=4, description="本次可引用的观察中支持命题的编号")
    counterevidence: list[CloseObservationRef] = Field(default_factory=list, max_length=4, description="本次可引用的观察中反对命题的编号")
    unknowns: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def validate_basis(self):
        if any(not value.strip() for value in self.unknowns):
            raise ValueError("待核实事项不能为空白")
        refs = self.supporting + self.counterevidence
        if len(set(refs)) != len(refs):
            raise ValueError("不能多次引用同一观察")
        if self.assessment in {"supported", "mixed"} and not self.supporting:
            raise ValueError("需要说明支持依据")
        if self.assessment in {"contradicted", "mixed"} and not self.counterevidence:
            raise ValueError("需要说明反证")
        if self.assessment == "insufficient" and not self.unknowns:
            raise ValueError("证据不足时需要明确待核实事项")
        return self


ReviewTime = Annotated[str, Field(pattern=r"^(?:0[9]|1[0-8]):[0-5][0-9]$")]
UserMessageIds = Annotated[list[Annotated[str, Field(pattern=r"^(?:input:)?[0-9a-f]{32}$")]], Field(max_length=8)]


ReviewInterval = Annotated[int, Field(ge=1, le=20)]


class ResearchTracking(Contract):
    quote: str = Field(min_length=1, max_length=400, description="逐字摘录原话里明确交办持续研究的部分")
    review_time: ReviewTime = Field(default="15:30", description="沪深交易日的复查时间，上海时间 HH:MM")
    interval_sessions: ReviewInterval = 1
    sessions: int | None = Field(default=None, ge=1, le=20, description="若有明确期限，从首轮之后计算的交易日复查次数")


class FollowUpOffer(Contract):
    subject: str = Field(min_length=1, max_length=160, description="用户消息中出现的确切证券、主题或材料名称")
    sessions: int | None = Field(default=None, ge=1, le=10, description="若建议有限跟踪，首轮之后复查的交易日数；一次性研究留空")
    review_time: ReviewTime = "15:30"
    interval_sessions: ReviewInterval = 1


class ResearchReviewFocus(Contract):
    checks: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2400)]
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1400)]


class WorkReference(Contract):
    quote: str | None = Field(default=None, min_length=1, max_length=160, description="只摘录用户本轮指明这项工作的名称或主题原词，不要包含修改要求")
    revision: int = Field(ge=1)


class Action(Contract):
    kind: Literal[
        "reply",
        "start_work",
        "offer_follow_up",
        "accept_follow_up",
        "continue_work",
        "revise_work",
        "stop_work",
        "ask_user",
        "propose_order",
        "schedule_wakeup",
        "watch_intraday",
        "publish_finding",
        "finish_work",
        "wait",
        "create_responsibility",
        "propose_rules",
        "propose_skill",
        "remember",
    ]
    text: str = Field(default="", max_length=30000)
    work_id: str | None = None
    title: str = Field(default="", max_length=200)
    objective: str = Field(default="", max_length=10000)
    question: str = Field(default="", max_length=4000)
    choices: list[str] = Field(default_factory=list, max_length=8)
    uncertainty: str = Field(default="", max_length=2000)
    dedupe_key: str = Field(default="", max_length=160)
    expires_at: datetime | None = None
    wake_at: datetime | None = None
    study: StudyDocument | None = None
    judgment: CloseJudgment | None = None
    order: OrderDraft | None = None
    responsibility: ResponsibilitySpec | None = Field(
        default=None, description="kind=create_responsibility 时填写。长期目标和触发条件放在此对象的 objective 和 trigger 字段。"
    )
    previous_rule: str | None = Field(default=None, max_length=20000, description="修改时逐字引用一条原规则。新增时留空。")
    proposed_rules: str | None = Field(default=None, max_length=20000, description="仅一条规则的拟议内容。不可整篇替换。")
    material_change: bool = True
    memory_source_id: str | None = None
    memory_quote: str = Field(default="", max_length=4000)
    requested_data_quotes: DelegationDataQuotes = Field(default_factory=list)
    intraday_watch: IntradayWatch | None = None
    tracking: ResearchTracking | None = Field(default=None, description="明确交办的持续只读研究。仅 start_work 时提交。")
    next_review_focus: ResearchReviewFocus | None = Field(default=None, description="仅在完成持续研究一轮且有新证据时，提交下一轮检查重点及调整依据。")
    offered_research: FollowUpOffer | None = Field(default=None, description="仅 offer_follow_up 时提交")
    related_inputs: UserMessageIds = Field(default_factory=list, description="仅 start_work 或 offer_follow_up 可填写依赖的较早用户消息 ID，取自 recent_conversation。普通 reply 省略此字段。")
    work_reference: WorkReference | None = Field(default=None, description="修改或停止工作时填写该工作的当前版本")

    @model_serializer(mode="wrap")
    def preserve_action_shape(self, serialize):
        action = serialize(self)
        if not self.requested_data_quotes:
            action.pop("requested_data_quotes", None)
        if self.intraday_watch is None:
            action.pop("intraday_watch", None)
        if self.tracking is None:
            action.pop("tracking", None)
        if self.next_review_focus is None:
            action.pop("next_review_focus", None)
        if self.offered_research is None:
            action.pop("offered_research", None)
        if self.work_reference is None:
            action.pop("work_reference", None)
        if not self.related_inputs:
            action.pop("related_inputs", None)
        return action

    @model_validator(mode="after")
    def validate_action(self):
        if self.kind == "reply" and not self.text.strip():
            raise ValueError("直接回答需要正文")
        if self.kind == "start_work" and not (self.title.strip() and self.objective.strip()):
            raise ValueError("工作需要标题和目标")
        if self.next_review_focus is not None and self.kind != "finish_work":
            raise ValueError("下一轮检查重点随本轮完成结果提交")
        if self.tracking is not None and self.kind != "start_work":
            raise ValueError("持续研究须先接手工作")
        if self.kind == "offer_follow_up" and not (self.offered_research and self.title.strip() and self.objective.strip()):
            raise ValueError("跟进建议需要对象、标题和研究范围")
        if self.offered_research and self.kind != "offer_follow_up":
            raise ValueError("研究建议需要独立提交")
        if self.related_inputs and self.kind not in {"start_work", "offer_follow_up"}:
            raise ValueError("前文引用用于交办或建议")
        if self.work_reference and self.kind not in {"revise_work", "stop_work"}:
            raise ValueError("工作引用仅用于修改或停止已有工作")
        if self.kind == "revise_work" and self.work_reference and not self.work_reference.quote:
            raise ValueError("修改工作需要引用用户使用的称呼")
        if self.kind == "stop_work" and (not self.work_id or self.work_reference is None or self.study or self.order):
            raise ValueError("停止工作需要工作编号及当前版本")
        if (self.kind == "watch_intraday") != (self.intraday_watch is not None):
            raise ValueError("只有盘中盯盘动作可以提交观察条件")
        if self.kind == "watch_intraday" and (self.work_id or self.study or self.order):
            raise ValueError("盘中盯盘只允许登记只读观察")
        if self.kind == "ask_user" and not self.question.strip():
            raise ValueError("需要具体的问题")
        if self.requested_data_quotes and self.kind != "ask_user":
            raise ValueError("待核实的数据项只用于请求补充资料")
        if self.kind == "propose_order" and self.order is None:
            raise ValueError("需要结构化订单卡片内容")
        if self.kind == "schedule_wakeup":
            if self.wake_at is None or self.wake_at.tzinfo is None:
                raise ValueError("跟进时间需要时区")
            if self.study is not None:
                raise ValueError("安排跟进和交付研究成果需要分别提交")
        if self.kind == "remember" and not (self.memory_source_id and self.memory_quote.strip()):
            raise ValueError("记忆需要用户原话和来源")
        if self.kind == "propose_rules" and not (self.proposed_rules or "").strip():
            raise ValueError("请提交一条非空规则")
        if self.kind == "create_responsibility" and self.responsibility is None:
            raise ValueError("需要结构化职责")
        return self
