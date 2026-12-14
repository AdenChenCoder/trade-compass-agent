import { useEffect, useState, type FormEvent, type ReactNode } from 'react';
import {
  announcementAlertStatus,
  announcementReviews,
  botAccountLabels,
  formatSecurityQuantity,
  observationOutcomes,
  shanghaiTime,
  triggerLabel,
  type BotRequest,
  type ResponsibilityTrigger,
  type SecurityQuantityUnit,
  type SuspensionEvidence,
} from './bot-attention';
import { executionLabels } from './execution-labels';

export type WhySelection = { kind: 'event' | 'work' | 'date' | 'suppressed'; value: string };
type Query = WhySelection & { before?: number };

const priceAnalysisStates = {
  pending: '等待价格研判',
  running: '正在核对后续行情',
  analyzed: '价格研判已记录',
  quote_gap: '缺少命中后的有效分钟报价',
  failed: '价格研判未完成',
  routed: '已交给订阅工作',
  withdrawn: '价格研判授权已变化',
  expired: '已超过本交易日的核对时段',
};

export type PriceAssessment = {
  state: keyof typeof priceAnalysisStates;
  reason?: 'quote_outside_approval';
  quote?: { price: number; at: string; source: string; qualifies: boolean };
  focus?: string;
  retry_pending?: boolean;
};

type Interval = { starts_at: string; ends_at: string };
export type ObservationTiming = {
  reason?: string;
  scheduled_for?: string;
  actual_wake_at?: string;
  market_phase?: string;
  gap_intervals?: Interval[];
};
type WatchPlanTrace = {
  id: string;
  trigger_id: string;
  recorded_at: string;
  local_date: string | null;
  checks?: {
    kind: string;
    label: string;
    timeframe: string;
    threshold: number;
    actual: number | null;
    matched: boolean;
    latest_bar_at: string | null;
    latest_bar_source: string | null;
  }[];
};
type PaperTradeTrace = {
  id: string;
  account: keyof typeof botAccountLabels;
  side: 'buy' | 'sell';
  quantity: number;
  quantity_unit?: SecurityQuantityUnit;
  price: number;
  price_source: string;
  price_as_of: string | null;
  recorded_at: string;
  local_date: string | null;
};
type JobRunTrace = {
  id: string;
  job_id: string;
  name: string;
  builtin: boolean;
  status: string;
  trigger: string;
  recorded_at: string;
  local_date: string | null;
  finish_missing: boolean;
};
export type JobRunLink = (jobId: string, runId: string) => ReactNode;
type Event = ObservationTiming & {
  id: string;
  kind: string;
  created_at: string;
  summary?: string;
  summary_truncated?: boolean;
  symbol?: string;
  user_quote?: string;
  trading_gaps?: Interval[];
  proposal_title?: string;
  proposal_question?: string;
  decision_kind?: 'standing_decision' | 'do_not_do';
  watch_plan?: WatchPlanTrace;
  paper_trade?: PaperTradeTrace;
  job_run?: JobRunTrace;
  attention_id?: string;
  artifact_id?: string;
  work_id?: string;
};
type Trace = {
  target: { kind: 'event' | 'work'; id: string; title?: string };
  events: Event[];
  dispositions: {
    event_id: string;
    outcome: keyof typeof observationOutcomes;
    evidence: {
      condition: ResponsibilityTrigger;
      price?: number;
      price_as_of?: string;
      source?: string;
      drawdown_pct?: number;
      equity?: number;
      symbol?: string;
      reason?: string;
      suspension?: SuspensionEvidence;
      alert_expires_at?: string;
      announcements?: {
        event_id: string;
        title: string | null;
        article_id: string;
        url: string;
        review?: {
          status: keyof typeof announcementReviews;
          alert_status?: keyof typeof announcementAlertStatus;
          quote?: string;
          page?: number;
          retry_pending?: boolean;
        };
      }[];
    };
    observed_at: string | null;
    analyzed_at: string | null;
    notified_at: string | null;
    price_analysis?: PriceAssessment;
  }[];
  mandates: { responsibility_id: string; objective: string; revision: number | null; condition: ResponsibilityTrigger | null }[];
  batches: { id: string; work_id: string; work_title: string; state: string; symbol: string; analyzed_at?: string }[];
  runs: {
    run_id: string;
    purpose: string;
    status: string;
    bot_revision: number;
    work_revision: number | null;
    started_at: string | null;
    finished_at: string | null;
    chat_state: string | null;
    verification: string | null;
    tools: { name: string; at: string | null }[];
  }[];
  attentions: {
    id: string;
    title: string;
    state: string;
    resolution: { actor?: string; decision?: string; resolved_at?: string; trade_id?: string; suspension?: SuspensionEvidence };
    execution?: { state: string; trade_id?: string; error?: string | null };
  }[];
  sources: { id: string; name: string }[];
  artifacts: { id: string; title: string; evidence_state: string }[];
  operations: { id: string; run_id: string; tool: string; state: string; created_at: string }[];
};
type EventPage = { events: Event[]; next_before: number | null };
type Result = { trace: Trace } | (EventPage & ({ date: string } | { window_days: number; suppressed_count: number }));

