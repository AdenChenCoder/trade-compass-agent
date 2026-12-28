export const conversationWarnings = {
  missing_message: '主对话缺少已保存的消息，请恢复记录后再发送。',
  unreadable_message: '主对话暂时无法读取，请恢复记录后再发送。',
};

export type OrderCard = {
  account: string;
  account_name?: string;
  symbol: string;
  name: string;
  side: 'buy' | 'sell';
  quantity: number;
  price_min: number;
  price_max: number;
  reference_price: number;
  reference_price_source: string;
  reference_price_as_of: string;
  expires_at: string;
  risks: string[];
};

export type SecurityQuantityUnit = '股' | '份';

export function formatSecurityQuantity(quantity: number, unit?: SecurityQuantityUnit) {
  return unit ? `${quantity} ${unit}` : String(quantity);
}

export type ScheduledTrigger = {
  kind: 'source_changed' | 'daily' | 'weekly' | 'once';
  collection: string;
  time: string;
  weekday: number;
  timezone: string;
  at?: string | null;
};

export type PriceTrigger = {
  kind: 'price_condition';
  symbol: string;
  comparison: 'price_above' | 'price_below';
  threshold: number;
};

export type AnnouncementTrigger = { kind: 'announcement'; symbol: string };
export type HoldingAnnouncementsTrigger = {
  kind: 'holding_announcements';
  account?: 'short_stock' | 'mid_term' | 'long_term' | 'etf_rotation' | 'mixed' | null;
  review_documents?: boolean;
};
export type WorkEventsTrigger = { kind: 'work_events'; work_id: string; symbols: string[]; lab_id?: string | null };
export type HoldingSuspensionTrigger = { kind: 'holding_suspension'; account?: keyof typeof botAccountLabels | null };
export type SuspensionEvidence = { starts_at: string; ends_at: string | null; source_url: string };
export type SignalReviewTrigger = { kind: 'signal_review'; symbol?: string | null; horizons: (1 | 3 | 5)[] };
export type CloseReviewTrigger = { kind: 'close_review' };
export type CloseReviewWork = { day: string; state: string; version: number | null };

export function closeWorkLabel(review?: CloseReviewWork) {
  if (review?.state === 'incomplete') return '依据待核实';
  if (review?.state === 'missed') return '已错过复查';
  if (review?.version) return `判断第 ${review.version} 版`;
  return undefined;
}

const intradayWatchLabels = {
  awaiting_data: '等待行情',
  quote_gap: '行情待恢复',
  volume_gap: '量能待核验',
  watching: '盘中盯盘',
};
export type IntradayWatchStatus = keyof typeof intradayWatchLabels;

export function workOutcomeLabel(work: { state: string; evidence_state?: string; close_review?: CloseReviewWork; next_review_at?: string; intraday_watch_status?: IntradayWatchStatus }) {
  if (work.state === 'waiting_source' && work.intraday_watch_status) {
    return intradayWatchLabels[work.intraday_watch_status];
  }

  if (work.state === 'waiting_source' && work.next_review_at) return '等待下次复查';
  return closeWorkLabel(work.close_review)
    ?? (work.state === 'completed' && work.evidence_state === 'partial' ? '部分待核实' : undefined);
}
export type RiskTrigger =
  | { kind: 'account_drawdown'; account: keyof typeof botAccountLabels; threshold_pct: number }
  | { kind: 'holding_stop'; account: keyof typeof botAccountLabels; symbol: string; stop_price: number };
export type ResponsibilityTrigger = ScheduledTrigger | PriceTrigger | AnnouncementTrigger | HoldingAnnouncementsTrigger | HoldingSuspensionTrigger | WorkEventsTrigger | SignalReviewTrigger | CloseReviewTrigger | RiskTrigger;

export const botAccountLabels = { short_stock: '短线股票', mid_term: '中线', long_term: '长线', etf_rotation: 'ETF 轮动', mixed: '综合' };

export const shanghaiTime = (value: string) => new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit',
}).format(new Date(value));

