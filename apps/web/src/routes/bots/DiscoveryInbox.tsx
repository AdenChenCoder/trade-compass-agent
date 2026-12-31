import { BotDiscoveryReport, PendingReviews, deliveryText, focusStudy, type FollowupState, type NativeReview } from '../../../../shared/BotDiscoveryReport';
import { studyFound } from '../../../../shared/research-notice';
import { useEffect, useState } from 'react';
import { DiscoveryWork } from './DiscoveryWork';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ChevronRight } from 'lucide-react';
import { botApi, BotApiError } from '@/lib/bot-api';
import { MarkdownRenderer } from '@/components/ui/MarkdownRenderer';
import { Button } from '@/components/ui/button';

type Reaction = 'useful' | 'not_useful' | 'clear';
type Receipt = { revision: number; reaction: Reaction | null };
type Condition = { state: 'unverified' } | {
  kind: 'new_report' | 'new_filing' | 'close' | 'comparison';
  report_after?: string | null;
  operator: 'gte' | 'lte' | null;
  threshold: number | null;
  until: string;
  covered_until?: string;
  on_hit: string;
  on_expiry: 'review' | 'expire';
  last: string | null;
  incomplete: number;
  state: 'waiting' | 'taken_over' | 'recorded' | 'expired' | 'window_ended' | 'revoked' | 'interrupted' | 'superseded' | 'ready' | 'running' | 'settled';
  cause?: 'hit' | 'expiry';
  next_id?: string;
};
type Maturity =
  | { state: 'pending' | 'expired' | 'revoked' | 'gap'; sessions: number }
  | { state: 'unverified' }
  | { state: 'scored'; sessions: number; end: string; peers: number; stock_pct: number; median_pct: number; excess_pp: number };
type Assumption = { pe: number; required_cumulative_yuan: number; reported_minus_required_yuan: number };
type PricingCase = { gap: string } | {
  period: string; issued: string; visible: string; before: string; observations: number; reported_yuan: number;
  prior_close: Assumption; prior_median: Assumption; sign_changes: boolean; version_later: boolean;
};
type ForecastCase = {
  pe: number; required_cumulative_yuan: number; required_vs_guidance: 'above' | 'inside' | 'below' | 'rounding';
};
type Forecast = { period: string; gap: string; missing?: string[] } | {
  period: string; issued: string; low: number; high: number; first_seen: string; before: string;
  partial: boolean; observations: number; position_changes?: boolean;
  prior_close: ForecastCase; prior_median?: ForecastCase;
  selected?: ForecastCase & { first: string; sessions: number; reason: string };
  components: { period: string; amount_yuan: number; article?: string; page?: number; step_yuan?: number }[];
};
type Outlook = {
  period: string; first_seen: string; issued: string; low: number; high: number; previous: number | null;
  before: string; price_pct: number | null; peer_pct: number | null; peers: number; gap: string | null;
  quarter?: {
    baseline: string; announced: string; visible: string; reported_yuan: number; low_yuan: number; high_yuan: number;
  };
  recurring?: { gap: string } | { gap: null; low: number; high: number; previous: number | null };
};
type Reference = 'prior_close' | 'prior_median' | 'selected';
type PriceTest = {
  source: 'report' | 'guidance'; period: string; first: string; visible: string; partial: boolean;
  cash_basis?: {
    before: string;
    events: { article: string; issued: string; record: string; ex: string; cash_per_share: number; amount_page: number }[];
  };
  break_even: null | {
    low_pe: number; high_pe: number;
    changes: Partial<Record<Reference, { pe: number; low_pct: number; high_pct: number }>>;
  };
  estimates: { year: number; earlier: number; overlap: number; later: number; conflicts: number }[];
  truncated: boolean;
};
type Reading = {
  pricing_tests?: PriceTest[];
  forecast?: Forecast;
  outlook?: Outlook;
  quarter_comparison?: { previous_yuan: number; low_change_yuan: number; high_change_yuan: number };
  recurring_change?: 'up_up' | 'up_down' | 'down_up' | 'down_down' | 'mixed' | 'unknown';
  recurring_quarter?: {
    baseline: string; reported_yuan: number; low_yuan: number; high_yuan: number;
    previous_yuan?: number; low_change_yuan?: number; high_change_yuan?: number;
  };
  peer_response?: { direction: 'ahead' | 'behind' | 'level'; excess_pp: number; use: 'cited' | 'unused' | 'historical' };
  conflict: boolean;
  scenario?: PricingCase;
  movement?: { first: string; price: number; multiple: number; implied: number };
  release?: { period: string; guidance: string; issued: string; visible: string; low: number; high: number; actual: number };
};
type TopicSelection = { state: 'unverified' } | {
  state: 'verified';
  industry_question: string;
  industry_reason: string;
  question: string;
  reason: string;
  alternative: { board: string; question: string; test: string } | null;
};
type Study = {
  takeover_revision?: number;
  hypothesis_check?: { finding: 'unverified' } | {
    finding: 'supported' | 'refuted' | 'unresolved'; reason: string; limitation: string;
  };
  briefing?: { at: string };
  delivery?: { parent?: string | null; status: string; kind: string | null; reason: string | null };
  correction?: string;
  id: string;
  subject: string;
  name: string;
  quote_origin?: { state: 'same_day' | 'backfill' | 'unknown'; captured_on: string | null };
  board: string;
  day: string;
  status: 'current' | 'historical' | 'superseded';
  review: boolean;
  signal: 'risk' | 'opportunity' | 'none';
  why_now: string;
  reason: string;
  alternative: string;
  expectation: { implied: string; variant: string; catalyst: string; invalidate: string };
  until: string | null;
  follow_up: string | null;
  condition?: Condition | null;
  selection?: TopicSelection | null;
  previous?: { id: string; day: string; cause: 'hit' | 'expiry' } | null;
  evidence: { kind: string; day: string; status: string; article?: string; page?: number; through?: number; truncated?: boolean; quote?: string; reused?: boolean }[];
  feedback: Receipt;
  market?: Reading | null;
  outcome?: Maturity | null;
};
type SectorCheck = {
  question: string;
  match: Record<string, string>;
  boards: number;
  tested: number;
  matched: number;
  unknown: number;
  without_title: number;
  opened: { board: string; tested: number; matched: number; unknown: number }[];
};
type Allocation = { state: 'unverified' } | {
  state: 'open' | 'checking' | 'stopped' | 'exhausted' | 'no_eligible';
  reason?: string;
  checks?: SectorCheck[] | null;
  directions: {
    board: string;
    question: string;
    reason: string;
    candidates: number;
    completed: boolean;
    studies: string[];
    pending: { subject: string; question: string } | null;
    alternative: { board: string; question: string; test: string } | null;
  }[];
};
type Inbox = {
  managed?: boolean;
  native_reviews?: NativeReview[];
  control?: { available: 'pause' | 'resume' | null; busy: boolean; revision: number };
  active: boolean;
  status: string;
  day: string | null;
  waiting?: { reason: 'daily_limit'; reset_at: string } | { reason: 'reserved_for_user' } | null;
  allocation?: Allocation | null;
  items: Study[];
};