const eventNames: Record<string, string> = {
  user_message: '用户委托或答复',
  source_changed: '收到资料',
  trigger: '职责触发',
  workflow_assignment: '任务交办',
  work_plan: '工作已安排',
  work_updated: '工作结果已记录',
  delegation_result: '专员已回传处理结果',
  work_instruction: '已关联用户补充',
  work_wakeup: '预约自动跟进',
  work_wakeup_released: '自动跟进已唤醒',
  cascade_stopped: '自动跟进达到上限',
  observation_gap: '观察缺口',
  price_observation: '价格观察',
  intraday_watch_registered: '已登记盘中盯盘',
  intraday_watch_observation: '盘中行情核验',
  risk_observation: '风控观察',
  signal_observation: '信号复盘',
  announcement: '公告原始记录',
  watch_plan_triggered: '盯盘计划命中',
  paper_trade_recorded: '模拟成交已入账',
  job_run_recorded: '日常任务运行',
  weekly_publication: '周度回顾发布安排',
  premarket_delivery: '盘前简报投递记录',
  announcement_observation: '公告观察',
  announcement_review: '公告研判批次',
  attention_resolved: '待决事项已处理',
  suspension_observation: '停牌观察',
  suspension_alert_granted: '停牌提醒已授权',
  suspension_alert_revoked: '停牌提醒已关闭',
  attention_suppressed: '按你的决定跳过',
  message_published: '已写入对话',
  control_applied: 'Bot 设置操作',
  bot_created: 'Bot 已建立',
  bot_updated: 'Bot 设置已更新',
  price_alert_granted: '价格提醒已授权',
  price_alert_revoked: '价格提醒已关闭',
  price_analysis: '价格研判批次',
  price_analysis_granted: '价格研判已授权',
  price_analysis_revoked: '价格研判已关闭',
  market_assessment: '同标的公告与价格研判',
  risk_alert_granted: '风控提醒已授权',
  risk_alert_revoked: '风控提醒已关闭',
  announcement_alert_granted: '重大公告提醒已授权',
  announcement_alert_revoked: '重大公告提醒已关闭',
};
const batchStates: Record<string, string> = { pending: '已排队', attached: '已交给原工作', analyzed: '已核对', withdrawn: '订阅已结束' };
const cardStates: Record<string, string> = {
  open: '待处理',
  resolved: '已处理',
  waiting_price: '待价格进入区间',
  expired: '已过期',
  withdrawn: '已撤回',
  superseded: '已结束',
  rejected_execution: '未成交',
  modified_superseded: '已有修改后的卡片',
};
const verificationNames: Record<string, string> = { complete: '已核验', validated: '已核验', partial: '部分待核验', incomplete: '未完成核验' };
const purposeNames: Record<string, string> = { coordinate: '处理委托', work: '执行工作', assessment: '研判' };
const decisionNames: Record<string, string> = { approve: '同意', reject: '拒绝', answer: '已答复', modify: '已修改', withdraw: '已撤回' };
const surfaceNames: Record<string, string> = { web: '桌面', mobile_pwa: '配对手机', cli: '本机命令行' };
const titleFor = (event: Event) =>
  event.job_run
    ? `${event.job_run.name} · ${executionLabels[event.job_run.status] ?? '状态待核对'}`
    : eventNames[event.kind] ?? 'Bot 活动';
const recordedClock = (value: string) => value.slice(0, 19).replace('T', ' ');
const hasClockOffset = (value: string) => /(?:Z|[+-]\d\d:\d\d)$/.test(value);
const sourceClock = (value: string) => (hasClockOffset(value) ? shanghaiTime(value) : `${recordedClock(value)}（原记录未含时区）`);
function eventTime(event: Event) {
  const record = event.watch_plan ?? event.paper_trade ?? event.job_run;
  const time = record?.local_date ? sourceClock(record.recorded_at) : shanghaiTime(event.created_at);
  return event.job_run?.finish_missing ? `开始于 ${time}` : time;
}
const watchConditions: Record<string, [string, string, string]> = {
  price_above: ['最新价', '≥', ''],
  price_below: ['最新价', '≤', ''],
  change_pct_above: ['最近涨跌幅', '≥', '%'],
  change_pct_below: ['最近涨跌幅', '≤', '%'],
  day_change_pct_above: ['日内涨跌幅', '≥', '%'],
  day_change_pct_below: ['日内涨跌幅', '≤', '%'],
  volume_ratio_above: ['量比', '≥', ''],
};
const executionPriceSources: Record<string, string> = {
  user_confirmed: '手工确认价',
  market_quote: '市场行情',
  broker_fill: '录入的券商回执',
  legacy_import: '旧账本未留存价格来源',
  provided_execution: '录入成交价',
  external_import: '导入成交价',
};
const tradeSummary = (trade: PaperTradeTrace) =>
  `账户类型 ${botAccountLabels[trade.account]} · ${trade.side === 'buy' ? '买入' : '卖出'} ${formatSecurityQuantity(trade.quantity, trade.quantity_unit)} · 成交价 ¥${trade.price}`;
