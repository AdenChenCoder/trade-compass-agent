import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { ChevronRight } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { botApi, BotApiError } from '@/lib/bot-api';
import { useDailySettings } from './DailyResearch';
import { AccountFit, ForecastParity, type FiscalParity, type Fit } from './HoldingEvidence';

type Scenario = {
  held_multiple: number; peer_multiple: number; gross_spread_pp: number; net_spread_pp?: number;
};
type Stress = { status: 'unavailable_quote'; reason: 'suspended' | 'unconfirmed' } | { status: 'missing_assumption' } | { status: 'unavailable_pe' } | { status: 'unavailable_evidence' } | {
  status: 'unknown_cost' | 'conditional'; held_growth_pct: number; peer_growth_pct: number;
  cost_bps?: number; scenarios: Scenario[];
};
type Exit = 'unchanged' | 'compression' | 'peer';
type Hurdle = { status: 'unknown_cost' } | { status: 'unavailable' } | {
  status: 'conditional'; cost_bps: number;
  scenarios: { held_exit: Exit; peer_exit: Exit; required_factor_ratio: number }[];
};
type Bounds = [number, number];
type Sensitivity = { status: 'unavailable' | 'unknown_growth' | 'unknown_cost' } | {
  status: 'conditional'; growth_range: Bounds; scenario_edge: 'peer' | 'held' | 'sensitive';
};
type Criteria = { horizon_months?: number; max_scenario_loss_pct?: number; min_median_amount_wan?: number };
type Local = {
  day: string; positions: number; unmatched: number; researched: number;
  scope: 'not_researched' | 'matched';
  comparisons: {
    benchmark: string; candidate: string; mechanism: string; judgment: string; invalidate: string; relative_label?: string;
    peer_already_held: boolean; unavailable: number; research_stress: Stress; independent: Hurdle;
    fiscal_parity?: FiscalParity; fit?: Fit;
    evidence_status: 'observed' | 'unavailable'; downside: string | null; sensitivity: Sensitivity;
  }[];
};

function hurdle(s: Hurdle) {
  if (s.status === 'unknown_cost') return <p className="bot-muted">填写换仓成本后可查看打平条件。</p>;
  if (s.status === 'unavailable') return <p>缺少可比估值，无法核对打平条件。</p>;
  const labels: Record<Exit, string> = { unchanged: '维持', compression: '降至 80%', peer: '同行中位数' };
  return <details>
    <summary>扣除 {s.cost_bps} 个基点后，候选怎样才能打平</summary>
    <p>比较未来 12 个月的每股盈利增长因子，即 1 加增长率。候选因子除以持仓因子，达到表中比值时打平。未计分红。</p>
    <table>
      <thead><tr><th>持仓市盈率</th><th>候选市盈率</th><th>打平比值</th></tr></thead>
      <tbody>{s.scenarios.map(row => <tr key={row.held_exit + '/' + row.peer_exit}>
        <td>{labels[row.held_exit]}</td><td>{labels[row.peer_exit]}</td>
        <td>{row.required_factor_ratio.toPrecision(6)}</td>
      </tr>)}</tbody>
    </table>
  </details>;
}

function sensitivity(s: Stress) {
  if (s.status === 'unavailable_quote') return <p>
    {s.reason === 'suspended' ? '持仓或候选当日全天停牌' : '无法核对持仓或候选的停复牌行情'}，暂不估算差额和打平条件。
  </p>;
  if (s.status === 'unavailable_evidence') return <p>无法核对研究假设的依据，暂停估算差额。</p>;
  if (s.status === 'missing_assumption') return <p>缺少双方可比的盈利假设，无法估算未来 12 个月的收益率差额。</p>;
  if (s.status === 'unavailable_pe') return <p>市盈率缺失或非正，无法估算差额。</p>;
  const net = s.status === 'conditional';
  const exit = (factor: number) => factor === 1 ? '维持' : '降至 ' + (factor * 100).toFixed(0) + '%';
  return <>
    <p>未来 12 个月每股盈利增幅假设为持仓 {s.held_growth_pct}%、候选 {s.peer_growth_pct}%。</p>
    <p className="bot-muted">{net ? '按一次性换仓成本 ' + s.cost_bps + ' 个基点扣减可投入本金。'
      : '未填换仓成本，仅比较扣费前差额。'}情景测算依赖假设，实际收益未知。</p>
    <table>
      <caption>候选相对持仓的收益率差额（百分点）</caption>
      <thead><tr><th>持仓市盈率</th><th>候选市盈率</th><th>{net ? '扣费后' : '扣费前'}</th></tr></thead>
      <tbody>{s.scenarios.map(row => <tr key={row.held_multiple + '/' + row.peer_multiple}>
        <td>{exit(row.held_multiple)}</td><td>{exit(row.peer_multiple)}</td>
        <td>{(net ? row.net_spread_pp : row.gross_spread_pp)?.toFixed(2) ?? '无法估算'}</td>
      </tr>)}</tbody>
    </table>
  </>;
}