const progress: Record<string, string> = {
  waiting: '等待首个观察日', not_started: '尚未开始研究', pending: '研究尚未完成',
  fetch: '正在核对资料', running: '正在研究', paused: '主动研究已暂停', revoked: '研究授权已撤回',
  receipt_pending: '上次取证结果尚未确认', incomplete: '研究中断，以下仅含已保存的结论',
  sealed: '本期研究已结束',
};
const evidenceStatus: Record<string, string> = {
  not_started: '未取得', observed: '已取得', snapshot: '已存档', unavailable: '资料不足', execution_failed: '获取失败',
};

function FollowupControl({ botId, id, control, enabled }: {
  botId: string; id: string; control: FollowupState; enabled: boolean;
}) {
  const client = useQueryClient();
  const change = useMutation({
    mutationFn: (action: 'pause' | 'resume') => botApi(`/${botId}/discovery/control`, 'POST', {
      action, study_id: id, expected_revision: control.revision, request_id: crypto.randomUUID(),
    }),
    retry: false,
    onSettled: () => client.invalidateQueries({ queryKey: ['bots', botId, 'discovery'] }),
  });
  if (control.state === 'taken_over') return <p>已由你接管，Bot 不再跟踪这项判断。</p>;
  const paused = control.state === 'paused';
  return <>
    {paused && <p>已暂停这项跟踪和提醒。</p>}
    {enabled && <>
      <Button size="sm" variant="outline" disabled={change.isPending}
        onClick={() => change.mutate(paused ? 'resume' : 'pause')}>
        {change.isPending ? '正在更新…' : paused ? '恢复这项跟踪' : '暂停这项跟踪'}
      </Button>
      {!change.isPending && <Takeover botId={botId} study={{ id, takeover_revision: control.revision }} />}
    </>}
    {change.isError && <p role="alert">{change.error instanceof BotApiError
      ? change.error.message : '无法确认跟踪状态，请刷新核对。'}</p>}
  </>;
}

function NativeReport({ botId, entry, enabled, managed }: {
  botId: string; entry: NativeReview; enabled: boolean; managed?: boolean;
}) {
  return <BotDiscoveryReport entry={entry} chevron={<ChevronRight size={16} aria-hidden="true" />}
    renderReport={text => <MarkdownRenderer components={{ img: ({ alt }) => <>{alt}</> }}>{text}</MarkdownRenderer>}
    controls={(id, control) => <>
      <FollowupControl key={control.revision} botId={botId} id={id} control={control} enabled={enabled} />
      {enabled && managed && control.state === 'active' &&
        <DiscoveryWork key={id + '/' + control.revision} botId={botId} study={id} revision={control.revision} />}
    </>}
    feedback={name => <Feedback botId={botId} study={{ ...entry, name }} enabled={enabled} />} />;
}

function Feedback({ botId, study, enabled }: { botId: string; study: Pick<Study, 'name' | 'id' | 'feedback'>; enabled: boolean }) {
  const client = useQueryClient();
  const key = ['bots', botId, 'discovery'];
  const mutation = useMutation({
    mutationFn: (reaction: Reaction) => botApi<Receipt & { study_id: string }>(
      `/${botId}/discovery/feedback`, 'POST', {
        study_id: study.id, reaction, expected_revision: study.feedback.revision, request_id: crypto.randomUUID(),
      }),
    retry: false,
    onSuccess: async (result) => {
      await client.cancelQueries({ queryKey: key });
      client.setQueryData<Inbox>(key, (old) => old && ({
        ...old,
        native_reviews: old.native_reviews?.map(item => item.id === result.study_id && item.feedback.revision < result.revision
          ? { ...item, feedback: { revision: result.revision, reaction: result.reaction } } : item),
        items: old.items.map((item) => item.id === result.study_id && item.feedback.revision < result.revision
          ? { ...item, feedback: { revision: result.revision, reaction: result.reaction } } : item),
      }));
      await client.invalidateQueries({ queryKey: key });
    },
  });
  const chosen = study.feedback.reaction;
  const recorded = chosen === 'useful' || chosen === 'not_useful';
  if (!enabled && !recorded && !mutation.error && !mutation.isPending) return null;
  const disabled = !enabled || mutation.isPending || mutation.isError;
  return (
    <div className="bot-research-feedback" role="group" aria-label={`${study.name}的研究反馈`}>
      {enabled ? (
        <>
          {(['useful', 'not_useful'] as const).map((value) => (
            <Button key={value} variant="outline" size="sm" aria-pressed={chosen === value}
              disabled={disabled || chosen === value} onClick={() => mutation.mutate(value)}>
              {value === 'useful' ? '有帮助' : '没帮助'}
            </Button>
          ))}
          {recorded && <Button variant="ghost" size="sm" disabled={disabled}
            onClick={() => mutation.mutate('clear')}>撤回</Button>}
        </>
      ) : recorded && <span>已标记为{chosen === 'useful' ? '有帮助' : '没帮助'}</span>}
      <span role="status">
        {mutation.isPending ? '保存中…' : mutation.data?.revision === study.feedback.revision
          ? chosen === 'clear' ? '已撤回' : '反馈已保存' : null}
      </span>
      {mutation.error && (
        <div role="alert">
          {mutation.error instanceof BotApiError ? mutation.error.message : '无法确认反馈是否已保存，请刷新核对。'}
          <Button variant="ghost" size="sm" onClick={async () => {
            await client.invalidateQueries({ queryKey: key });
            mutation.reset();
          }}>刷新反馈</Button>
        </div>
      )}
    </div>
  );
}