const today = () =>
  new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date());

export const suspensionGapReasons: Record<string, string> = {
  suspension_coverage_unconfirmed: '交易所列表未确认该证券的停牌状态',
  suspension_window_unconfirmed: '停牌时段暂无法确认',
  suspension_source_unavailable: '交易所列表暂时无法访问',
  suspension_listing_incomplete: '本次未能读取交易所完整列表',
  suspension_listing_unverified: '交易所列表暂无法核对',
  suspension_exchange_uncovered: '北交所停牌状态尚无可核对的来源',
  suspension_sample: '当前使用示例数据，无法观察真实停牌',
  suspension_holdings_changed: '核对期间持仓变化，将按最新持仓检查',
};

export const marketPhases: Record<string, string> = {
  pre_open: '尚未开盘',
  trading: '交易时段',
  midday_break: '午间休市',
  post_close: '已收盘',
  holiday_closed: '非交易日',
};

function ChevronGlyph() {
  return (
    <svg className="bot-disclosure-chevron" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">
      <path d="m6 9 6 6 6-6" />
    </svg>
  );
}

export function MissedObservationTiming({ timing }: { timing: ObservationTiming }) {
  if (timing.reason !== 'missed_check' || !timing.scheduled_for || !timing.actual_wake_at) return null;
  const missed = timing.gap_intervals?.[0]?.starts_at;
  const phase = marketPhases[timing.market_phase ?? ''];
  return (
    <p className="bot-replay-meta">
      计划检查 {shanghaiTime(timing.scheduled_for)}（上海）
      {missed && shanghaiTime(missed) !== shanghaiTime(timing.scheduled_for) ? ` · 首次漏观 ${shanghaiTime(missed)}` : ''}
      {' · '}发现于 {shanghaiTime(timing.actual_wake_at)}
      {phase ? `（${phase}）` : ''}
    </p>
  );
}

export function SuspensionNotice({ evidence, source }: { evidence: SuspensionEvidence; source?: string }) {
  return (
    <p className="bot-suspension-notice">
      停牌起点 {shanghaiTime(evidence.starts_at)}（上海）
      {evidence.ends_at ? ` · 时段结束 ${shanghaiTime(evidence.ends_at)}（上海）` : ' · 来源未给出结束时间'} ·{' '}
      <a href={evidence.source_url} target="_blank" rel="noreferrer">
        {source ?? '查看交易所原文'}
      </a>
    </p>
  );
}

export function PriceAssessmentResult({ result }: { result: PriceAssessment }) {
  return (
    <div className="bot-price-assessment">
      <p>
        {result.reason === 'quote_outside_approval' ? '无法确认价格命中发生在你同意之后' : priceAnalysisStates[result.state]}
        {result.retry_pending ? ' · 等待重试' : ''}
      </p>
      {result.quote ? (
        <p className="bot-replay-meta">
          复核价 ¥{result.quote.price} · {result.quote.qualifies ? '仍满足条件' : '已离开原触发范围'} · {shanghaiTime(result.quote.at)}（上海） · {result.quote.source}
        </p>
      ) : null}
      {result.focus ? <p className="bot-replay-meta">{result.focus}</p> : null}
    </div>
  );
}

