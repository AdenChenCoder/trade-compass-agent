type Missing = 'not_requested' | 'execution_failed' | 'unavailable_quote' | 'unavailable' | 'unverified';
type Unconfirmed = { status: Missing };
const gaps: Record<Missing, string> = {
  not_requested: '本轮未取证', execution_failed: '取证失败', unavailable: '可用资料不足',
  unavailable_quote: '缺少可用报价', unverified: '资料无法核对',
};
type Forecast = {
  close: number; partial: boolean;
  sample: { org: string; id: string; published: string; eps: number }[];
};
type Parity = { status: 'unavailable' } | { status: 'nonpositive'; held_eps: number; peer_eps: number }
  | { status: 'conditional'; held_eps: number; peer_eps: number; required_exit_pe_ratio: number };
export type FiscalParity = { status: 'unverified' }
  | { status: 'incomplete'; held: Missing | 'observed'; peer: Missing | 'observed' }
  | { status: 'observed'; fiscal_year: number; held: Forecast; peer: Forecast; overlap: number;
    cost_bps: number | null; separate: Parity; common: Parity | null };

function parityRow(label: string, data: Parity | null) {
  if (!data) return <tr><th scope="row">{label}</th><td colSpan={3}>无共同机构</td></tr>;
  if (data.status === 'unavailable') return <tr><th scope="row">{label}</th><td colSpan={3}>无法估算</td></tr>;
  return <tr><th scope="row">{label}</th><td>{data.held_eps}</td><td>{data.peer_eps}</td>
    <td>{data.status === 'conditional' ? data.required_exit_pe_ratio.toPrecision(5) : '盈利非正'}</td></tr>;
}

function reports(label: string, side: Forecast) {
  return <details>
    <summary>{label} · 收盘 {side.close} 元 · {side.sample.length} 家机构</summary>
    {side.sample.map(row => <p key={row.id}>
      {row.published} · 机构 {row.org} · 每股 {row.eps} 元<br />
      <a href={`https://data.eastmoney.com/report/info/${row.id}.html`} target="_blank" rel="noreferrer">{row.id}</a>
    </p>)}
  </details>;
}

export function ForecastParity({ data }: { data: FiscalParity }) {
  if (data.status === 'unverified') return <p>双方研报来源无法区分，暂不计算打平条件。</p>;
  if (data.status === 'incomplete') return <p>缺少可比的次年盈利预测。
    {data.held !== 'observed' && <>持仓{gaps[data.held]}。</>}
    {data.peer !== 'observed' && <>候选{gaps[data.peer]}。</>}
  </p>;
  return <details className="bot-comparison-forecast">
    <summary>按 {data.fiscal_year} 年盈利预测，候选如何打平</summary>
    <p>{data.cost_bps === null ? '成本未知，仅看扣费前。' : <>先从换仓本金扣除 {data.cost_bps} 个基点。</>}
      两边同时退出时，候选市盈率除以持仓市盈率，达到表中比值才打平。假设股本不变，不计分红。</p>
    <table>
      <caption>每股盈利预测中位数（元）与期末市盈率比值</caption>
      <thead><tr><th>样本</th><th>持仓</th><th>候选</th><th>打平比值</th></tr></thead>
      <tbody>
        {parityRow('各自覆盖', data.separate)}
        {parityRow('共同覆盖 ' + data.overlap + ' 家', data.common)}
      </tbody>
    </table>
    <p className="bot-muted">
      {data.held.partial || data.peer.partial ? '只取得部分研报。' : ''}
      各机构仅取窗口内最新有效预测，发布日期可能不同。样本事后取得，不代表当时市场共识，也不能代替未来 12 个月的滚动盈利增速。
    </p>
    {reports('持仓', data.held)}
    {reports('候选', data.peer)}
  </details>;
}

type Liquidity = Unconfirmed |
  { status: 'observed'; median_amount_yuan: number; sessions: number; start: string; through: string };
export type Fit = {
  status: 'conditional_peer' | 'incomplete' | 'incomparable' | 'outside';
  held: Liquidity; peer: Liquidity; issues: string[];
  held_loss_pct?: number; candidate_loss_pct?: number;
};
const descriptions: Record<string, string> = {
  unknown_cost: '换仓成本未填', unknown_horizon: '持有期限未填', unknown_limit: '可接受损失未填',
  unknown_liquidity_limit: '成交额下限未填', loss_limit: '候选的情景损失超过可接受损失',
  different_horizon: '持有期限与研究期限不同，不能沿用 12 个月测算', different_driver: '双方受益方向不同',
  liquidity_limit: '至少一方的成交额中位数低于下限', liquidity_unknown: '双边成交额资料不足',
  benchmark_preferred: '公开研究更支持原持仓', research_sensitive: '相对优势取决于研究假设',
  no_case: '未确认同方向的相对优势', missing_downside: '缺少额外风险说明',
  missing_assumption: '缺少双方可比的盈利增速假设', unavailable_pe: '缺少可比市盈率',
  unavailable_quote: '缺少可用行情', unavailable_evidence: '研究依据无法核实',
  scenario_sensitive: '压力情景未能一致支持候选', scenario_held: '原持仓在压力情景中领先',
  range_sensitive: '所填增长区间未能一致支持候选', range_unavailable: '无法核对所填盈利区间',
};
const amount = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 6 });
function liquidity(label: string, data: Liquidity) {
  return data.status === 'observed'
    ? <li>{label} {amount.format(data.median_amount_yuan / 10000)} 万元（{data.start} 至 {data.through}）</li>
    : <li>{label}{gaps[data.status]}</li>;
}

export function AccountFit({ result }: { result: Fit }) {
  const title = {
    conditional_peer: '候选符合所填条件，且在四种估值情景中扣费后均领先',
    incomplete: '目前不能确认候选更有利', incomparable: '期限不可比', outside: '不符合本次替代条件',
  }[result.status];
  return <div className="bot-comparison-fit">
    <strong>{title}</strong>
    {result.issues.length > 0 && <p>{result.issues.map(issue => descriptions[issue] ?? '条件待核实').join('，')}。</p>}
    {result.held_loss_pct != null && result.candidate_loss_pct != null &&
      <p>四种情景下的最大本金损失为持仓 {Number(result.held_loss_pct.toPrecision(6))}%、
        候选 {Number(result.candidate_loss_pct.toPrecision(6))}%。实际损失可能更大。</p>}
    <details>
      <summary>近 20 个交易日成交额中位数</summary>
      <ul>{liquidity('持仓', result.held)}{liquidity('候选', result.peer)}</ul>
      <p className="bot-muted">成交额来自腾讯未复权日线，不能据此保证成交价格或数量。</p>
    </details>
  </div>;
}