function rangeResult(s: Sensitivity, showGap: boolean) {
  if (s.status !== 'conditional') return showGap ? <p>无法核对所填盈利区间。</p> : null;
  const labels = {
    peer: '在表中所有估值情景下，候选均超过打平线。',
    held: '在表中所有估值情景下，候选均低于打平线。',
    sensitive: '区间与打平线有交叠，无法判定哪一方始终占优。',
  };
  return <p>假设比值在 {s.growth_range[0]} 至 {s.growth_range[1]} 之间，{labels[s.scenario_edge]}</p>;
}

function Scenarios({ botId, day, revision }: { botId: string; day: string; revision: number }) {
  const [draft, setDraft] = useState('');
  const [low, setLow] = useState('');
  const [high, setHigh] = useState('');
  const [horizon, setHorizon] = useState('');
  const [loss, setLoss] = useState('');
  const [volume, setVolume] = useState('');
  const [applied, setApplied] = useState<{ cost: number | null; bounds?: Bounds; criteria?: Criteria }>({ cost: null });
  const criteria = horizon || loss || volume ? {
    ...(horizon && { horizon_months: Number(horizon) }),
    ...(loss && { max_scenario_loss_pct: Number(loss) }),
    ...(volume && { min_median_amount_wan: Number(volume) }),
  } : undefined;
  function clear() {
    setApplied({ cost: null }); setDraft(''); setLow(''); setHigh('');
    setHorizon(''); setLoss(''); setVolume('');
  }
  const { cost, bounds } = applied;
  const range = low !== '' || high !== '';
  const incomplete = range && (draft === '' || low === '' || high === '');
  const changed = JSON.stringify(criteria) !== JSON.stringify(applied.criteria)
    || cost !== (draft === '' ? null : Number(draft)) || (range
    ? incomplete || !bounds || bounds[0] !== Number(low) || bounds[1] !== Number(high)
    : !!bounds);
  const query = useQuery({
    queryKey: ['bots', botId, 'comparisons', day, revision, cost, bounds, applied.criteria], gcTime: 0, retry: false,
    queryFn: ({ signal }) => botApi<Local>('/' + botId + '/discovery/comparisons', 'POST', {
      day, expected_revision: revision, cost_bps: cost, ...(bounds && { growth_range: bounds }),
      ...(applied.criteria && { criteria: applied.criteria }),
    }, signal),
  });
  const data = query.isError ? undefined : query.data;
  const invalid = query.error instanceof BotApiError && query.error.status === 422;
  const message = invalid ? '换仓成本需为非负数且小于 10000 个基点。' + (bounds ? '比值需大于零，且下限不能高于上限。' : '')
    + (applied.criteria ? '月数需为正整数，损失上限在 0 到 100% 之间，成交额不能为负。' : '')
    : query.error instanceof BotApiError ? query.error.message : '无法读取持仓比较。';
  const editing = cost !== null || draft !== '' || range || !!criteria || !!applied.criteria;
  if (data?.positions === 0 && !data.comparisons.length) {
    if (data.unmatched === 0) return <p>当前模拟账户没有持仓。</p>;
    if (data.unmatched > 0) return <p>有 {data.unmatched} 只持仓未匹配行情，暂时无法比较。</p>;
  }
  return <>
    {data && <p>匹配 {data.positions} 只持仓，其中 {data.researched} 只已有比较记录。{data.unmatched > 0 && '另有 ' + data.unmatched + ' 只未匹配行情。'}</p>}
    {(editing || data?.scope === 'matched' && !!data.comparisons.length) && <>
      <form onSubmit={e => {
        e.preventDefault();
        if (incomplete) return;
        if (!changed && query.isError) void query.refetch();
        else setApplied({ cost: draft === '' ? null : Number(draft), criteria, bounds: range ? [Number(low), Number(high)] : undefined });
      }}>
        <label>一次性换仓成本（基点）<input type="number" step="any" min="0" name="cost" aria-invalid={invalid} value={draft}
          placeholder="选填" onChange={e => setDraft(e.target.value)} /></label>
        <details className="bot-comparison-bounds">
          <summary>试算盈利假设区间（选填）</summary>
          <p>将同一组假设用于以下全部比较。用候选未来 12 个月的每股盈利增长因子除以持仓的增长因子，增长因子为 1 加增长率。比值为 1 表示增速相同。</p>
          <div>
            <label>比值下限<input type="number" step="any" name="low" value={low} aria-invalid={invalid && !!bounds}
              onChange={e => setLow(e.target.value)} /></label>
            <label>比值上限<input type="number" step="any" name="high" value={high} aria-invalid={invalid && !!bounds}
              onChange={e => setHigh(e.target.value)} /></label>
          </div>
        </details>
        <details className="bot-comparison-bounds">
          <summary>核对持有期限、风险和流动性（选填）</summary>
          <p>以下条件用于本次全部比较，收起模拟持仓比较后清除。只在本机核对，未填项保留未知。</p>
          <div>
            <label>持有期限（月）<input type="number" name="horizon" min="1" step="1" value={horizon}
              onChange={e => setHorizon(e.target.value)} /></label>
            <label>候选可接受损失上限（%）<input type="number" name="loss" step="any" min="0" max="100"
              value={loss} onChange={e => setLoss(e.target.value)} /></label>
            <label>双方成交额中位数下限（万元）<input type="number" name="volume" min="0" step="any"
              value={volume} onChange={e => setVolume(e.target.value)} /></label>
          </div>
          <p className="bot-muted">按双方市盈率各自维持或降至八成的四种情景，核对 12 个月期末本金损失。成交额取近 20 个交易日。</p>
        </details>
        {incomplete && <p role="status">试算区间需同时填写换仓成本和两个比值。</p>}
        <Button size="sm" variant="outline" type="submit" disabled={query.isFetching || incomplete}>测算</Button>
        {!query.isError && editing && <Button size="sm" variant="ghost" type="button" onClick={clear}>清除试算条件</Button>}
      </form>
      <p className="bot-muted">1 个基点为 0.01%。仅用于本机测算，留空后再测算可清除。</p>
      {data && changed && <p role="status">输入已改变，以下仍为上次测算结果。</p>}
    </>}
    {query.isError && <p role="alert">{message}
      {!invalid && <Button size="sm" variant="ghost" onClick={() => void query.refetch()}>重试</Button>}
      {editing && <Button size="sm" variant="ghost" onClick={clear}>
        {range || bounds || criteria || applied.criteria ? '清除试算条件' : '清除成本'}
      </Button>}
    </p>}
    {query.isPending && <p role="status">正在核对持仓与研究记录…</p>}
    {data && (data.scope !== 'matched' ? <p>当日研究未使用当前账本，暂时无法比较。</p>
      : !data.comparisons.length ? <p>当日未形成可复查的比较，尚不能判断是否有更优机会。</p> : <>
        {data.comparisons.map(pair => <div className="bot-comparison-pair" key={pair.benchmark + pair.candidate}>
          <strong>持仓 {pair.benchmark} 与 {pair.candidate}</strong>
          {pair.peer_already_held && <p>候选也在当前持仓中。</p>}
          {pair.relative_label && <p>{pair.relative_label}</p>}
          <p>{pair.mechanism}</p><p>{pair.judgment}</p>
          {pair.downside && <p>额外风险为{pair.downside}</p>}
          {pair.evidence_status === 'unavailable' && <p>无法核对比较双方的原始资料。{pair.research_stress.status !== 'unavailable_quote' && '以下打平条件仅基于估值。'}</p>}
          <p>反证条件为{pair.invalidate}</p>
          {pair.unavailable > 0 && <p>部分引文未能核对，请先查看当日研究依据。</p>}
          {pair.fit && <AccountFit result={pair.fit} />}
          {sensitivity(pair.research_stress)}
          {pair.fiscal_parity && <ForecastParity data={pair.fiscal_parity} />}
          {pair.sensitivity && rangeResult(pair.sensitivity, !!bounds && !pair.fit)}
          {pair.research_stress.status !== 'unavailable_quote' && hurdle(pair.independent)}
        </div>)}
      </>)}
  </>;
}

export function HoldingComparisons({ botId }: { botId: string }) {
  const [expanded, setExpanded] = useState(false);
  const { data: s, isError } = useDailySettings(botId);
  if (isError) return <p role="alert">无法确认日常研究的持仓授权。请在设置中核对。</p>;
  if (!s?.options?.enabled || !s.options.account_id) return null;
  return <details className="bot-research-record bot-comparisons" onToggle={e => setExpanded(e.currentTarget.open)}>
    <summary><strong>模拟持仓比较{s.day && ' · ' + s.day}</strong><ChevronRight size={16} /></summary>
    {!s.holdings_current || !s.can_read_positions ? <p>持仓授权或账本已变化，请在设置中核对。</p>
      : !s.day || s.stage !== 'stopped' ? <p>当前观察日没有已完成且可用的持仓比较。</p>
      : expanded && <Scenarios key={s.revision + '/' + s.day} botId={botId} day={s.day} revision={s.revision} />}
  </details>;
}