export function BotWhyPanel({
  request,
  initial,
  openApproval,
  buttonClass,
  jobRunLink,
  work,
  openArtifact,
  renderMarkdown,
}: {
  request: BotRequest;
  initial?: WhySelection;
  openApproval: (id: string) => void;
  buttonClass: string;
  jobRunLink?: JobRunLink;
  work?: { title: string; outcome?: string; stateLabel: string };
  openArtifact?: (id: string) => void;
  renderMarkdown?: (text: string) => ReactNode;
}) {
  const [kind, setKind] = useState<WhySelection['kind']>(initial?.kind ?? 'date');
  const [date, setDate] = useState(initial?.kind === 'date' ? initial.value : today);
  const [id, setId] = useState(initial?.kind !== 'date' ? initial?.value ?? '' : '');
  const [query, setQuery] = useState<Query | undefined>(initial);
  const [result, setResult] = useState<Result | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!query) return;
    let current = true;
    const params = new URLSearchParams({ [query.kind]: query.value });
    if (query.before) params.set('before', String(query.before));
    setPending(true);
    setError('');
    if (!query.before) setResult(null);
    request<Result>(`/why?${params}`)
      .then(response => {
        if (!current) return;
        setResult(previous =>
          query.before && 'events' in response && previous && 'events' in previous
            ? { ...response, events: [...previous.events, ...response.events] }
            : response,
        );
      })
      .catch(reason => {
        if (current) setError(reason instanceof Error ? reason.message : '暂时无法读取事件去向。');
      })
      .finally(() => {
        if (current) setPending(false);
      });
    return () => {
      current = false;
    };
  }, [request, query]);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setQuery({ kind, value: kind === 'date' ? date : kind === 'suppressed' ? 'true' : id.trim() });
  }

  function select(selection: WhySelection) {
    setKind(selection.kind);
    if (selection.kind !== 'date') setId(selection.value);
    setQuery(selection);
  }

  if (initial?.kind === 'work') {
    const trace = result && 'trace' in result ? result.trace : null;
    return (
      <section className="bot-work-history" aria-label="工作记录">
        <div className="bot-work-history-heading">
          <h3>{trace?.target.title ?? work?.title ?? '工作记录'}</h3>
          {work ? <span className="bot-replay-meta">{work.stateLabel}</span> : null}
        </div>
        {error ? (
          <>
            <p role="alert" className="bot-inline-alert">暂时无法读取这项工作的记录。</p>
            <button type="button" className={buttonClass} onClick={() => setQuery({ ...initial })}>重试</button>
          </>
        ) : !trace ? <p role="status" className="bot-replay-status">正在读取工作记录…</p> : (
          <WorkTimeline trace={trace} outcome={work?.outcome} openArtifact={openArtifact} openApproval={openApproval} buttonClass={buttonClass} renderMarkdown={renderMarkdown} />
        )}
      </section>
    );
  }

  return (
    <details className="bot-disclosure bot-why-panel" open={initial ? true : undefined}>
      <summary>
        <span>追踪事件与工作记录</span>
        <ChevronGlyph />
      </summary>
      <div className="bot-disclosure-body">
        <form className="bot-why-form" onSubmit={submit}>
          <div className="bot-why-fields">
            <label>
              检索维度
              <select value={kind} onChange={event => setKind(event.target.value as WhySelection['kind'])}>
                <option value="date">按日期（上海时间）</option>
                <option value="event">按事件编号</option>
                <option value="work">按工作编号</option>
                <option value="suppressed">按已自动拦截的提议</option>
              </select>
            </label>
            {kind === 'date' ? (
              <label>
                日期
                <input type="date" value={date} required onChange={event => setDate(event.target.value)} />
              </label>
            ) : kind === 'suppressed' ? null : (
              <label>
                {kind === 'event' ? '事件编号' : '工作编号'}
                <input value={id} pattern="[a-f0-9]{32}" maxLength={32} required placeholder="粘贴 32 位记录编号" onChange={event => setId(event.target.value)} />
              </label>
            )}
          </div>
          <button type="submit" className={buttonClass} disabled={pending}>
            {pending ? '查询中…' : '开始查询'}
          </button>
        </form>
        {pending ? <p role="status" className="bot-replay-status">正在读取记录…</p> : null}
        {error ? <p role="alert" className="bot-inline-alert">{error}</p> : null}
        {result && 'events' in result ? (
          <div className="bot-why-results">
            <h4>
              {'date' in result
                ? `${result.date}${
                    result.events.some(event => event.watch_plan?.local_date || event.paper_trade?.local_date || event.job_run?.local_date)
                      ? '（上海日期及无时区原记录日期）'
                      : '（上海）'
                  }`
                : `最近 ${result.window_days} 天有 ${result.suppressed_count} 项跳过记录`}
            </h4>
            {result.events.length ? (
              <ul className="bot-timeline-list">
                {result.events.map(event => (
                  <li key={event.id}>
                    <button type="button" className={buttonClass} onClick={() => select({ kind: 'event', value: event.id })}>
                      {event.proposal_title || titleFor(event)} · {event.trading_gaps?.length ? '发现于 ' : ''}
                      {eventTime(event)}
                      {event.symbol ? ` · ${event.symbol}` : ''}
                    </button>
                    {event.summary ? (
                      <p>
                        {event.summary}
                        {event.summary_truncated ? '…' : ''}
                      </p>
                    ) : null}
                    {event.paper_trade ? <p className="bot-replay-meta">{tradeSummary(event.paper_trade)}</p> : null}
                    {event.trading_gaps?.map(({ starts_at, ends_at }) => (
                      <p key={starts_at} className="bot-replay-meta">
                        未覆盖 {shanghaiTime(starts_at).slice(11)}
                        {starts_at !== ends_at ? `–${shanghaiTime(ends_at).slice(11)}` : ''}（上海）
                      </p>
                    ))}
                    {event.kind === 'attention_suppressed' && !event.summary ? <p className="bot-replay-meta">原提议内容未留存。</p> : null}
                  </li>
                ))}
              </ul>
            ) : 'date' in result ? (
              <p className="bot-replay-meta">这天没有可查询的事件。</p>
            ) : null}
            {result.next_before ? (
              <button
                type="button"
                disabled={pending}
                className={buttonClass}
                onClick={() =>
                  setQuery(
                    'date' in result
                      ? { kind: 'date', value: result.date, before: result.next_before ?? undefined }
                      : { kind: 'suppressed', value: 'true', before: result.next_before ?? undefined },
                  )
                }
              >
                加载更早的事件
              </button>
            ) : null}
          </div>
        ) : null}
        {result && 'trace' in result ? (
          <TraceDetails trace={result.trace} openApproval={openApproval} select={select} buttonClass={buttonClass} jobRunLink={jobRunLink} />
        ) : null}
      </div>
    </details>
  );
}