export function triggerLabel(trigger: ResponsibilityTrigger) {
  if (trigger.kind === 'price_condition') {
    return `${trigger.symbol} ${trigger.comparison === 'price_above' ? '≥' : '≤'} ¥${trigger.threshold}`;
  }
  if (trigger.kind === 'announcement') return `${trigger.symbol} · 新增公告`;
  if (trigger.kind === 'holding_announcements') {
    return `${trigger.account ? botAccountLabels[trigger.account] : '全部模拟账户'} · 持仓公告`;
  }
  if (trigger.kind === 'holding_suspension') return `${trigger.account ? botAccountLabels[trigger.account] : '全部模拟账户'} · 持仓停牌`;
  if (trigger.kind === 'work_events') return `工作订阅 · ${trigger.lab_id ? '关联实验仓持仓' : trigger.symbols.join('、')}`;
  if (trigger.kind === 'signal_review') return `${trigger.symbol ?? '全部证券'} · ${trigger.horizons.join('、')} 个交易日信号复盘`;
  if (trigger.kind === 'close_review') return '交易日 15:15 后 · 收盘复查';
  if (trigger.kind === 'account_drawdown') return `净值回撤 ≥ ${trigger.threshold_pct}%`;
  if (trigger.kind === 'holding_stop') return `${trigger.symbol} 持仓价 ≤ ¥${trigger.stop_price}`;
  if (trigger.kind === 'source_changed') return '笔记更新时';
  if (trigger.kind === 'once' && trigger.at) return shanghaiTime(trigger.at);
  const period = trigger.kind === 'weekly' ? `每周${['一', '二', '三', '四', '五', '六', '日'][trigger.weekday]}` : '每天';
  return `${period} ${trigger.time} · ${trigger.timezone}`;
}

export type ResponsibilityDraft = {
  objective: string;
  notify_when: string;
  trigger: ResponsibilityTrigger;
  risk_scope?: { account_name: string };
};
export type RulesDraft = { version: string; before: string; after: string };
export type PriceAlertApproval = {
  price_alert: true;
  condition: PriceTrigger;
  objective: string;
  window_start: string;
  window_end: string;
  valid_records: number;
  hits: number;
};

export type PriceAnalysisApproval = Omit<PriceAlertApproval, 'price_alert'> & { price_analysis: true };
export type AnnouncementAlertApproval = {
  announcement_alert: true;
  condition: HoldingAnnouncementsTrigger;
  window_end: string;
  reviewed: number;
  would_alert: number;
};
export type RiskAlertApproval = Omit<PriceAlertApproval, 'price_alert' | 'condition'> & {
  risk_alert: true;
  condition: RiskTrigger;
  account_name: string;
};
export type SuspensionAlertApproval = Omit<PriceAlertApproval, 'price_alert' | 'condition'> & {
  suspension_alert: true;
  condition: HoldingSuspensionTrigger;
};
export type BotNotificationTarget = { bot_id: string; attention_id?: string; observation_event_id?: string };

export type HealthDiagnostic = {
  reported_at: string;
  diagnostics: { key: string; title: string; detail: string; since: string; event_id: string | null }[];
};

export type Attention = {
  id: string;
  kind: string;
  dedupe_key: string;
  title: string;
  question: string;
  choices: string[];
  uncertainty: string;
  state: string;
  revision: number;
  work_id: string | null;
  expires_at: string | null;
  deadline_reached?: boolean;
  created_at: string;
  quantity_unit?: SecurityQuantityUnit;
  payload: OrderCard | ResponsibilityDraft | RulesDraft | SkillDraft | DelegationDraft | PriceAlertApproval | PriceAnalysisApproval | AnnouncementAlertApproval | RiskAlertApproval | SuspensionAlertApproval | HealthDiagnostic | null;
  resolution: {
    decision?: string;
    diagnostic_pending_keys?: string[];
    executed_price?: number;
    error?: string;
    suspension?: SuspensionEvidence;
    superseded_by?: string;
    applied?: { skill_name?: string; skill_version?: string; delegation_id?: string };
  } | null;
};

export type DelegationDraft = { delegation: {
  specialist_name: string;
  objective: string;
  sources: { id: string; name: string }[];
  artifacts?: { id: string; name: string; revision: number }[];
  market_data: boolean;
  web_research: boolean;
} };

export type DelegationReceipt = {
  state: 'verified' | 'incomplete' | 'missing_evidence' | 'execution_failed' | 'stopped' | 'changed' | 'timed_out';
  specialist_name: string;
  artifact_id?: string;
  missing_items?: string[];
};

export type SkillDraft = { skill: {
  name: string;
  title: string;
  base_version: string | null;
  next_version: string;
  before: string;
  after: string;
  diff: string;
  evidence: { message_id: string; role: 'user' | 'assistant' | 'previous_skill'; quote: string }[];
} };

export type DecisionRecord = {
  id: string;
  revision: number;
  kind: 'standing_decision' | 'do_not_do';
  scope_type?: 'global' | 'symbol' | 'responsibility' | 'action_category' | 'attention_key';
  scope_value?: string;
  origin_attention_id?: string | null;
  user_quote: string;
  enabled?: boolean;
};