const yuan = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 });
const percent = (n: number) => `${n.toFixed(2)}%`;

const comparisonGap: Record<string, string> = {
  latest_report_version_unavailable: '缺少当时可核实的最新财报版本。',
  missing_rolling_component: '可比财务期间不完整。',
  insufficient_price_history: '行情没有覆盖披露前的交易日。',
  before_quote_window: '选题时的行情没有覆盖预告前一个交易日。',
  missing_quote_window: '选题时没有取得这段行情。',
  classification: '期间行业分类发生变化。',
  missing_quote_or_shares: '缺少可比的股本或股价资料。',
  quote_version_mismatch: '同一天查到的行情版本不一致。',
  price_basis_changed: '前后价格口径可能发生变化。',
  share_base_changed: '期间股本发生变化。',
  missing_session: '期间有交易日缺少可比报价。',
  missing_positive_prior_multiple: '披露前缺少可用的正市盈率。',
  conflicting_guidance_comparison: '预告中的比较数或金额区间与其他披露不一致。',
  ambiguous_later_guidance: '最近的预告区间不完整或有冲突。',
  nonpositive_trailing_range: '按预告下限推算的滚动利润不为正，无法用正市盈率比较。',
};
const position = {
  above: '高于预告上限', inside: '在预告范围内', below: '低于预告下限',
  rounding: '接近预告边界，取整可能改变结论',
};

function ForecastScenario({ data }: { data: Forecast }) {
  const title = <dt>截至 {data.period} 的业绩预告</dt>;
  if ('gap' in data) {
    const missing = data.missing?.join('、');
    return <>{title}<dd>按统一口径暂时无法核对。{missing ? `缺少 ${missing} 的可比归母净利润。` :
      comparisonGap[data.gap] ?? '缺少可比的财务或行情依据。'}</dd></>;
  }
  const { prior_close: close, prior_median: middle, selected } = data;
  return (
    <>
      {title}
      <dd>{data.issued} 预告累计归母净利润 {yuan.format(data.low)}
        {data.high !== data.low && ` 至 ${yuan.format(data.high)}`} 元，实际结果仍待核实。
        {data.partial && '可查预告可能不完整。'}</dd>
      <dd>{data.first_seen !== data.issued && `最早查到的预告日期为 ${data.first_seen}。`}
        按预告日前一交易日（{data.before}）的滚动市盈率 {close.pe.toFixed(2)} 倍计算，
        研究日市值所需的累计归母净利润为 {yuan.format(close.required_cumulative_yuan)} 元，{position[close.required_vs_guidance]}。</dd>
      {selected && <dd>本次另看 {selected.first} 至 {data.before} 的 {selected.sessions} 个交易日。
        {selected.reason} 以这段时间的中位数 {selected.pe.toFixed(2)} 倍计算，
        所需利润为 {yuan.format(selected.required_cumulative_yuan)} 元，{position[selected.required_vs_guidance]}。</dd>}
      {middle
        ? <dd>改用此前 {data.observations} 个可比交易日的中位数 {middle.pe.toFixed(2)} 倍，
          所需利润为 {yuan.format(middle.required_cumulative_yuan)} 元，{position[middle.required_vs_guidance]}。
          {data.position_changes && '换用不同基准，结论会改变。'}</dd>
        : <dd>只有一个可比交易日，缺少其他基准交叉核对。</dd>}
      {data.components.filter(row => row.article).map(row =>
        <dd key={row.period}>{row.step_yuan
          ? <>预告原文第 {row.page} 页列出 {row.period} 的同期归母净利润约 {yuan.format(row.amount_yuan)} 元，
            末位折合 {yuan.format(row.step_yuan)} 元。</>
          : <>按 {row.period} 原披露第 {row.page} 页的归母净利润 {yuan.format(row.amount_yuan)} 元估算，
            若报表口径有调整，需重新核对。</>}</dd>)}
      <dd>历史估值假设不能确定市场预期或上涨空间。</dd>
    </>
  );
}

function ReportScenario({ data }: { data: PricingCase }) {
  if ('gap' in data) {
    return <><dt>已披露财报的估值假设</dt><dd>暂时无法核对。{comparisonGap[data.gap] ?? '缺少可比的财务或行情依据。'}</dd></>;
  }
  const close = data.prior_close;
  return (
    <>
      <dt>按 {data.issued} 披露前的估值反推</dt>
      <dd>若沿用 {data.before} 的滚动市盈率 {close.pe.toFixed(2)} 倍，要支撑研究日市值，
        截至 {data.period} 的累计归母净利润需达 {yuan.format(close.required_cumulative_yuan)} 元，
        实际为 {yuan.format(data.reported_yuan)} 元。
        {data.version_later && `采用截至 ${data.visible} 可核对的版本。`}</dd>
      {data.observations > 1 && <dd>若改用此前 {data.observations} 个可比交易日的中位数
        {data.prior_median.pe.toFixed(2)} 倍，所需利润为 {yuan.format(data.prior_median.required_cumulative_yuan)} 元。
        {data.sign_changes && '换用不同基准，实绩能否超过门槛的结论会改变。'}</dd>}
      <dd>以上是历史估值假设，不能据此确定市场预期或上涨空间。</dd>
    </>
  );
}