function WorkTimeline({
  trace,
  outcome,
  openArtifact,
  openApproval,
  buttonClass,
  renderMarkdown,
}: {
  trace: Trace;
  outcome?: string;
  openArtifact?: (id: string) => void;
  openApproval: (id: string) => void;
  buttonClass: string;
  renderMarkdown?: (text: string) => ReactNode;
}) {
  const [outcomeExpanded, setOutcomeExpanded] = useState(false);
  const steps = trace.events.map(event => ({
    id: event.id,
    at: event.created_at,
    title: event.kind === 'user_message' ? '你的委托或补充' : titleFor(event),
    summary: event.kind === 'delegation_result' ? outcome : event.summary,
    truncated: event.summary_truncated,
    artifactId: event.artifact_id,
    artifactLabel: event.kind === 'delegation_result' ? '查看研究报告' : '查看成果',
  }));
  for (const run of trace.runs) {
    if (run.started_at) {
      steps.push({
        id: run.run_id,
        at: run.started_at,
        title: run.purpose === 'coordinate' ? 'Bot 开始处理委托' : 'Bot 开始执行工作',
        summary: undefined,
        truncated: undefined,
        artifactId: undefined,
        artifactLabel: '',
      });
    }
    const status = executionLabels[run.status];
    if (run.finished_at && status && !['completed', 'ok'].includes(run.status)) {
      steps.push({
        id: `${run.run_id}-finished`,
        at: run.finished_at,
        title: status,
        summary: undefined,
        truncated: undefined,
        artifactId: undefined,
        artifactLabel: '',
      });
    }
  }
  steps.sort((first, second) => Date.parse(first.at) - Date.parse(second.at));

  const linkedArtifacts = new Set(steps.map(step => step.artifactId));
  const otherArtifacts = openArtifact ? trace.artifacts.filter(artifact => !linkedArtifacts.has(artifact.id)) : [];
  const pendingApprovals = trace.attentions.filter(card => card.state === 'open');
  const showStandaloneOutcome = Boolean(outcome && !trace.events.some(event => event.kind === 'delegation_result'));
  const longOutcome = Boolean(outcome && (outcome.length > 220 || outcome.split('\n').length > 5));
  return (
    <>
      {showStandaloneOutcome && outcome ? (
        <div className="bot-work-history-outcome-wrap">
          <div className="bot-work-history-outcome" data-collapsed={longOutcome && !outcomeExpanded ? 'true' : undefined}>
            {renderMarkdown ? renderMarkdown(outcome) : <p>{outcome}</p>}
          </div>
          {longOutcome ? (
            <button
              type="button"
              className="bot-work-history-expand"
              aria-expanded={outcomeExpanded}
              onClick={() => setOutcomeExpanded(current => !current)}
            >
              {outcomeExpanded ? '收起结论' : '展开完整结论'}
            </button>
          ) : null}
        </div>
      ) : null}
      {steps.length ? (
        <ol className="bot-observation-timeline bot-work-timeline" role="list" aria-label="工作时间线">
          {steps.map(({ artifactId, artifactLabel, ...step }) => (
            <li className="bot-replay-record" key={step.id}>
              <time className="bot-observation-time" dateTime={step.at}>{shanghaiTime(step.at)}</time>
              <strong>{step.title}</strong>
              {step.summary ? <p>{step.summary}{step.truncated ? '…' : ''}</p> : null}
              {artifactId && openArtifact ? (
                <button type="button" className={buttonClass} onClick={() => openArtifact(artifactId)}>
                  {artifactLabel}
                </button>
              ) : null}
            </li>
          ))}
        </ol>
      ) : <p className="bot-replay-status">暂无可展示的时间线记录。</p>}
      {otherArtifacts.length || pendingApprovals.length ? (
        <ul className="bot-work-timeline-actions" aria-label="成果与待确认事项">
          {otherArtifacts.map(artifact => (
            <li key={artifact.id}>
              <button type="button" className={buttonClass} onClick={() => openArtifact?.(artifact.id)}>{artifact.title}</button>
            </li>
          ))}
          {pendingApprovals.map(card => (
            <li key={card.id}>
              <button type="button" className={buttonClass} onClick={() => openApproval(card.id)}>{card.title}</button>
            </li>
          ))}
        </ul>
      ) : null}
    </>
  );
}