export type Lab = {
  lab_id: string;
  work_id?: string | null;
  name: string;
  hypothesis: string;
  state: string;
  initial_capital: number;
  available_cash: number;
  total_equity: number;
  total_return_pct: number;
  valuation_is_fresh: boolean;
  trade_count: number;
  positions: { symbol: string; quantity: number; quantity_unit?: SecurityQuantityUnit; last_price: number }[];
  recent_trades?: { trade_id: string; symbol: string; side: 'buy' | 'sell'; quantity: number; quantity_unit?: SecurityQuantityUnit; price: number; timestamp: string }[];
};

export type AttentionQuote = {
  actionable?: boolean;
  code?: string;
  available: boolean;
  current_price: number | null;
  price_as_of: string | null;
  status_text: string;
  in_band: boolean;
  suspension?: SuspensionEvidence;
};

export type BotRequest = <T>(path: string, method?: string, body?: unknown) => Promise<T>;

export const attentionAnchor = (id: string) => `bot-attention-${id}`;
const artifactFragment = /^#bot-artifact-([a-f0-9]{32})$/;
const attentionFragment = /^#bot-attention-([a-f0-9]{32})$/;

export function botArtifactLinkId(href: string | null | undefined) {
  return href?.match(artifactFragment)?.[1];
}

export function botAttentionLinkId(href: string | null | undefined) {
  return href?.match(attentionFragment)?.[1];
}

export function openBotRecordLink(event: { target: EventTarget; preventDefault: () => void }, open: (id: string) => void) {
  if (!(event.target instanceof Element)) return;
  const href = event.target.closest('a')?.getAttribute('href');
  const artifact = botArtifactLinkId(href);
  if (artifact) {
    event.preventDefault();
    open(artifact);
  } else {
    const attention = botAttentionLinkId(href);
    if (attention && focusAttention(attention)) event.preventDefault();
  }
}

export function focusAttention(id: string) {
  const card = document.getElementById(attentionAnchor(id));
  if (!card) return false;
  const actions = card.querySelector<HTMLDetailsElement>('details[data-order-actions]');
  if (actions) actions.open = true;
  card.scrollIntoView?.({ block: 'start' });
  card.focus({ preventScroll: true });
  return true;
}

export const isAcknowledgement = (kind?: string) => kind === 'cascade_limit' || kind === 'health_diagnostic';
export const isConversationAttention = (kind?: string) => kind === 'question' || isAcknowledgement(kind);
export const isOpenQuestion = (card: Attention) => card.kind === 'question' && card.state === 'open' && !card.deadline_reached;

export type QuestionReply = { attention_id: string; expected_revision: number };

export function questionReply(card: Attention): QuestionReply {
  return { attention_id: card.id, expected_revision: card.revision };
}

export function latestQuestion(entries: { card?: Attention }[], attentions: Attention[]) {
  const latest = entries[entries.length - 1]?.card;
  if (latest && !latest.choices.length && isOpenQuestion(latest) && attentions.filter(isOpenQuestion).length === 1) return latest;
}

export function attentionLabel(card: Attention): string {
  if (card.deadline_reached) return '已到截止时间';
  if (card.kind === 'skill') {
    if (card.state === 'applying') return '正在保存';
    if (card.state === 'save_paused') return '待重试';
    if (card.state === 'superseded') return '需重新审阅';
    if (card.resolution?.applied?.skill_version) return '已保存';
  }
  if (card.state === 'resolved') {
    if (card.resolution?.applied?.delegation_id) return '已委派';
    if (isAcknowledgement(card.kind)) return '已知悉';
    if (card.resolution?.executed_price != null) return `已成交 · ¥${card.resolution.executed_price}`;
    return card.resolution?.decision === 'reject' ? '已拒绝' : '已处理';
  }
  if (card.kind === 'health_diagnostic') {
    if (card.state === 'open') return '待知悉';
    if (card.state === 'superseded') return '状态已更新';
  }
  return ({
    open: '待你决定',
    waiting_price: '等待价格进入区间',
    expired: card.kind === 'order_card' ? '已过期，未成交' : '已过期',
    withdrawn: '已撤销',
    rejected_execution: '未能成交',
    modified_superseded: '已被修改替代',
    superseded: '已结束',
  } as Record<string, string>)[card.state] ?? card.state;
}

export type ResearchSeries = { id: string; subject: string; hypothesis: string; day: string; finding: string };