function InitialOutlook({ row, day, forecast, relative }: {
  row: Outlook; day: string; forecast?: Forecast; relative?: Reading['peer_response'];
}) {
  const repeated = forecast && !('gap' in forecast) && forecast.period === row.period
    && forecast.issued === row.issued && forecast.low === row.low && forecast.high === row.high;
  return (
    <>
      <dt>选题时可见的预告 · 截至 {row.period}</dt>
      {!repeated && (
        <dd>{row.issued} 预告累计归母净利润 {yuan.format(row.low)}
          {row.low !== row.high && ` 至 ${yuan.format(row.high)}`} 元，选题时尚未核实实绩。</dd>
      )}
      <dd>{row.previous == null ? '缺少上年同期可比数。' : `选题资料中的上年同期为 ${yuan.format(row.previous)} 元。`}
        {(!repeated || row.first_seen === row.issued) && `首份可查预告日期为 ${row.first_seen}。`}</dd>
      {row.price_pct != null && row.peer_pct != null
        ? <dd>{row.before} 至 {day}，股价变动 {percent(row.price_pct)}，
          其余 {row.peers} 家可比同行的涨跌幅中位数为 {percent(row.peer_pct)}。</dd>
        : <dd>{row.gap === 'thin_peer_sample'
          ? `只有 ${row.peers} 家可比同行，无法可靠比较这段行情。`
          : comparisonGap[row.gap ?? ''] ?? '这段行情暂时无法与同行比较。'}</dd>}
      {relative && <dd>
        {relative.direction === 'level'
          ? '相对同行中位数的差值四舍五入后为 0.00 个百分点。'
          : `按未取整的涨跌幅计算，个股${relative.direction === 'ahead' ? '领先' : '落后'}同行中位数 ${Math.abs(relative.excess_pp).toFixed(2)} 个百分点。`}
        {relative.use === 'unused' && '本次判断未采用这项比较。'}
        {relative.use === 'historical' && '此处为行情复算，原判断中的相对表现未经核对。'}
      </dd>}
    </>
  );
}

function amountRange(low: number, high: number) {
  return low === high ? yuan.format(low) : `${yuan.format(low)} 至 ${yuan.format(high)}`;
}

const adjustedGaps: Record<string, string> = {
  unavailable: '暂时查不到同日的扣非归母预告。',
  execution_failed: '扣非归母预告获取失败。',
  different_version: '扣非与归母预告的最新日期不同，暂不合并比较。',
  incomplete_range: '扣非归母预告的区间不完整，暂无法比较。',
  not_reported: '未匹配到同日的扣非归母预告。',
};

function AdjustedEarnings({ data }: { data: Reading }) {
  const r = data.outlook?.recurring;
  if (!r || data.conflict) return null;
  if (r.gap !== null) return <dd>{adjustedGaps[r.gap] ?? '扣非归母预告暂不可比。'}</dd>;
  const q = data.recurring_quarter;
  return (
    <>
      <dt>同日披露的累计扣非归母预告</dt>
      <dd>{amountRange(r.low, r.high)} 元。{r.previous == null
        ? '缺少上年同期可比数。' : `上年同期为 ${yuan.format(r.previous)} 元。`}</dd>
      {data.recurring_change === 'up_down' && <dd>累计归母预计同比改善，扣非后预计同比回落。</dd>}
      {data.recurring_change === 'down_up' && <dd>累计归母预计同比回落，扣非后预计同比改善。</dd>}
      {q && <>
        <dt>按预告推算的单季扣非归母净利润</dt>
        <dd>扣除截至 {q.baseline} 已披露的累计扣非归母 {yuan.format(q.reported_yuan)} 元，
          得到 {amountRange(q.low_yuan, q.high_yuan)} 元。</dd>
        <dd>{q.previous_yuan != null && q.low_change_yuan != null && q.high_change_yuan != null
          ? `上年同季推算为 ${yuan.format(q.previous_yuan)} 元，同比差额为 ${amountRange(q.low_change_yuan, q.high_change_yuan)} 元。`
          : '缺少可核对的上年单季扣非对照。'}</dd>
      </>}
    </>
  );
}

function QuarterEstimate({ data }: { data: Reading }) {
  const q = data.outlook?.quarter;
  if (!q || data.conflict) return null;
  const prior = data.quarter_comparison;
  return (
    <>
      <dt>按预告推算的单季归母净利润</dt>
      <dd>从累计预告中扣除截至 {q.baseline} 已披露的累计归母 {yuan.format(q.reported_yuan)} 元，
        得到 {amountRange(q.low_yuan, q.high_yuan)} 元。{q.visible !== q.announced && `基期使用 ${q.visible} 可见版本。`}</dd>
      <dd>{prior
        ? `上年同季推算为 ${yuan.format(prior.previous_yuan)} 元，同比差额为 ${amountRange(prior.low_change_yuan, prior.high_change_yuan)} 元。`
        : '缺少可核对的上年单季对照。'}预告取整、财报重述都可能影响推算。</dd>
    </>
  );
}

function EvidenceAtDecision({ data, day }: { data: Reading; day: string }) {
  const { movement, release } = data;
  return (
    <>
      {release && (
        <>
          <dt>截至 {release.period} 的归母净利润</dt>
          <dd>{release.guidance} 预告 {yuan.format(release.low)}
            {release.high !== release.low && ` 至 ${yuan.format(release.high)}`} 元，
            {release.issued} 披露 {yuan.format(release.actual)} 元。
            {release.visible !== release.issued && `使用 ${release.visible} 可见版本。`}</dd>
        </>
      )}
      {movement && (
        <>
          <dt>{movement.first} 至 {day} 的定价变化</dt>
          <dd>收盘价 {percent(movement.price)}，滚动市盈率 {percent(movement.multiple)}。
            按两者推算的每股盈利变化为 {percent(movement.implied)}，仅作历史比较。</dd>
        </>
      )}
      {data.scenario && <ReportScenario data={data.scenario} />}
      {data.outlook && <InitialOutlook row={data.outlook} day={day} forecast={data.forecast} relative={data.peer_response} />}
      <QuarterEstimate data={data} />
      <AdjustedEarnings data={data} />
      {data.forecast && <ForecastScenario data={data.forecast} />}
      {data.conflict && <dd>不同来源的{data.outlook ? '记录' : '披露版本'}不一致，相关数字仍需核对。</dd>}
    </>
  );
}