function TraceDetails({
  trace,
  openApproval,
  select,
  buttonClass,
  jobRunLink,
}: {
  trace: Trace;
  openApproval: (id: string) => void;
  select: (selection: WhySelection) => void;
  buttonClass: string;
  jobRunLink?: JobRunLink;
}) {
  const committedCards = new Set(trace.events.filter(event => event.paper_trade).map(event => event.attention_id));
  return (
    <section className="bot-trace-details" aria-label="因果记录">
      <div className="bot-trace-header">
        <h4>{trace.target.title ?? '事件去向'}</h4>
        <p className="bot-replay-meta">
          {trace.target.kind === 'work' ? '工作编号' : '事件编号'} <code>{trace.target.id}</code>
        </p>
      </div>
      {trace.events.length ? (
        <ul className="bot-timeline-list">
          {trace.events.map(event => (
            <li key={event.id}>
              <strong>{titleFor(event)}</strong> · {eventTime(event)}
              {event.symbol ? ` · ${event.symbol}` : ''}
              {event.kind === 'attention_suppressed' ? (
                <>
                  {event.proposal_title ? <p>{event.proposal_title}</p> : null}
                  {event.proposal_question && event.proposal_question !== event.proposal_title ? <p>{event.proposal_question}</p> : null}
                  {!event.proposal_title ? <p className="bot-replay-meta">原提议内容未留存。</p> : null}
                  {event.user_quote ? (
                    <p className="bot-replay-meta">
                      {event.decision_kind === 'do_not_do' ? '不做清单' : '我的决定'} · {event.user_quote}
                    </p>
                  ) : null}
                </>
              ) : event.summary || event.user_quote ? (
                <p>
                  {event.summary ?? event.user_quote}
                  {event.summary_truncated ? '…' : ''}
                </p>
              ) : null}
              {event.watch_plan ? <WatchPlanDetails plan={event.watch_plan} /> : null}
              {event.job_run ? (
                <>
                  <p className="bot-replay-meta">
                    运行编号 <code>{event.job_run.id}</code>
                  </p>
                  {event.job_run.finish_missing ? <p className="bot-replay-meta">原记录未留存结束时间。</p> : null}
                  {event.job_run.builtin && jobRunLink?.(event.job_run.job_id, event.job_run.id)}
                </>
              ) : null}
              {event.paper_trade ? (
                <>
                  <PaperTradeDetails trade={event.paper_trade} />
                  {trace.target.kind === 'event' && event.work_id ? (
                    <button
                      type="button"
                      className={buttonClass}
                      onClick={() => {
                        if (event.work_id) select({ kind: 'work', value: event.work_id });
                      }}
                    >
                      查看原工作
                    </button>
                  ) : null}
                </>
              ) : null}
              <MissedObservationTiming timing={event} />
            </li>
          ))}
        </ul>
      ) : null}
      {trace.dispositions.length ? (
        <details className="bot-disclosure" open>
          <summary>
            <span>观察与提醒</span>
            <ChevronGlyph />
          </summary>
          <div className="bot-disclosure-body">
            <ul className="bot-timeline-list">
              {trace.dispositions.map(item => (
                <li key={item.event_id}>
                  <strong>
                    {item.evidence.condition.kind === 'holding_suspension' && item.outcome === 'would_notify'
                      ? '发现持仓停牌'
                      : item.price_analysis && item.outcome === 'would_notify'
                        ? '价格条件已命中'
                        : item.outcome === 'announcement_added' && item.notified_at
                          ? '发现新增公告'
                          : observationOutcomes[item.outcome] ?? '已记录'}
                  </strong>{' '}
                  · {triggerLabel(item.evidence.condition)}
                  {item.evidence.condition.kind === 'holding_suspension' && item.evidence.symbol ? ` · ${item.evidence.symbol}` : ''}
                  <p className="bot-replay-meta">
                    {item.observed_at ? `观察 ${shanghaiTime(item.observed_at)}` : '暂无有效观察回执'}
                    {item.analyzed_at ? ` · 核对 ${shanghaiTime(item.analyzed_at)}` : ''}
                    {item.notified_at ? ` · 提醒 ${shanghaiTime(item.notified_at)}` : ''}
                  </p>
                  {item.evidence.price != null ? (
                    <p className="bot-replay-meta">
                      观察价 ¥{item.evidence.price}
                      {item.evidence.price_as_of ? ` · 行情时间 ${shanghaiTime(item.evidence.price_as_of)}` : ''}
                      {item.evidence.source ? ` · ${item.evidence.source}` : ''}
                    </p>
                  ) : null}
                  {item.evidence.equity != null ? (
                    <p className="bot-replay-meta">
                      净值 ¥{item.evidence.equity} · 回撤 {item.evidence.drawdown_pct?.toFixed(2)}%
                    </p>
                  ) : null}
                  {item.evidence.condition.kind === 'holding_suspension' &&
                  item.outcome === 'observation_gap' &&
                  item.evidence.reason &&
                  item.evidence.reason !== 'missed_check' ? (
                    <p className="bot-replay-meta">{suspensionGapReasons[item.evidence.reason] ?? '本次未能确认持仓停牌状态'}</p>
                  ) : null}
                  {item.evidence.suspension ? <SuspensionNotice evidence={item.evidence.suspension} source={item.evidence.source} /> : null}
                  {item.price_analysis ? <PriceAssessmentResult result={item.price_analysis} /> : null}
                  {item.evidence.alert_expires_at ? <p className="bot-replay-meta">提醒有效至 {shanghaiTime(item.evidence.alert_expires_at)}（上海）</p> : null}
                  {item.evidence.announcements?.length ? (
                    <ul className="bot-compact-list">
                      {item.evidence.announcements.map(notice => (
                        <li key={notice.event_id}>
                          <a href={notice.url} target="_blank" rel="noreferrer">
                            {notice.title ?? notice.article_id}
                          </a>
                          {notice.review ? (
                            <p className="bot-replay-meta">
                              {announcementReviews[notice.review.status] ?? '已记录'}
                              {notice.review.retry_pending ? ' · 等待重试' : ''}
                              {notice.review.alert_status && announcementAlertStatus[notice.review.alert_status]
                                ? ` · ${announcementAlertStatus[notice.review.alert_status]}`
                                : ''}
                            </p>
                          ) : null}
                          {notice.review?.quote ? (
                            <blockquote>
                              {notice.review.quote}
                              {notice.review.page ? `（第 ${notice.review.page} 页）` : ''}
                            </blockquote>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  ) : null}
                </li>
              ))}
            </ul>
          </div>
        </details>
      ) : null}
      {trace.mandates.length ? (
        <details className="bot-disclosure" open>
          <summary>
            <span>适用职责</span>
            <ChevronGlyph />
          </summary>
          <div className="bot-disclosure-body">
            <ul className="bot-compact-list">
              {trace.mandates.map(item => (
                <li key={`${item.responsibility_id}:${item.revision}`}>
                  {item.objective} · {item.revision == null ? '当时版本未留存' : `当时版本 ${item.revision}`}
                  {item.condition ? <p className="bot-replay-meta">{triggerLabel(item.condition)}</p> : null}
                </li>
              ))}
            </ul>
          </div>
        </details>
      ) : null}
      {trace.batches.length ? (
        <details className="bot-disclosure" open>
          <summary>
            <span>订阅去向</span>
            <ChevronGlyph />
          </summary>
          <div className="bot-disclosure-body">
            <ul className="bot-compact-list">
              {trace.batches.map(batch => (
                <li key={batch.id}>
                  {batch.symbol} · {batchStates[batch.state] ?? '已记录'} · {batch.work_title}
                  {trace.target.kind !== 'work' ? (
                    <button type="button" className={buttonClass} onClick={() => select({ kind: 'work', value: batch.work_id })}>
                      查看原工作
                    </button>
                  ) : null}
                </li>
              ))}
            </ul>
          </div>
        </details>
      ) : null}
      {trace.runs.length ? (
        <details className="bot-disclosure" open>
          <summary>
            <span>执行与核验</span>
            <ChevronGlyph />
          </summary>
          <div className="bot-disclosure-body">
            <ul className="bot-timeline-list">
              {trace.runs.map(run => (
                <li key={run.run_id}>
                  <strong>{purposeNames[run.purpose] ?? '后台执行'}</strong> · {executionLabels[run.status] ?? '已记录'}
                  {run.started_at ? ` · ${shanghaiTime(run.started_at)}` : ''}
                  <p className="bot-replay-meta">
                    Bot 版本 {run.bot_revision}
                    {run.work_revision != null ? ` · 工作版本 ${run.work_revision}` : ''}
                    {run.verification ? ` · ${verificationNames[run.verification] ?? '有核验回执'}` : ''}
                    {run.chat_state === 'delivered' ? ' · 已写入对话' : run.chat_state ? ' · 正在等待写入对话' : ''}
                  </p>
                  {run.tools.length ? <p className="bot-replay-meta">工具回执 {Array.from(new Set(run.tools.map(tool => tool.name))).join('、')}</p> : null}
                  {trace.operations
                    .filter(operation => operation.run_id === run.run_id)
                    .map(operation => (
                      <p className="bot-replay-meta" key={operation.id}>
                        {operation.tool} · {executionLabels[operation.state] ?? '已记录'}
                      </p>
                    ))}
                </li>
              ))}
            </ul>
          </div>
        </details>
      ) : null}
      {trace.artifacts.length || trace.sources.length ? (
        <details className="bot-disclosure">
          <summary>
            <span>成果与来源</span>
            <ChevronGlyph />
          </summary>
          <div className="bot-disclosure-body">
            <ul className="bot-compact-list">
              {trace.artifacts.map(item => (
                <li key={item.id}>
                  {item.title} · {verificationNames[item.evidence_state] ?? '已归档'}
                </li>
              ))}
              {trace.sources.map(item => (
                <li key={item.id}>{item.name}</li>
              ))}
            </ul>
          </div>
        </details>
      ) : null}
      {trace.attentions.length ? (
        <details className="bot-disclosure" open>
          <summary>
            <span>待决卡与确认记录</span>
            <ChevronGlyph />
          </summary>
          <div className="bot-disclosure-body">
            <ul className="bot-timeline-list">
              {trace.attentions.map(card => (
                <li key={card.id}>
                  <button type="button" className={buttonClass} onClick={() => openApproval(card.id)}>
                    {card.title}
                  </button>{' '}
                  · {card.state === 'waiting_price' && committedCards.has(card.id) ? '卡片回执待确认' : cardStates[card.state] ?? '已记录'}
                  {card.resolution.decision ? (
                    <p className="bot-replay-meta">
                      {decisionNames[card.resolution.decision] ?? '已处理'}
                      {card.resolution.actor ? ` · ${surfaceNames[card.resolution.actor] ?? '用户确认'}` : ''}
                      {card.resolution.resolved_at ? ` · ${shanghaiTime(card.resolution.resolved_at)}` : ''}
                    </p>
                  ) : null}
                  {card.execution?.trade_id || card.resolution.trade_id ? (
                    <p className="bot-replay-meta">模拟成交编号 {card.execution?.trade_id ?? card.resolution.trade_id}</p>
                  ) : null}
                  {card.execution?.error ? <p className="bot-inline-alert">{card.execution.error}</p> : null}
                  {card.resolution.suspension ? <SuspensionNotice evidence={card.resolution.suspension} /> : null}
                </li>
              ))}
            </ul>
          </div>
        </details>
      ) : null}
    </section>
  );
}

function WatchPlanDetails({ plan }: { plan: WatchPlanTrace }) {
  return (
    <>
      <p className="bot-replay-meta">
        原计划命中编号 <code>{plan.trigger_id}</code> · 提醒送达状态未记录
      </p>
      {plan.checks?.length ? (
        <ul className="bot-compact-list">
          {plan.checks.map((check, index) => {
            const [metric, comparison, unit] = watchConditions[check.kind] ?? ['条件', '', ''];
            const barTime = check.latest_bar_at;
            return (
              <li key={index}>
                {check.label || metric} · {check.timeframe} ·{' '}
                {check.actual == null
                  ? '原记录没有有效数值'
                  : `记录值 ${check.actual}${unit} · 条件 ${comparison} ${check.threshold}${unit}`}{' '}
                · {check.matched ? '命中' : '未命中'}
                <p className="bot-replay-meta">
                  {barTime ? `原行情时间 ${sourceClock(barTime)}` : '原记录未留存行情时间'}
                  {check.latest_bar_source === 'sample' || check.latest_bar_source === 'synthetic'
                    ? ' · 样例行情'
                    : check.latest_bar_source
                      ? ` · ${check.latest_bar_source}`
                      : ''}
                </p>
              </li>
            );
          })}
        </ul>
      ) : (
        <p className="bot-replay-meta">原记录未留存可核对的条件。</p>
      )}
    </>
  );
}

function PaperTradeDetails({ trade }: { trade: PaperTradeTrace }) {
  return (
    <>
      <p className="bot-replay-meta">{tradeSummary(trade)}</p>
      <p className="bot-replay-meta">
        成交编号 <code>{trade.id}</code>
      </p>
      <p className="bot-replay-meta">
        价格来源 {executionPriceSources[trade.price_source] ?? '账本来源待核对'}
        {trade.price_as_of ? ` · 行情时间 ${sourceClock(trade.price_as_of)}` : ''}
      </p>
    </>
  );
}
