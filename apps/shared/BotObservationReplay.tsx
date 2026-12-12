import { useEffect, useRef, useState } from 'react';
import {
  BotWhyPanel,
  MissedObservationTiming,
  PriceAssessmentResult,
  SuspensionNotice,
  marketPhases,
  suspensionGapReasons,
  type JobRunLink,
  type ObservationTiming,
  type PriceAssessment,
  type WhySelection,
} from './BotWhyPanel';
import {
  announcementAlertStatus,
  announcementReviews,
  formatSecurityQuantity,
  observationOutcomes as outcomes,
  shanghaiTime,
  triggerLabel,
  type AnnouncementTrigger,
  type BotRequest,
  type HoldingAnnouncementsTrigger,
  type HoldingSuspensionTrigger,
  type PriceTrigger,
  type RiskTrigger,
  type SecurityQuantityUnit,
  type SignalReviewTrigger,
  type SuspensionEvidence,
} from './bot-attention';

type AnnouncementCondition = AnnouncementTrigger | HoldingAnnouncementsTrigger;

type AnnouncementReview = {
  id: string;
  status: keyof typeof announcementReviews;
  tag?: string;
  quote?: string;
  page?: number;
  coverage?: 'extracted' | 'partial';
  would_interrupt?: boolean;
  retry_pending?: boolean;
  alert_status?: keyof typeof announcementAlertStatus | 'observe_only';
};

type Observation = {
  event_id: string;
  responsibility_id?: string;
  observed_at?: string;
  outcome: keyof typeof outcomes;
  price_analysis?: PriceAssessment;
  work_routes?: {
    batch_id: string;
    batch_state: 'pending' | 'attached' | 'analyzed' | 'withdrawn';
    work_title: string;
    work_state: string;
  }[];
  evidence: ObservationTiming & {
    condition: PriceTrigger | AnnouncementCondition | SignalReviewTrigger | RiskTrigger | HoldingSuspensionTrigger;
    objective: string;
    price?: number;
    price_as_of?: string;
    source?: string;
    market_phase: string;
    reason?: string;
    scheduled_for: string;
    actual_wake_at: string;
    baseline_count?: number;
    symbol?: string;
    horizon?: number;
    signal_date?: string;
    entry_date?: string;
    due_date?: string;
    entry_close?: number;
    measured_close?: number;
    price_return?: number;
    adjusted?: boolean;
    account_name?: string;
    equity?: number;
    peak_equity?: number;
    peak_as_of?: string;
    drawdown_pct?: number;
    available_cash?: number;
    marks?: { symbol: string; quantity: number; quantity_unit?: SecurityQuantityUnit; price: number; price_as_of: string; source: string }[];
    suspension?: SuspensionEvidence;
    alert_expires_at?: string;
    announcements?: {
      event_id: string;
      title: string | null;
      published_on: string;
      article_id: string;
      url: string;
      classification?: 'candidate' | 'routine' | 'unclassified';
      categories?: string[];
      review?: AnnouncementReview;
    }[];
  };
};

type PriceRule = {
  id: string;
  revision: number;
  objective: string;
  condition: PriceTrigger | RiskTrigger;
  monitoring: boolean;
  alerts_enabled: boolean;
  eligible_at: string;
  period_elapsed: boolean;
  valid_records: number;
  hits: number;
  analysis?: { enabled: boolean; can_request: boolean; generation: number };
};
type AnnouncementRule = Pick<PriceRule, 'id' | 'revision' | 'objective' | 'monitoring'> & {
  condition: AnnouncementCondition;
  baseline_established: boolean;
  holding_scope?: { state: 'pending' | 'holding' | 'empty' | 'unavailable'; symbols: number; covered: number };
  source_coverage?: { source: string; stocks: { symbol: string; state: 'pending' | 'checked' | 'unconfirmed' | 'unknown'; reason?: string }[] };
  review_enabled?: boolean;
  alerts?: { revision: number; enabled: boolean; eligible_at: string; period_elapsed: boolean; can_request: boolean; reviewed: number; would_alert: number } | null;
};
type SignalRule = Pick<PriceRule, 'id' | 'revision' | 'objective' | 'monitoring'> & { condition: SignalReviewTrigger };
type SuspensionRule = Omit<PriceRule, 'condition'> & {
  condition: HoldingSuspensionTrigger;
  suspension_scope: { state: 'pending' | 'holding' | 'empty' | 'unavailable'; symbols: number; unconfirmed: number };
};
type Rule = PriceRule | AnnouncementRule | SignalRule | SuspensionRule;
type Replay = { records: Observation[]; rules?: Rule[]; window_days: number; next_before: number | null };