const priceReferences: Record<Reference, string> = {
  prior_close: '披露前收盘', prior_median: '披露前可比期中位数', selected: '研究选用的区间',
};

function PricingEvidence({ cases }: { cases: PriceTest[] }) {
  const multiple = cases.some(c => c.break_even);
  const reports = cases.some(c => c.estimates.length);
  const comparison = (n: number) => n !== 0 && Math.abs(n) < 0.005
    ? `${n < 0 ? '下降' : '上升'}不足 0.005%` : percent(n);
  const ratio = (n: number) => n < 0.005 ? '不足 0.005' : yuan.format(n);
  return (
    <details className="bot-research-origin">
      <summary>{multiple ? (reports ? '估值敏感性与研报时点' : '估值敏感性') : '研报时点'}</summary>
      {cases.map(({ source, period, first, visible, break_even: test, estimates, truncated, partial, cash_basis }) => (
        <dl key={source}>
          <dt>{period} {source === 'report' ? '财报' : '预告'}</dt>
          <dd>{first === visible ? `披露于 ${first}。` : `从 ${first} 披露至 ${visible} 可见版本。`}
            {partial && '可查预告可能不完整。'}</dd>
          {test && <>
            {cash_basis && <>
              {cash_basis.events.map(event => (
                <dd key={event.article}>{event.record} 登记，{event.ex} 除息，每股税前派发 {event.cash_per_share} 元
                  （{event.issued} 实施公告第 {event.amount_page} 页）。</dd>
              ))}
              <dd>若上述现金分红能解释报价差异，可用 {cash_basis.before} 及此前的估值作参考。原区间涨跌仍不可直接比较。</dd>
            </>}
            <dd>按{source === 'report' ? '实绩' : '预告'}推算的滚动归母净利润，维持观察日股价所需市盈率为
              {' '}{ratio(test.low_pe)}
              {ratio(test.high_pe) !== ratio(test.low_pe) && ` 至 ${ratio(test.high_pe)}`} 倍。</dd>
            {(Object.keys(priceReferences) as Reference[]).map(key => {
              const row = test.changes[key];
              if (!row) return null;
              const a = comparison(row.low_pct), b = comparison(row.high_pct);
              return <dd key={key}>相对{priceReferences[key]} {row.pe.toFixed(2)} 倍，所需变化为
                {' '}{a === b ? a : `${a} 至 ${b}`}。</dd>;
            })}
          </>}
          {estimates.map(r => (
            <dd key={r.year}>{r.year} 年盈利预测，披露前 {r.earlier} 家，
              {first === visible ? '同日' : '披露至可见版本期间'} {r.overlap} 家，之后 {r.later} 家。
              {r.conflicts > 0 && `另有 ${r.conflicts} 家同日预测不一致，未计入。`}</dd>
          ))}
          {truncated && estimates.length > 0 && <dd>仅有部分研报可用。</dd>}
        </dl>
      ))}
      {multiple && <p>负数表示对应盈利下市盈率可以回落，正数表示仍需上升。倍数变化不等于预期收益。</p>}
      {reports && <p>每家机构按各财年最新可用研报统计。发布时间无法证明预测已考虑新披露。</p>}
    </details>
  );
}

function FollowThrough({ outcome }: { outcome: Maturity }) {
  if (outcome.state === 'scored') {
    const direction = outcome.excess_pp > 0 ? '高于' : '低于';
    return (
      <>
        <dt>后续 {outcome.sessions} 个交易日 · 截至 {outcome.end}</dt>
        <dd>该股 {percent(outcome.stock_pct)}，研究当日的 {outcome.peers} 家同行中位数 {percent(outcome.median_pct)}。
          {Math.abs(outcome.excess_pp) < 0.005 ? '两者差距不足 0.005 个百分点。'
            : `该股${direction}同行中位数 ${Math.abs(outcome.excess_pp).toFixed(2)} 个百分点。`}</dd>
      </>
    );
  }
  const text = outcome.state === 'unverified' ? '后续数据无法核对，暂不展示比较。'
    : outcome.state === 'gap' ? '同期行情不足，无法与同行比较。'
    : outcome.state === 'pending' ? `尚未收齐后续 ${outcome.sessions} 个交易日的行情。`
    : outcome.state === 'revoked' ? '授权已撤回，后续比较已停止。' : '本期观察已结束，未满比较期限。';
  return <><dt>后续表现</dt><dd>{text}</dd></>;
}