type TimelineMessage = {
  message_id: string; timestamp: string; role: string;
  metadata?: { attention_id?: string; discovery_study?: string; research_series?: ResearchSeries };
};

export function timeline<T extends TimelineMessage>(
  messages: T[],
  attentions: Attention[],
) {
  const remaining = new Map(attentions.map(card => [card.id, card]));
  type Entry = { key: string; time: string; message?: T; card?: Attention; series?: T[] };
  const entries: Entry[] = [];
  for (const message of messages) {
    const id = message.role === 'assistant' ? message.metadata?.attention_id : undefined;
    const card = id ? remaining.get(id) : undefined;
    if (card) remaining.delete(card.id);
    entries.push({ key: message.message_id, time: message.timestamp, message, card });
  }
  for (const card of remaining.values()) {
    entries.push({ key: card.id, time: card.created_at, card });
  }
  entries.sort((a, b) => new Date(a.time).getTime() - new Date(b.time).getTime());
  // Group only the alerts actually present here. A user turn or card starts a new reading context.
  const visible: Entry[] = [];
  const groups = new Map<string, Entry>();
  let study: string | undefined;
  for (const entry of entries) {
    const { message, card } = entry;
    const meta = message?.metadata;
    const series = meta?.research_series;
    if (card || message?.role !== 'assistant' || meta?.attention_id || !meta?.discovery_study || !series?.id) {
      groups.clear();
      visible.push(entry);
      continue;
    }
    if (study !== meta.discovery_study) groups.clear();
    study = meta.discovery_study;
    const first = groups.get(series.id);
    if (first?.message) {
      (first.series ??= [first.message]).push(message);
    } else {
      groups.set(series.id, entry);
      visible.push(entry);
    }
  }
  return visible;
}

export const observationOutcomes = {
  would_notify: '已命中 · 仅观察，未提醒',
  alert_queued: '已命中 · 等待写入对话',
  alert_delivered: '已命中 · 已在对话提醒',
  still_matched: '条件仍满足 · 未重复计入',
  not_matched: '未达到条件',
  market_closed: '休市 · 已跳过行情检查',
  observation_gap: '观察缺口',
  announcement_market_closed: '非交易日 · 已跳过例行公告检查',
  announcement_baseline: '公告基线已建立',
  announcement_added: '发现新增公告 · 仅记录',
  announcement_unchanged: '公告无新增',
  announcement_no_holdings: '暂无股票持仓',
  announcement_routine_only: '发现例行公告 · 未触发复核',
  signal_reviewed: '到期价格已核对 · 仅记录',
  risk_baseline: '已建立净值基线', risk_rebased: '资金或费用口径变化 · 已重建净值基线',
  risk_no_position: '该账户暂无此证券持仓', risk_alert_expired: '已命中 · 提醒已过期',
  risk_alert_withdrawn: '已命中 · 提醒范围已变化',
  suspension_still_observed: '仍在已确认的停牌时段', suspension_scheduled: '停牌时段尚未开始',
  suspension_ended: '该停牌时段已结束', suspension_no_holdings: '暂无股票持仓', suspension_holding_removed: '已移出观察范围',
  suspension_alert_before_grant: '停牌早于提醒授权', suspension_alert_outside_session: '已错过停牌发生的交易时段',
  suspension_alert_suppressed: '依照你的决定未提醒', suspension_alert_queued: '停牌提醒待送达',
  suspension_alert_published: '停牌提醒已写入对话', suspension_alert_merged: '同一停牌已提醒',
  suspension_alert_expired: '停牌提醒已过期', suspension_alert_revoked: '停牌提醒授权已变化',
  suspension_alert_out_of_scope: '当前持仓范围已变化，未提醒', suspension_alert_unconfirmed: '停牌状态已无法确认，未提醒',
};

export const announcementReviews = {
  pending: '等待核对正文', running: '正在核对正文', routed: '已交给订阅工作', withdrawn: '已退出观察范围',
  material: '公告重大事项已核对', routine: '核对为例行披露', document_gap: '公告正文暂不可读',
  assessment_gap: '现有资料不足以核实', failed: '公告研判未完成',
};

export const announcementAlertStatus = {
  queued: '等待送入对话', published: '已在对话提醒', before_grant: '授权前已观察 · 仅记录',
  outside_window: '已超出盘中提醒范围 · 仅记录', expired: '提醒已过期 · 仅记录',
  revoked: '提醒已关闭或暂停', out_of_scope: '已退出持仓范围 · 仅记录',
  suppressed: '按你的决定仅记录', merged: '已合入同批事项',
};