export function isBotObservationTrigger(kind: string) {
  return ['announcement', 'holding_announcements', 'holding_suspension', 'price_condition', 'signal_review', 'account_drawdown', 'holding_stop'].includes(kind);
}

function ObservationTime({ value }: { value?: string }) {
  if (!value || Number.isNaN(Date.parse(value))) return <span className="bot-observation-time">时间未记录</span>;
  return <time className="bot-observation-time" dateTime={value}>{shanghaiTime(value)}（上海）</time>;
}

const routeStates = { pending: '已排队', attached: '已送入工作', analyzed: '已核对', withdrawn: '订阅已结束' };
const gapReasons: Record<string, string> = {
  ...suspensionGapReasons,
  stale_quote: '行情已过期',
  sample_quote: '仅有示例行情',
  quote_symbol_mismatch: '返回行情与观察标的不一致',
  no_market_trades: '没有有效成交量',
  missed_check: '计划检查未执行',
  quote_unavailable: '无法获取有效的分钟行情',
  risk_account_unavailable: '观察账户暂不可核对',
  risk_account_changed: '观察账户已变化',
  risk_ledger_unavailable: '模拟成交账本暂不可读',
  risk_ledger_changed: '模拟成交账本已变化，本次估值缺失',
  risk_capital_unavailable: '账户资金暂不可核对',
  risk_equity_unavailable: '尚无可用于计算回撤的净值',
  announcement_unavailable: '公告来源暂时无法访问',
  announcement_unverified: '公告回应无法核实',
  announcement_continuity: '公告列表与上次记录无法衔接',
  announcement_coverage_unconfirmed: '公告来源这次没有返回列表，无法确认有无新增',
  announcement_window_exceeded: '公告超出本次检查可覆盖的范围',
  announcement_sample: '当前使用示例数据，无法观察真实公告',
  missed_announcement_check: '计划公告检查未执行',
  holding_ledger_unavailable: '暂时无法读取模拟持仓',
  signal_log_unavailable: '暂时无法读取历史信号',
  signal_close_unavailable: '缺少同一口径的有效收盘价',
};

function ChevronGlyph() {
  return (
    <svg className="bot-disclosure-chevron" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">
      <path d="m6 9 6 6 6-6" />
    </svg>
  );
}

function announcementStatus(rule: AnnouncementRule) {
  if (!rule.monitoring) return '观察已暂停';
  if (rule.holding_scope?.state === 'unavailable') return '暂时无法读取模拟持仓';
  if (rule.holding_scope?.state === 'empty') return '暂无股票持仓';
  if (rule.source_coverage?.stocks.some(stock => stock.state === 'unconfirmed' || stock.state === 'unknown')) {
    return '公告覆盖待确认';
  }
  return rule.baseline_established ? '仅观察' : '等待建立基线';
}

const announcementCoverageLabels = {
  pending: '待首次检查',
  checked: '来源已核对',
  unconfirmed: '覆盖待确认',
  unknown: '暂无可核对的检查记录',
};