function ConditionHistory({ item, jump }: { item: Condition; jump: (id: string) => void }) {
  if (item.state === 'unverified') {
    return <><dt>条件跟踪</dt><dd>跟踪记录无法核对，暂不展示触发结果。</dd></>;
  }
  const trigger = item.kind === 'comparison' ? '关联比较的前提被反证' : item.kind === 'new_filing' ? '出现新公告' : item.kind === 'new_report'
    ? (item.report_after ? `披露报告期晚于 ${item.report_after} 的财报` : '披露新一期财报')
    : `收盘价${item.operator === 'gte' ? '达到或高于' : '达到或低于'} ${item.threshold} 元`;
  const status = {
    waiting: '等待条件出现', recorded: '仅有此前的跟踪记录', expired: '已到期，未发起复核',
    taken_over: '已由你接管，Bot 不再跟踪', revoked: '授权已撤回', interrupted: '跟踪中断', superseded: '依据已更新',
    ready: '等待复核', running: '正在复核', settled: '已复核',
    window_ended: '观察期已结束，未等到复核',
  }[item.state];
  return (
    <>
      <dt>条件跟踪 · {status}</dt>
      {item.kind === 'comparison'
        ? <dd>{trigger}，需要重新核实这项判断。</dd>
        : <dd>原定条件为 {item.until} 前（含当日）{trigger}。{item.on_hit}</dd>}
      {item.last && <dd>{item.last} {item.cause === 'hit' ? '满足条件。'
        : item.cause === 'expiry' ? '因到期复核，未确认满足条件。' : '为最后一次检查日。'}</dd>}
      {item.incomplete > 0 && <dd>有 {item.incomplete} 次检查缺少可核对的资料。</dd>}
      {item.covered_until && item.covered_until < item.until && ['waiting', 'recorded', 'window_ended'].includes(item.state)
        ? <dd>本期只覆盖至 {item.covered_until}，之后的变化不在本次跟踪范围内。</dd>
        : item.state === 'waiting' && item.on_expiry === 'review' && <dd>计划到期时再次复核。</dd>}
      {item.next_id && <dd>
        <Button variant="outline" size="sm" onClick={() => jump(item.next_id!)}>查看这次复核</Button>
      </dd>}
    </>
  );
}

function SelectionHistory({ selection, board }: { selection: TopicSelection; board: string }) {
  if (selection.state === 'unverified') {
    return <p className="bot-muted">无法核对当时的选题记录。</p>;
  }
  const other = selection.alternative;
  return (
    <details className="bot-research-origin">
      <summary>为什么选中这家公司</summary>
      <dl>
        <dt>最初的问题 · {board}</dt>
        <dd>{selection.industry_question}</dd><dd>{selection.industry_reason}</dd>
        <dt>从同行中选出的理由</dt>
        <dd>{selection.reason}</dd><dd>{selection.question}</dd>
        {other && <>
          <dt>同时考虑的方向 · {other.board}</dt><dd>{other.question}</dd>
          <dt>什么会改变取舍</dt><dd>{other.test}</dd>
        </>}
      </dl>
    </details>
  );
}

function Takeover({ botId, study }: { botId: string; study: Pick<Study, 'id' | 'takeover_revision'> }) {
  const [confirming, setConfirming] = useState(false);
  const client = useQueryClient();
  const mutation = useMutation({
    mutationFn: () => botApi(`/${botId}/discovery/control`, 'POST', {
      action: 'takeover', study_id: study.id, expected_revision: study.takeover_revision, request_id: crypto.randomUUID(),
    }),
    retry: false,
    onSettled: () => client.invalidateQueries({ queryKey: ['bots', botId, 'discovery'] }),
  });
  if (!confirming) return <Button size="sm" variant="outline" onClick={() => setConfirming(true)}>接管这项跟踪</Button>;
  return <>
    <p>接管后，Bot 将停止这项跟踪和待发提醒，保留已有记录。其他研究继续运行。</p>
    <Button size="sm" variant="outline" disabled={mutation.isPending} onClick={() => mutation.mutate()}>
      {mutation.isPending ? '正在接管…' : '确认接管'}
    </Button>
    <Button size="sm" variant="ghost" disabled={mutation.isPending} onClick={() => setConfirming(false)}>取消</Button>
    {mutation.isError && <p role="alert">{mutation.error instanceof BotApiError
      ? mutation.error.message : '无法确认接管结果，请刷新核对。'}</p>}
  </>;
}

function ResearchRecord({ study, botId, enabled, jump }: {
  study: Study; botId: string; enabled: boolean; jump: (id: string) => void;
}) {
  const label = study.delivery?.kind === 'correction' ? '研究更正' : !study.review ? '研究记录' : study.signal === 'opportunity' ? '机会复核' : '风险复核';
  const { implied, variant, catalyst, invalidate } = study.expectation;
  return (
    <details className="bot-research-record" id={`bot-study-${study.id}`}>
      <summary>
        <div>
          <div className="bot-research-name">
            <strong>{study.name}</strong>
            <span>{label}</span>
          </div>
          <p className="bot-muted">
            {study.name !== study.subject && `${study.subject} · `}{study.board} · <time>{study.day}</time>
            {study.status === 'superseded' ? ' · 已有后续' : study.status === 'historical' ? ' · 历史判断' : null}
          </p>
          {study.quote_origin?.state === 'backfill' && (
            <p className="bot-muted">行情于 {study.quote_origin.captured_on} 补录，当时的简称和行业归属未核实。</p>
          )}
          {study.quote_origin?.state === 'unknown' && (
            <p className="bot-muted">行情采集时间无法核实，当时的简称和行业归属未知。</p>
          )}
          <p className="bot-research-brief">{study.why_now}</p>
        </div>
        <ChevronRight aria-hidden="true" size={16} />
      </summary>
      <dl>
        {study.previous && <>
          <dt>{study.previous.cause === 'expiry' ? '到期复核' : '满足条件后复核'}</dt>
          <dd>源自 {study.previous.day} 的判断。{study.previous.cause === 'expiry' && '到期时未确认满足条件。'}</dd>
          <dd><Button variant="outline" size="sm" onClick={() => jump(study.previous!.id)}>查看原判断</Button></dd>
        </>}
        {study.delivery && <><dt>消息去向</dt><dd>
          {deliveryText(study.delivery.status, study.delivery.reason, study.briefing?.at, true)}
        </dd></>}
        {study.delivery?.kind === 'correction' && study.correction && <><dt>更正说明</dt><dd>{study.correction}</dd></>}
        {study.delivery?.kind === 'correction' && study.delivery.parent && study.delivery.parent !== study.previous?.id &&
          <dd><Button size="sm" variant="outline" onClick={() => jump(study.delivery!.parent!)}>查看被更正的消息</Button></dd>}
        {study.hypothesis_check && <><dt>原假设复核</dt>
          {study.hypothesis_check.finding === 'unverified'
            ? <dd>缺少可核对的依据，暂不判断。</dd>
            : <><dd>{{ supported: '得到支持', refuted: '被反证', unresolved: '仍待验证' }[study.hypothesis_check.finding]}
              · {study.hypothesis_check.reason}</dd><dd>{study.hypothesis_check.limitation}</dd></>}
        </>}
        <dt>判断依据</dt><dd>{study.reason}</dd>
        {study.market && <EvidenceAtDecision data={study.market} day={study.day} />}
        <dt>价格隐含的预期</dt><dd>{implied}</dd>
        <dt>分歧与另一种解释</dt><dd>{variant}</dd><dd>{study.alternative}</dd>
        <dt>待验证的变化</dt><dd>{catalyst}</dd>
        <dt>哪些情况会推翻判断</dt><dd>{invalidate}</dd>
        {study.condition ? <ConditionHistory item={study.condition} jump={jump} />
          : study.follow_up && <><dt>跟踪至 {study.until}</dt><dd>{study.follow_up}</dd></>}
        {enabled && study.takeover_revision !== undefined && <dd><Takeover botId={botId} study={study} /></dd>}
        {study.outcome && <FollowThrough outcome={study.outcome} />}
      </dl>
      {!study.market?.conflict && !!study.market?.pricing_tests?.length &&
        <PricingEvidence cases={study.market.pricing_tests} />}
      {study.selection && <SelectionHistory selection={study.selection} board={study.board} />}
      <details className="bot-research-sources">
        <summary>引用资料（{study.evidence.length}）</summary>
        <ul>{study.evidence.map((item, index) => (
          <li key={index}>
            {item.kind} · {item.day} · {evidenceStatus[item.status] ?? '状态未知'}
            {item.reused && (item.status === 'observed' ? ' · 沿用同一份行情' : ' · 未重复取数')}
            {item.article && <div>{item.article}
              {item.page && ` · 第 ${item.page}${item.through !== item.page ? '–' + item.through : ''} 页`}
              {item.truncated && ' · 节选'}
            </div>}
            {item.quote && <blockquote>{item.quote}</blockquote>}
          </li>
        ))}</ul>
      </details>
      <Feedback botId={botId} study={study} enabled={enabled} />
    </details>
  );
}

const conditionFields: Record<string, string> = {
  prior: '前日涨跌幅', today: '当日涨跌幅', compound: '两日累计涨跌幅',
  pe: '滚动市盈率（仅正值）', pb: '市净率（仅正值）',
  sales: '累计营收同比变化', profit: '累计归母净利润同比变化', notices: '当日公告数',
  window_return: '区间涨跌幅', pe_change: '区间滚动市盈率变化',
  implied_change: '股价与滚动市盈率之比的变化', guidance_gap: '实际归母净利润相对预告区间的偏差',
  guidance_floor_change: '归母净利润预告下限同比变化', guidance_ceiling_change: '归母净利润预告上限同比变化',
  guidance_peer_return: '预告以来相对同行的涨跌幅差',
  quarter_floor: '单季归母净利润预告下限', quarter_ceiling: '单季归母净利润预告上限',
  recurring_floor_change: '扣非归母预告下限同比变化', recurring_ceiling_change: '扣非归母预告上限同比变化',
};
const conditionTests: Record<string, string> = {
  positive: '大于零', negative: '小于零', zero: '等于零',
  above_median: '高于本行业候选中位数', at_most_median: '不高于本行业候选中位数',
};

function SectorComparison({ check }: { check: SectorCheck }) {
  const terms = Object.entries(check.match);
  if (!terms.length || terms.some(([field, rule]) => !conditionFields[field] || !conditionTests[rule])) {
    return <p className="bot-muted">跨行业比较条件无法核对。</p>;
  }
  return (
    <details>
      <summary>跨行业比较 · {check.matched} 家符合条件</summary>
      <p>{check.question}</p>
      <p>{terms.map(([field, rule]) => conditionFields[field] + conditionTests[rule]).join('，且')}。</p>
      <p>共核对 {check.boards} 个行业的 {check.tested} 家公司，{check.unknown} 家资料不足，无法判定。
        {check.matched > 0 && `符合条件的公司中有 ${check.without_title} 家当日未见公告。`}</p>
      {check.opened.map(row => (
        <p key={row.board}>{row.board} · {row.tested} 家中有 {row.matched} 家符合，{row.unknown} 家资料不足。</p>
      ))}
    </details>
  );
}

function ResearchChoices({ data, items, jump }: {
  data: Allocation; items: Study[]; jump: (id: string) => void;
}) {
  if (data.state === 'unverified') {
    return <p className="bot-muted">本轮选题记录无法核对。</p>;
  }
  if (data.state === 'no_eligible') {
    return <p className="bot-muted">本轮没有可继续筛选的行业。</p>;
  }
  const { directions, state, checks } = data;
  if (state === 'open' && !directions.length && checks !== null && !checks?.length) return null;
  const names = new Map(items.map(s => [s.id, s.name]));
  return (
    <details className="bot-research-choices">
      <summary>本轮选题{directions.length > 0 && ` · 展开 ${directions.length} 个行业`}</summary>
      {checks === null && <p className="bot-muted">跨行业比较记录无法核对。</p>}
      {checks?.map((check, i) => <SectorComparison key={i} check={check} />)}
      {directions.length > 0 && (
        <ol>{directions.map(d => (
          <li key={d.board}>
            <strong>{d.board}</strong>
            <span className="bot-muted"> · {d.candidates} 家候选，已研究 {d.studies.length} 家{!d.completed && ' · 尚未结束'}</span>
            <p>{d.question}</p>
            <details>
              <summary>为什么选择{d.board}</summary>
              <p>{d.reason}</p>
              {d.alternative && <>
                <p>当时的备选方向为{d.alternative.board}。{d.alternative.question}</p>
                <p>可能改变取舍的证据</p>
                <p>{d.alternative.test}</p>
              </>}
            </details>
            {d.studies.length > 0 && (
              <div>{d.studies.map(id => names.has(id) && (
                <button type="button" key={id} onClick={() => jump(id)}>{names.get(id)}</button>
              ))}</div>
            )}
            {d.pending && <p>{d.pending.subject} 尚无结论。{d.pending.question}</p>}
          </li>
        ))}</ol>
      )}
      {state === 'checking' && <p>{checks === undefined ? '还需核对公告线索' : '还需核对候选公司'}，尚未决定是否继续。</p>}
      {state === 'stopped' && <p><strong>停止选题的理由</strong><br />{data.reason}</p>}
      {state === 'exhausted' && <p>本轮可选行业均已筛选。</p>}
    </details>
  );
}