function HoldingAnnouncementCoverage({ rule }: { rule: AnnouncementRule }) {
  const scope = rule.holding_scope;
  const coverage = rule.source_coverage;
  if (!rule.monitoring || scope?.state !== 'holding') return null;
  return (
    <>
      <p className="bot-replay-meta">
        {coverage ? `${coverage.source} · ` : ''}
        {scope.symbols} 只持仓股票，{scope.covered} 只已建立基线
      </p>
      {coverage ? (
        <details className="bot-disclosure">
          <summary>
            <span>查看公告覆盖</span>
            <ChevronGlyph />
          </summary>
          <div className="bot-disclosure-body">
            <ul className="bot-compact-list">
              {coverage.stocks.map(stock => (
                <li key={stock.symbol}>
                  {stock.symbol} · {announcementCoverageLabels[stock.state]}
                  {stock.reason && gapReasons[stock.reason] ? ` · ${gapReasons[stock.reason]}` : ''}
                </li>
              ))}
            </ul>
          </div>
        </details>
      ) : null}
    </>
  );
}

const detailTitles: Record<string, string> = {
  price_condition: '价格观察记录',
  signal_review: '信号复盘记录',
  announcement: '公告观察记录',
  holding_announcements: '公告观察记录',
  account_drawdown: '账户风控观察记录',
  holding_stop: '账户风控观察记录',
  holding_suspension: '停牌观察记录',
};

export function BotObservationReplay({
  request,
  rowClass,
  buttonClass,
  openApproval,
  eventId,
  duty,
  openDuty,
  canOpenDuty,
  jobRunLink,
}: {
  request: BotRequest;
  rowClass: string;
  buttonClass: string;
  openApproval: (id: string) => void;
  eventId?: string | null;
  duty?: { id: string; title: string };
  openDuty: (id: string) => void;
  canOpenDuty: (id: string) => boolean;
  jobRunLink?: JobRunLink;
}) {
  const [replay, setReplay] = useState<Replay | null>(null);
  const [before, setBefore] = useState<number | null>(null);
  const [reload, setReload] = useState(0);
  const [pending, setPending] = useState(true);
  const [error, setError] = useState('');
  const [changing, setChanging] = useState<string | null>(null);
  const [changeError, setChangeError] = useState('');
  const command = useRef<{ key: string; id: string } | null>(null);
  const traceAnchor = useRef<HTMLDivElement>(null);
  const [traceSelection, setTraceSelection] = useState<WhySelection>();
  const linkedDutyId = eventId ? replay?.records[0]?.responsibility_id : undefined;
  const scopedRule = duty ? replay?.rules?.find(item => item.id === duty.id) : undefined;
  const remindersEnabled = scopedRule && (
    ('alerts_enabled' in scopedRule && scopedRule.alerts_enabled) ||
    ('alerts' in scopedRule && scopedRule.alerts?.enabled)
  );
  const selectedTitle = detailTitles[replay?.records[0]?.evidence.condition.kind ?? ''] ?? '观察记录';

  useEffect(() => {
    let current = true;
    setPending(true);
    setError('');
    if (eventId) setReplay(null);
    const params = new URLSearchParams();
    if (eventId) params.set('event', eventId);
    else if (duty) params.set('responsibility', duty.id);
    if (before !== null) params.set('before', String(before));
    request<Replay>(params.size ? `/why?${params}` : '/why')
      .then(value => {
        if (!current) return;
        setReplay(previous => (eventId || before === null ? value : { ...value, records: [...(previous?.records ?? []), ...value.records] }));
      })
      .catch(reason => {
        if (current) setError(reason instanceof Error ? reason.message : '观察记录暂时无法读取。');
      })
      .finally(() => {
        if (current) setPending(false);
      });
    return () => {
      current = false;
    };
  }, [request, before, reload, eventId, duty]);

  function refresh() {
    setBefore(null);
    setReload(value => value + 1);
  }

  function trace(targetEventId: string) {
    setTraceSelection({ kind: 'event', value: targetEventId });
    requestAnimationFrame(() => traceAnchor.current?.scrollIntoView?.({ block: 'start' }));
  }

  async function changeAlerts(id: string, revision: number, enabled: boolean, generation?: number) {
    if (changing) return;
    const action = enabled ? 'revoke' : 'request';
    const permission = generation === undefined ? 'alerts' : 'price-analysis';
    const key = `${id}:${revision}:${generation ?? 'alerts'}:${action}`;
    if (command.current?.key !== key) command.current = { key, id: crypto.randomUUID() };
    setChanging(id);
    setChangeError('');
    try {
      const result = await request<{ state: string; attention_id?: string }>(`/responsibilities/${id}/${permission}`, 'POST', {
        action,
        expected_revision: revision,
        request_id: command.current.id,
        ...(generation !== undefined ? { expected_generation: generation } : {}),
      });
      command.current = null;
      if (result.attention_id) openApproval(result.attention_id);
      else if (result.state === 'suppressed') setChangeError(permission === 'alerts' ? '现有决定阻止了这项提醒授权。' : '现有决定阻止了这项研判授权。');
      else refresh();
    } catch (reason) {
      setChangeError(reason instanceof Error ? reason.message : '观察授权未更新。');
    } finally {
      setChanging(null);
    }
  }

  return (
    <section className="bot-replay-root" aria-label="观察回放">
      <div className="bot-replay-toolbar">
        <div>
          <h3>{duty?.title ?? (eventId ? selectedTitle : '观察记录')}</h3>
          {!eventId && replay ? (
            <p className="bot-replay-meta">
              最近 {replay.window_days} 天 · 上海时间
              {scopedRule ? ` · ${!scopedRule.monitoring ? '观察已暂停' : remindersEnabled ? '提醒已开启' : '仅观察'}` : ''}
            </p>
          ) : null}
        </div>
        <div className="bot-replay-toolbar-actions">
          <button type="button" className={buttonClass} disabled={pending} onClick={refresh}>
            {pending ? '更新中…' : '刷新记录'}
          </button>
          {linkedDutyId && canOpenDuty(linkedDutyId) ? (
            <button type="button" className={buttonClass} onClick={() => openDuty(linkedDutyId)}>
              查看本职责记录
            </button>
          ) : null}
        </div>
      </div>

      {pending ? <p role="status" className="bot-replay-status">正在读取观察记录…</p> : null}
      {error ? (
        <div role="alert" className="bot-inline-error-row">
          <p className="bot-inline-alert">{error}</p>
          <button type="button" className={buttonClass} onClick={() => setReload(value => value + 1)}>
            重试
          </button>
        </div>
      ) : null}
      {!pending && !error && replay?.records.length === 0 ? (
        <p className="bot-replay-empty">这段时间还没有观察记录。</p>
      ) : null}

      {changeError ? <p role="alert" className="bot-inline-alert">{changeError}</p> : null}

      <div className="bot-observation-timeline" aria-label="观察时间线">
      {replay?.records.map(record => {
        const evidence = record.evidence;
        const announcements = evidence.announcements?.length ?? 0;
        const headline =
          evidence.condition.kind === 'holding_suspension' && record.outcome === 'would_notify'
            ? '发现持仓停牌'
            : record.price_analysis && record.outcome === 'would_notify'
              ? '价格条件已命中'
              : record.outcome === 'announcement_added' && announcements
                ? `发现 ${announcements} 条新公告`
                : record.outcome === 'announcement_unchanged'
                  ? '已检查，未发现新增公告'
                  : record.outcome === 'observation_gap'
                    ? '本次观察未能确认'
                    : outcomes[record.outcome];
        const reason =
          record.outcome === 'market_closed'
            ? marketPhases[evidence.market_phase]
            : record.outcome === 'observation_gap'
              ? gapReasons[evidence.reason ?? ''] ?? '本次缺少可核实的资料'
              : '';
        if (evidence.condition.kind === 'signal_review') {
          return (
            <article className="bot-replay-record" key={record.event_id} data-outcome={record.outcome}>
              <ObservationTime value={evidence.actual_wake_at || record.observed_at} />
              <div className="bot-replay-head">
                <h4>
                  {evidence.symbol && evidence.horizon
                    ? `${evidence.symbol} · ${evidence.horizon} 个交易日信号复盘`
                    : triggerLabel(evidence.condition)}
                </h4>
              </div>
              <p className="bot-replay-headline">
                <strong>{headline}</strong>
                {reason ? ` · ${reason}` : ''}
              </p>
              {evidence.signal_date ? (
                <p className="bot-replay-meta">
                  信号日 {evidence.signal_date} · 基准日 {evidence.entry_date} · 到期日 {evidence.due_date}
                </p>
              ) : null}
              {evidence.price_return != null ? (
                <p className="bot-replay-meta">
                  收盘价 ¥{evidence.entry_close} → ¥{evidence.measured_close} · 价格变化{' '}
                  {evidence.price_return.toLocaleString('zh-CN', { style: 'percent', maximumFractionDigits: 2 })} ·{' '}
                  {evidence.adjusted ? '复权' : '未复权'}
                  {evidence.source ? ` · ${evidence.source}` : ''}
                </p>
              ) : null}
              <div className="bot-attention-actions">
                <button type="button" className={buttonClass} onClick={() => trace(record.event_id)}>
                  查看事件去向
                </button>
              </div>
            </article>
          );
        }
        return (
          <article className="bot-replay-record" key={record.event_id} data-outcome={record.outcome}>
            <ObservationTime value={evidence.actual_wake_at || record.observed_at} />
            {!duty || evidence.symbol ? (
              <div className="bot-replay-head">
                <h4>{duty && evidence.symbol ? evidence.symbol : triggerLabel(evidence.condition)}</h4>
              </div>
            ) : null}
            {!duty ? <p className="bot-replay-objective">{evidence.objective}</p> : null}
            <p className="bot-replay-headline">
              <strong>{headline}</strong>
              {reason ? ` · ${reason}` : ''}
            </p>
            {record.outcome === 'announcement_added' && announcements ? (
              <p className="bot-replay-meta">
                {evidence.announcements?.some(item => item.review?.alert_status === 'published')
                  ? '已在对话提醒'
                  : evidence.announcements?.some(item => item.review?.alert_status === 'queued')
                    ? '等待写入对话'
                    : '已记录，尚无已送达的对话提醒'}
              </p>
            ) : null}
            {evidence.reason === 'missed_check' ? (
              <MissedObservationTiming timing={evidence} />
            ) : evidence.price != null || evidence.source ? (
              <p className="bot-replay-meta">
                {[evidence.price != null ? `观察价 ¥${evidence.price}` : '', evidence.source].filter(Boolean).join(' · ')}
              </p>
            ) : null}
            {evidence.suspension ? <SuspensionNotice evidence={evidence.suspension} source={evidence.source} /> : null}
            {evidence.alert_expires_at ? <p className="bot-replay-meta">提醒有效至 {shanghaiTime(evidence.alert_expires_at)}（上海）</p> : null}
            {evidence.equity != null && evidence.drawdown_pct != null ? (
              <p className="bot-replay-meta">
                净值 ¥{evidence.equity} · 观察峰值 ¥{evidence.peak_equity} · 回撤 {evidence.drawdown_pct.toFixed(2)}%
              </p>
            ) : null}
            {evidence.peak_as_of ? <p className="bot-replay-meta">峰值时间 {shanghaiTime(evidence.peak_as_of)}（上海）</p> : null}
            {evidence.marks ? (
              <details className="bot-disclosure">
                <summary>
                  <span>查看估值依据</span>
                  <ChevronGlyph />
                </summary>
                <div className="bot-disclosure-body">
                  {evidence.available_cash != null ? <p className="bot-replay-meta">扣费后现金 ¥{evidence.available_cash}</p> : null}
                  {evidence.marks.length ? (
                    <ul className="bot-compact-list">
                      {evidence.marks.map(mark => (
                        <li key={mark.symbol}>
                          {mark.symbol} · {formatSecurityQuantity(mark.quantity, mark.quantity_unit)} × ¥{mark.price}
                          {mark.quantity_unit ? `/${mark.quantity_unit}` : ''} · {shanghaiTime(mark.price_as_of)}（上海） · {mark.source}
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="bot-replay-meta">该时点无持仓。</p>
                  )}
                </div>
              </details>
            ) : null}
            {evidence.price_as_of ? (
              <p className="bot-replay-meta">
                行情时间 {shanghaiTime(evidence.price_as_of)}（上海）
                {evidence.condition.kind === 'price_condition' && evidence.source ? ` · ${evidence.source}` : ''}
              </p>
            ) : null}
            {record.price_analysis ? <PriceAssessmentResult result={record.price_analysis} /> : null}
            {evidence.baseline_count !== undefined ? <p className="bot-replay-meta">记录最近披露日的 {evidence.baseline_count} 条既有公告。</p> : null}
            {evidence.announcements?.length ? (
              <details className="bot-disclosure" open={eventId ? true : undefined}>
                <summary>
                  <span>查看 {evidence.announcements.length} 条新增公告</span>
                  <ChevronGlyph />
                </summary>
                <div className="bot-disclosure-body">
                  <ul className="bot-announcement-list">
                    {evidence.announcements.map(item => (
                      <li key={item.event_id}>
                        <div className="bot-announcement-row">
                          <time dateTime={item.published_on}>{item.published_on}</time>{' '}
                          <a className={buttonClass} href={item.url} target="_blank" rel="noreferrer">
                            {item.title ?? item.article_id}
                          </a>
                        </div>
                        {item.review ? (
                          <div className="bot-announcement-review">
                            <div>
                              <strong>{announcementReviews[item.review.status]}</strong>
                              {item.review.status === 'material' && item.review.tag ? ` · ${item.review.tag}` : ''}
                              {item.review.retry_pending ? ' · 等待重试' : ''}
                            </div>
                            {item.review.alert_status && item.review.alert_status !== 'observe_only' ? (
                              <div className="bot-replay-meta">{announcementAlertStatus[item.review.alert_status]}</div>
                            ) : item.review.would_interrupt ? (
                              <div className="bot-replay-meta">按此结果本会在盘中提醒 · 观察期间仅记录</div>
                            ) : null}
                            {item.review.quote && item.review.page ? (
                              <blockquote>
                                {item.review.quote}
                                <br />
                                <a href={`${item.url}#page=${item.review.page}`} target="_blank" rel="noreferrer">
                                  第 {item.review.page} 页
                                </a>
                                {item.review.coverage === 'partial' ? ' · 正文只读取了一部分' : ''}
                              </blockquote>
                            ) : null}
                          </div>
                        ) : (
                          <>
                            {item.classification === 'candidate' ? (
                              <div className="bot-replay-meta">
                                建议复核{item.categories?.length ? `（${item.categories.join('、')}）` : ''}
                              </div>
                            ) : null}
                            {item.classification === 'unclassified' ? <div className="bot-replay-meta">重要性待判断</div> : null}
                            {item.classification === 'routine' ? <div className="bot-replay-meta">来源归类为例行公告</div> : null}
                          </>
                        )}
                      </li>
                    ))}
                  </ul>
                </div>
              </details>
            ) : null}
            {record.work_routes?.map(route => (
              <p className="bot-replay-meta" key={route.batch_id}>
                {route.batch_state === 'attached' && ['failed', 'paused'].includes(route.work_state)
                  ? '等待继续核对'
                  : routeStates[route.batch_state]}
                {' · '}
                {route.work_title}
              </p>
            ))}
            {evidence.reason === 'missed_announcement_check' ? (
              <p className="bot-replay-meta">计划检查时间 {shanghaiTime(evidence.scheduled_for)}（上海）</p>
            ) : null}
            <div className="bot-attention-actions">
              <button type="button" className={buttonClass} onClick={() => trace(eventId ?? record.event_id)}>
                查看事件去向
              </button>
            </div>
          </article>
        );
      })}
      </div>

      {replay?.next_before && !pending && !error ? (
        <div className="bot-replay-more">
          <button type="button" className={buttonClass} onClick={() => setBefore(replay.next_before)}>
            加载更早的记录
          </button>
        </div>
      ) : null}
      {!eventId && Boolean(replay?.rules?.length) ? (
        <details className="bot-disclosure">
          <summary>
            <span>{duty ? '观察与提醒设置' : '各项职责的观察与提醒设置'}</span>
            <ChevronGlyph />
          </summary>
          <div className="bot-disclosure-body bot-replay-options">
            {replay?.rules?.map(rule =>
            'suspension_scope' in rule ? (
              <article className={`${rowClass} bot-replay-rule`} key={rule.id}>
                <div className="bot-replay-head">
                  <h4>{rule.objective}</h4>
                  <span className="bot-mini-tag" data-active={rule.monitoring || undefined}>
                    {rule.monitoring ? (rule.alerts_enabled ? '停牌提醒已开启' : '仅观察') : '观察已暂停'}
                  </span>
                </div>
                <p className="bot-replay-condition">{triggerLabel(rule.condition)}</p>
                {rule.monitoring && rule.suspension_scope.state === 'holding' ? (
                  <>
                    <p className="bot-replay-meta">
                      最近检查 {rule.suspension_scope.symbols} 只持仓股票，{rule.suspension_scope.unconfirmed} 只状态待确认。
                    </p>
                    <p className="bot-replay-meta">最近七天发现 {rule.hits} 次停牌。</p>
                  </>
                ) : null}
                {rule.monitoring && rule.suspension_scope.state === 'pending' ? <p className="bot-replay-meta">等待交易时段首次检查。</p> : null}
                {rule.monitoring && rule.suspension_scope.state === 'empty' ? <p className="bot-replay-meta">暂无股票持仓。</p> : null}
                {rule.monitoring && rule.suspension_scope.state === 'unavailable' ? <p className="bot-replay-meta">这次未能确认持仓范围，请查看下方记录。</p> : null}
                {rule.alerts_enabled || (rule.monitoring && rule.period_elapsed && rule.valid_records > 0) ? (
                  <div className="bot-attention-actions">
                    <button
                      type="button"
                      className={buttonClass}
                      disabled={changing !== null || pending}
                      onClick={() => void changeAlerts(rule.id, rule.revision, rule.alerts_enabled)}
                    >
                      {rule.alerts_enabled ? '关闭停牌提醒' : '申请开启停牌提醒'}
                    </button>
                  </div>
                ) : rule.monitoring && !rule.period_elapsed ? (
                  <p className="bot-replay-meta">{shanghaiTime(rule.eligible_at)}（上海）后可申请提醒。</p>
                ) : rule.monitoring && !rule.valid_records ? (
                  <p className="bot-replay-meta">最近七天至少核实一条停牌时段后可申请提醒。</p>
                ) : null}
              </article>
            ) : !('baseline_established' in rule) && !('alerts_enabled' in rule) ? (
              <article className={`${rowClass} bot-replay-rule`} key={rule.id}>
                <div className="bot-replay-head">
                  <h4>{rule.objective}</h4>
                  <span className="bot-mini-tag" data-active={rule.monitoring || undefined}>
                    {rule.monitoring ? '收盘后核对，结果仅记在回放' : '观察已暂停'}
                  </span>
                </div>
                <p className="bot-replay-condition">{triggerLabel(rule.condition)}</p>
              </article>
            ) : 'baseline_established' in rule ? (
              <article className={`${rowClass} bot-replay-rule`} key={rule.id}>
                <div className="bot-replay-head">
                  <h4>{rule.objective}</h4>
                  <span className="bot-mini-tag" data-active={rule.monitoring || undefined}>{announcementStatus(rule)}</span>
                </div>
                <p className="bot-replay-condition">{triggerLabel(rule.condition)}</p>
                {rule.condition.kind === 'holding_announcements' && rule.condition.review_documents ? (
                  <p className="bot-replay-meta">
                    {rule.review_enabled
                      ? rule.alerts?.enabled
                        ? '重大公告提醒已开启'
                        : '核对公告正文，结果仅记在回放'
                      : '正文核对已暂停'}
                  </p>
                ) : null}
                <HoldingAnnouncementCoverage rule={rule} />
                {rule.alerts ? (
                  <>
                    <p className="bot-replay-meta">
                      最近七天核对 {rule.alerts.reviewed} 批，符合提醒条件 {rule.alerts.would_alert} 次
                    </p>
                    {rule.alerts.can_request || rule.alerts.enabled ? (
                      <div className="bot-attention-actions">
                        <button
                          type="button"
                          className={buttonClass}
                          disabled={changing !== null || pending}
                          onClick={() => rule.alerts && void changeAlerts(rule.id, rule.alerts.revision, rule.alerts.enabled)}
                        >
                          {rule.alerts.enabled ? '关闭重大公告提醒' : '申请开启重大公告提醒'}
                        </button>
                      </div>
                    ) : !rule.alerts.period_elapsed ? (
                      <p className="bot-replay-meta">{shanghaiTime(rule.alerts.eligible_at)}（上海）后可申请提醒。</p>
                    ) : !rule.alerts.reviewed ? (
                      <p className="bot-replay-meta">最近七天内至少核对一批公告后可申请提醒。</p>
                    ) : null}
                  </>
                ) : null}
              </article>
            ) : (
              <article className={`${rowClass} bot-replay-rule`} key={rule.id}>
                <div className="bot-replay-head">
                  <h4>{rule.objective}</h4>
                  <span className="bot-mini-tag" data-active={rule.monitoring || undefined}>
                    {rule.monitoring
                      ? [rule.alerts_enabled && '对话提醒已开启', rule.analysis?.enabled && '自动研判已开启'].filter(Boolean).join(' · ') || '仅观察'
                      : '观察已暂停'}
                  </span>
                </div>
                <p className="bot-replay-condition">{triggerLabel(rule.condition)}</p>
                <p className="bot-replay-meta">
                  最近七天命中 {rule.hits} 次，有效观察记录 {rule.valid_records} 条
                </p>
                <div className="bot-attention-actions">
                  {rule.alerts_enabled || (rule.period_elapsed && rule.valid_records > 0 && rule.monitoring) ? (
                    <button
                      type="button"
                      className={buttonClass}
                      disabled={changing !== null || pending}
                      onClick={() => void changeAlerts(rule.id, rule.revision, rule.alerts_enabled)}
                    >
                      {rule.alerts_enabled ? '关闭对话提醒' : '申请开启对话提醒'}
                    </button>
                  ) : !rule.period_elapsed ? (
                    <p className="bot-replay-meta">{shanghaiTime(rule.eligible_at)}（上海）后可申请提醒。</p>
                  ) : !rule.valid_records ? (
                    <p className="bot-replay-meta">有有效行情记录后可申请提醒。</p>
                  ) : null}
                  {rule.analysis && (rule.analysis.enabled || rule.analysis.can_request) ? (
                    <button
                      type="button"
                      className={buttonClass}
                      disabled={changing !== null || pending}
                      onClick={() => void changeAlerts(rule.id, rule.revision, rule.analysis!.enabled, rule.analysis!.generation)}
                    >
                      {rule.analysis.enabled ? '关闭价格研判' : '申请开启价格研判'}
                    </button>
                  ) : null}
                </div>
              </article>
            ),
            )}
          </div>
        </details>
      ) : null}

      {traceSelection ? (
        <div ref={traceAnchor}>
          <BotWhyPanel
            key={traceSelection?.value ?? ''}
            initial={traceSelection}
            request={request}
            openApproval={openApproval}
            buttonClass={buttonClass}
            jobRunLink={jobRunLink}
          />
        </div>
      ) : null}
    </section>
  );
}