function ResearchSwitch({ botId, control }: { botId: string; control: NonNullable<Inbox['control']> }) {
  const client = useQueryClient();
  const mutation = useMutation({
    mutationFn: (action: 'pause' | 'resume') => botApi(`/${botId}/discovery/control`, 'POST', {
      action, expected_revision: control.revision, request_id: crypto.randomUUID(),
    }),
    retry: false,
    onSettled: () => client.invalidateQueries({ queryKey: ['bots', botId, 'discovery'] }),
  });
  const action = control.available;
  return <>
    {action && <Button size="sm" variant="ghost" disabled={mutation.isPending}
      onClick={() => mutation.mutate(action)}>
      {mutation.isPending ? '正在更新…' : action === 'pause' ? '暂停主动研究' : '恢复主动研究'}
    </Button>}
    {control.busy && <p className="bot-muted">当前步骤结束后可暂停主动研究。</p>}
    {mutation.isError && <p role="alert">{mutation.error instanceof BotApiError
      ? mutation.error.message : '无法确认操作结果，请刷新核对研究状态。'}</p>}
  </>;
}

export function DiscoveryInbox({ botId, requested }: { botId: string; requested?: { id: string; decision?: string } }) {
  const [all, setAll] = useState(false);
  const [target, setTarget] = useState<{ id: string; decision?: string } | null>(null);
  function jump(id: string) {
    setAll(true);
    setTarget({ id });
  }
  const query = useQuery({
    queryKey: ['bots', botId, 'discovery'],
    queryFn: ({ signal }) => botApi<Inbox>(`/${botId}/discovery`, 'GET', undefined, signal),
    refetchInterval: (q) => q.state.data?.active || q.state.data?.control?.available === 'resume' ? 30000 : false,
    retry: false,
  });
  const data = query.data;
  const wait = data?.active && data.status === 'pending' ? data.waiting : null;
  const waiting = wait?.reason === 'reserved_for_user' ? '每日额度仅够保留给日常工作，主动研究暂无法继续。'
    : wait?.reason === 'daily_limit'
      ? `今日主动研究额度已用完，未完成的研究已保留。额度将于北京时间 ${new Date(wait.reset_at).toLocaleString('zh-CN', {
        timeZone: 'Asia/Shanghai', month: 'long', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
      })} 恢复。`
      : null;
  useEffect(() => {
    if (requested) {
      setAll(true);
      setTarget(requested);
    }
  }, [requested]);
  const found = data && target && studyFound(data, target);
  useEffect(() => {
    if (!target || !found) return;
    focusStudy(target.id, target.decision);
  }, [target, found]);
  const reviews = data?.items.filter(item => item.review || item.delivery?.kind === 'correction') ?? [];
  const rows = all ? data?.items : reviews;
  return (
    <section className="bot-research" aria-label="主动研究">
      <div className="bot-section-title">
        <div>
          <h2>主动研究</h2>
          <p className="bot-section-subtitle">{data?.items.some(item => item.delivery) || data?.native_reviews?.some(r => r.decisions?.some(n => n.delivery)) ? '研究记录' : '本地预览 · 未发送'}{data?.day && ` · 截至 ${data.day}`}</p>
        </div>
        <Button size="sm" variant="ghost" disabled={query.isFetching} onClick={() => void query.refetch()}>刷新</Button>
      </div>
      {query.isPending && <p className="bot-muted" role="status">正在读取研究记录…</p>}
      {query.isError && (
        <p role="alert">{query.error instanceof BotApiError ? query.error.message : '无法读取研究记录，请刷新重试。'}
          {data && (data.items.length > 0 || data.native_reviews?.length || data.allocation) && '以下为上次读取的记录。'}</p>
      )}
      {data && (
        <>
          {(progress[data.status] || !data.active) && (
            <p className="bot-muted" role="status">{waiting || progress[data.status] || '主动研究未启用'}</p>
          )}
          {target && !found && !query.isFetching && !query.isError && <p role="alert">找不到这条研究记录，请刷新核对。</p>}
          {data.control && !query.isError && (
            <ResearchSwitch key={botId} botId={botId} control={data.control} />
          )}
          <PendingReviews reports={data.native_reviews} chevron={<ChevronRight size={16} aria-hidden="true" />} />
          {data.native_reviews?.map(entry => (
            <NativeReport key={entry.id} botId={botId} entry={entry} managed={data.managed} enabled={data.active && !query.isError} />
          ))}
          {data.allocation && <ResearchChoices key={data.day} data={data.allocation} items={data.items} jump={jump} />}
          {data.items.length > 0 && (
            <div className="bot-research-filters" role="group" aria-label="研究范围">
              <button type="button" aria-pressed={!all} onClick={() => setAll(false)}>复核记录 {reviews.length}</button>
              <button type="button" aria-pressed={all} onClick={() => setAll(true)}>全部研究 {data.items.length}</button>
            </div>
          )}
          {rows?.length ? rows.map((study) => (
            <ResearchRecord key={study.id} botId={botId} study={study} jump={jump} enabled={data.active && !query.isError} />
          )) : !query.isError && !data.native_reviews?.length && (data.items.length > 0 || (data.status === 'stopped' && data.allocation?.state !== 'unverified')) && (
            <p className="bot-muted">暂无需要复核的结论</p>
          )}
        </>
      )}
    </section>
  );
}
