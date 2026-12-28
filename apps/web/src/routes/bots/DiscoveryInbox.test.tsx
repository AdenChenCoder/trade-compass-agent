import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { DiscoveryInbox } from './DiscoveryInbox';
import * as api from '@/lib/bot-api';

vi.mock('@/lib/bot-api', async original => ({ ...await original<typeof api>(), botApi: vi.fn() }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const study = {
  id: 'c'.repeat(64), name: '示例公司', subject: '000000.SZ', board: '制造业',
  review: true, status: 'historical', signal: 'risk', day: '2026-02-13', why_now: '成本上升',
  expectation: { implied: '利润持平', variant: '评估缺口', catalyst: '新一季报表', invalidate: '成本回落' },
  reason: '订单下降', alternative: '发货延迟', evidence: [
    { kind: '公告正文', day: '2026-02-12', quote: '订单同比回落', status: 'observed' },
    { kind: '财务质量', day: '2026-02-12', status: 'unavailable' },
    { kind: '价格变动', day: '2026-02-13', status: 'execution_failed' },
  ], feedback: { revision: 0, reaction: null },
};
const book = { active: true, status: 'stopped', items: [study], day: study.day };
let root: Root;
let container: HTMLDivElement;
const settle = () => new Promise(r => setTimeout(r, 20));
async function render() {
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={new QueryClient()}>
    <DiscoveryInbox botId="a" />
  </QueryClientProvider>));
  await act(settle);
}
const find = (text: string) => [...container.querySelectorAll('button')].find(b => b.textContent === text);
async function click(text: string) {
  await act(async () => find(text)!.click());
  await act(settle);
}
afterEach(async () => { await act(async () => root?.unmount()); container?.remove(); vi.resetAllMocks(); });

it('distinguishes historical backfills from live or undated quotes without repeating a code', async () => {
  const unnamed = { ...study, name: study.subject };
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items: [
    { ...unnamed, quote_origin: { state: 'backfill', captured_on: '2026-04-30' } },
    { ...unnamed, id: 'd', quote_origin: { state: 'unknown', captured_on: null } },
    { ...study, id: 'e', quote_origin: { state: 'same_day', captured_on: study.day } },
  ] });
  await render();
  const rows = [...container.querySelectorAll('.bot-research-record > summary')].map(el => el.textContent!);
  expect(rows[0].split(study.subject)).toHaveLength(2);
  expect(rows[0]).toContain('行情于 2026-04-30 补录');
  expect(rows[1]).toContain('采集时间无法核实');
  expect(rows[2]).toContain(study.name);
  expect(rows[2]).not.toMatch(/补录|无法核实/);
});

it('keeps unknown, failed, empty and suspended records distinct', async () => {
  let resolve!: (value: unknown) => void;
  vi.mocked(api.botApi).mockImplementationOnce(() => new Promise(r => { resolve = r; }) as never)
    .mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce({ ...book, status: 'revoked', active: false });
  await render();
  expect(container.textContent).toContain('正在读取');
  expect(container.textContent).not.toContain('暂无');
  await act(async () => resolve({ ...book, items: [] }));
  await act(settle);
  expect(container.textContent).toContain('暂无需要复核的结论');
  await click('刷新');
  expect(container.textContent).toContain('无法读取');
  expect(container.textContent).not.toContain('暂无');
  await click('刷新');
  expect(container.textContent).toContain('授权已撤回');
  expect(container.textContent).toContain('历史判断');
  expect(find('有帮助')).toBeUndefined();
});

it('preserves the decision and its evidence while editing and withdrawing an explicit review', async () => {
  let saved: { reaction: string | null; revision: number } = study.feedback;
  vi.mocked(api.botApi).mockImplementation(async (path, method, body) => {
    if (method === 'POST') {
      expect(path).toBe('/a/discovery/feedback');
      expect(body).toMatchObject({ study_id: study.id, expected_revision: saved.revision, request_id: expect.any(String) });
      saved = { reaction: (body as { reaction: string }).reaction, revision: saved.revision + 1 };
      return { ...saved, study_id: study.id } as never;
    }
    return { ...book, items: [{ ...study, feedback: saved }, { ...study, id: 'x', review: false, name: '未复核公司' }] } as never;
  });
  await render();
  expect(container.textContent).not.toContain('未复核公司');
  for (const text of ['风险复核', '订单同比回落', '资料不足', '获取失败', '未发送']) expect(container.textContent).toContain(text);
  await click('有帮助');
  expect(find('有帮助')?.getAttribute('aria-pressed')).toBe('true');
  expect(container.textContent).toContain('反馈已保存');
  await click('撤回');
  expect(container.textContent).toContain('已撤回');
  expect(find('撤回')).toBeUndefined();
  await click('全部研究 2');
  expect(container.textContent).toContain('未复核公司');
  expect(vi.mocked(api.botApi).mock.calls.filter(c => c[1] === 'POST')).toHaveLength(2);
});

it.each([new api.BotApiError(409, '反馈已变化'), new Error('timeout')])('makes no automatic write on failure %s', async error => {
  vi.mocked(api.botApi).mockResolvedValueOnce(book).mockRejectedValueOnce(error)
    .mockResolvedValueOnce({ ...book, items: [{ ...study, feedback: { reaction: 'not_useful', revision: 2 } }] });
  await render();
  await click('没帮助');
  expect(container.textContent).toContain(error instanceof api.BotApiError ? '反馈已变化' : '无法确认');
  expect(find('有帮助')?.disabled).toBe(true);
  await click('刷新反馈');
  expect(find('没帮助')?.getAttribute('aria-pressed')).toBe('true');
  expect(vi.mocked(api.botApi).mock.calls.filter(c => c[1] === 'POST')).toHaveLength(1);
});

it('separates the original pricing comparison from later performance', async () => {
  const market = {
    conflict: true, movement: { first: '2026-01-15', price: -2.34, multiple: -10, implied: 8.51 },
    release: { period: '2025-12-31', guidance: '2026-01-09', issued: '2026-02-08', visible: '2026-02-10',
      low: 10000, high: 10500, actual: 12200 },
  };
  const scored = { state: 'scored', sessions: 20, end: '2026-03-20', peers: 17, stock_pct: 1.2, median_pct: 10.1, excess_pp: -8.9 };
  vi.mocked(api.botApi).mockResolvedValueOnce({
    ...book, items: ['scored', 'gap', 'pending', 'expired', 'unverified', 'revoked'].map((state, i) =>
      ({ ...study, id: String(i), market: i === 0 ? market : null,
        outcome: state === 'scored' ? scored : { state, sessions: 20 } })),
  });
  await render();
  const content = container.textContent;
  for (const word of ['10,000 至 10,500 元', '12,200 元', '2026-02-10 可见版本', '-2.34%', '8.51%',
    '披露版本不一致', '该股低于同行中位数 8.90 个百分点', '17 家同行', '同期行情不足',
    '尚未收齐后续 20 个交易日', '未满比较期限', '无法核对', '后续比较已停止']) expect(content).toContain(word);
});

it('distinguishes a daily wait from a standing reservation or a voluntary stop', async () => {
  const pending = { ...book, status: 'pending', items: [] };
  vi.mocked(api.botApi)
    .mockResolvedValueOnce({ ...pending, waiting: { reason: 'daily_limit', reset_at: '2026-04-30T16:00:00+00:00' } })
    .mockResolvedValueOnce({ ...pending, waiting: { reason: 'reserved_for_user' } })
    .mockResolvedValueOnce({ ...book, items: [] });
  await render();
  expect(container.textContent).toMatch(/已保留.*5月1日.*00:00/);
  expect(container.textContent).not.toContain('暂无需要复核');
  await click('刷新');
  expect(container.textContent).toContain('保留给日常工作');
  expect(container.textContent).not.toContain('恢复');
  await click('刷新');
  expect(container.textContent).toContain('暂无需要复核');
});

it('shows source amounts separately from the two counterfactual thresholds', async () => {
  const scenario = {
    period: '2025-09-30', issued: '2025-10-26', before: '2025-10-24', observations: 15, reported_yuan: 61980,
    prior_close: { pe: 25, required_cumulative_yuan: 61000, reported_minus_required_yuan: 980 },
    prior_median: { pe: 18, required_cumulative_yuan: 78000, reported_minus_required_yuan: -16020 }, sign_changes: true,
  };
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items: [
    { ...study, market: { conflict: false, scenario } },
    { ...study, id: 'later', market: { conflict: false, scenario: { gap: 'share_base_changed' } } },
  ] });
  await render();
  for (const word of ['2025-10-24', '61,000 元', '61,980 元', '78,000 元', '结论会改变', '期间股本发生变化']) {
    expect(container.textContent).toContain(word);
  }
});

it('opens the exact follow-up even when it was silent and confined to all research', async () => {
  const condition = {
    kind: 'close', operator: 'gte', threshold: 12.5, until: '2026-02-28', on_hit: '核实库存',
    on_expiry: 'review', state: 'settled', last: '2026-02-27', cause: 'hit', incomplete: 1, next_id: 'child',
  };
  vi.mocked(api.botApi).mockResolvedValue({ ...book, items: [
    { ...study, id: 'third', day: '2026-02-28', review: false },
    { ...study, id: 'child', day: condition.last, review: false, reason: '库存下降',
      previous: { id: study.id, day: study.day, cause: 'hit' } },
    { ...study, condition },
  ] });
  await render();
  expect(container.querySelectorAll('.bot-research-record')).toHaveLength(1);
  expect(container.textContent).toContain('收盘价达到或高于 12.5 元');
  expect(container.textContent).toContain('2026-02-27 满足条件');
  expect(container.textContent).toContain('1 次检查');
  await click('查看这次复核');
  expect(container.querySelectorAll('.bot-research-record')).toHaveLength(3);
  expect(container.querySelector<HTMLDetailsElement>('#bot-study-child')?.open).toBe(true);
  expect(container.querySelector<HTMLDetailsElement>('#bot-study-third')?.open).toBe(false);
  expect(document.activeElement).toBe(container.querySelector('#bot-study-child summary'));
  await click('查看原判断');
  expect(document.activeElement).toBe(container.querySelector(`#bot-study-${study.id} summary`));
  expect(vi.mocked(api.botApi).mock.calls).toHaveLength(1);
});

it('distinguishes the selected question from an unselected alternative and unreadable records', async () => {
  const selection = {
    state: 'verified', industry_question: '产量回升能否带来利润', industry_reason: '行业产销背离',
    question: '存货为何没有下降', reason: '回款慢于同业',
    alternative: { board: '航运', question: '运价是否见顶', test: '回款恢复会改变结论' },
  };
  vi.mocked(api.botApi).mockResolvedValue({ ...book, items: [
    { ...study, selection },
    { ...study, id: 'another', selection: { ...selection, alternative: null } },
    { ...study, id: 'unbound', selection: { state: 'unverified' } },
  ] });
  await render();
  const [one, two, last] = container.querySelectorAll('.bot-research-record');
  const origin = one.querySelector<HTMLDetailsElement>('.bot-research-origin')!;
  expect(origin.open).toBe(false);
  expect(origin.textContent).toContain('行业产销背离');
  expect(origin.textContent).toContain('回款慢于同业');
  expect(origin.textContent).toContain('同时考虑的方向 · 航运');
  expect(origin.textContent).toContain('运价是否见顶');
  expect(origin.textContent).toContain('回款恢复会改变结论');
  expect(two.textContent).not.toContain('同时考虑');
  expect(last.textContent).toContain('无法核对当时的选题记录');
  expect(last.textContent).not.toContain('回款慢于同业');
  expect(last.textContent).toContain('订单下降');
});

it('separates an expiry review from a verified hit and a damaged watch', async () => {
  const condition = { kind: 'new_report', until: '2026-02-28', on_hit: '核对折旧',
    on_expiry: 'review', state: 'ready', last: '2026-03-02', cause: 'expiry', incomplete: 0 };
  vi.mocked(api.botApi).mockResolvedValue({ ...book, items: [
    { ...study, condition },
    { ...study, id: 'prior', condition: { state: 'unverified' } },
  ] });
  await render();
  expect(container.textContent).toContain('因到期复核，未确认满足条件');
  expect(container.textContent).toContain('跟踪记录无法核对');
  expect(find('查看这次复核')).toBeUndefined();
});

it('does not promise a wake or an expiry review after the last observed session', async () => {
  const condition = { kind: 'new_report', report_after: '2025-12-31', until: '2026-04-30',
    covered_until: '2026-03-20', on_hit: '核对折旧', on_expiry: 'review', state: 'window_ended', incomplete: 0 };
  vi.mocked(api.botApi).mockResolvedValue({ ...book, items: [{ ...study, condition }] });
  await render();
  expect(container.textContent).toContain('观察期已结束');
  expect(container.textContent).toContain('报告期晚于 2025-12-31');
  expect(container.textContent).toContain('本期只覆盖至 2026-03-20');
  expect(container.textContent).not.toContain('计划到期时再次复核');
});

it('keeps the latest forecast, missing inputs and original statement distinct from realized profit', async () => {
  const forecast = {
    period: '2025-06-30', issued: '2025-07-21', low: 72000, high: 78000, first_seen: '2025-07-10',
    before: '2025-07-09', observations: 16, partial: true,
    prior_close: { pe: 20, required_cumulative_yuan: 65000, required_vs_guidance: 'below' },
    prior_median: { pe: 18, required_cumulative_yuan: 74000, required_vs_guidance: 'inside' },
    components: [{ period: '2024-06-30', amount_yuan: -16000, article: 'a', page: 3 }], position_changes: true,
  };
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items: [
    { ...study, market: { forecast } },
    { ...study, id: 'gap', market: { forecast: { period: '2025-03-31', gap: 'missing_guidance_components',
      missing: ['2024-03-31', '2024-12-31'] } } },
    { ...study, id: 'one', market: { forecast: { ...forecast, high: forecast.low, observations: 1,
      prior_median: undefined, position_changes: undefined, partial: false, components: [] } } },
  ] });
  await render();
  const text = container.textContent;
  for (const word of ['2025-07-21', '72,000 至 78,000 元', '实际结果仍待核实', '2025-07-10', '低于预告下限',
    '在预告范围内', '结论会改变', '原披露第 3 页', '-16,000 元', '缺少 2024-03-31、2024-12-31',
    '可查预告可能不完整', '只有一个可比交易日']) expect(text).toContain(word);
  expect(text).not.toContain('实际为');
  expect(text).not.toContain('72,000 至 72,000');
  expect(text).not.toContain('missing_guidance');
});

it('shows an additional pricing window with its own period and disclosed precision', async () => {
  const forecast = {
    period: '2025-06-30', issued: '2025-07-21', low: 82000, high: 85000, first_seen: '2025-07-21',
    before: '2025-07-18', observations: 14,
    prior_close: { pe: 15, required_cumulative_yuan: 82020, required_vs_guidance: 'rounding' },
    prior_median: { pe: 18, required_cumulative_yuan: 78500, required_vs_guidance: 'below' },
    selected: { sessions: 4, first: '2025-07-15', reason: '只比较新增产能投产后。', pe: 17,
      required_cumulative_yuan: 79750, required_vs_guidance: 'below' },
    components: [{ period: '2024-06-30', amount_yuan: 13100, article: 'b', page: 1, step_yuan: 100 }],
  };
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items: [{ ...study, market: { forecast } }] });
  await render();
  for (const phrase of ['4 个交易日', '只比较新增产能投产后', '79,750 元', '14 个可比交易日',
    '取整可能改变结论', '预告原文第 1 页', '末位折合 100 元']) {
    expect(container.textContent).toContain(phrase);
  }
});

it('distinguishes an initial guidance comparison from an earnings surprise or a price target', async () => {
  const row = {
    period: '2025-12-31', first_seen: '2026-01-28', issued: '2026-02-01', low: 32000, high: 38000,
    previous: -8000, before: '2026-01-27', price_pct: 0, peer_pct: 2.7, peers: 7, gap: null,
  };
  const empty = { ...row, previous: null, price_pct: null, peer_pct: null, peers: 0, gap: 'before_quote_window' };
  const rows = [row, empty, { ...empty, peers: 3, previous: 0, gap: 'thin_peer_sample' }];
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items: rows.map((outlook, i) =>
    ({ ...study, id: String(i), market: { outlook, conflict: i === 1 } })) });
  await render();
  const text = container.textContent;
  for (const word of ['选题时可见的预告', '32,000 至 38,000 元', '-8,000 元', '2026-01-28', '2026-01-27',
    '其余 7 家可比同行', '0.00%', '2.70%', '缺少上年同期可比数', '上年同期为 0 元', '只有 3 家可比同行',
    '选题时的行情没有覆盖', '记录不一致']) expect(text).toContain(word);
  for (const word of ['实际为', '上涨空间', 'before_quote_window', 'thin_peer_sample', 'null']) {
    expect(text).not.toContain(word);
  }
});

it('does not repeat a range when the dated forecast analysis already contains it', async () => {
  const outlook = {
    period: '2025-12-31', first_seen: '2026-01-28', issued: '2026-02-01', low: 32000, high: 38000,
    previous: -8000, before: '2026-01-27', price_pct: -1.8, peer_pct: 2.7, peers: 7, gap: null,
  };
  const { period, first_seen, issued, low, high, before } = outlook;
  const forecast = { period, first_seen, issued, low, high, before, observations: 1, partial: false, components: [],
    prior_close: { pe: 12, required_cumulative_yuan: 35000, required_vs_guidance: 'inside' } };
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items: [{ ...study, market: { outlook, forecast } }] });
  await render();
  expect(container.textContent?.split('32,000 至 38,000 元')).toHaveLength(2);
  expect(container.textContent).toContain('在预告范围内');
  expect(container.textContent).toContain('-1.80%');
});

it('renders the verified spread calculated before rounding and distinguishes a historical comparison', async () => {
  const common = { period: '2025-12-31', first_seen: '2026-01-28', issued: '2026-02-01', low: 32000,
    high: 38000, previous: -8000, before: '2026-01-27', peers: 7, gap: null };
  const items = [
    { outlook: { ...common, price_pct: 3.68338558, peer_pct: -3.46215781 },
      peer_response: { direction: 'ahead', excess_pp: 7.15, use: 'cited' } },
    { outlook: { ...common, price_pct: 0, peer_pct: 0.8 },
      peer_response: { direction: 'behind', excess_pp: -0.8, use: 'unused' } },
    { outlook: { ...common, price_pct: -1, peer_pct: -1 },
      peer_response: { direction: 'level', excess_pp: 0, use: 'historical' } },
  ].map((market, i) => ({ ...study, id: String(i), market }));
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items });
  await render();
  for (const word of ['3.68%', '-3.46%', '领先同行中位数 7.15 个百分点', '落后同行中位数 0.80 个百分点',
    '本次判断未采用', '四舍五入后为 0.00 个百分点', '此处为行情复算']) expect(container.textContent).toContain(word);
  expect(container.textContent).not.toContain('7.14 个百分点');
  expect(container.textContent).not.toContain('落后同行中位数 -');
});

it('keeps implied quarterly losses distinct from the cumulative forecast and hides a conflicting basis', async () => {
  const quarter = { baseline: '2025-09-30', announced: '2025-10-22', visible: '2025-10-23',
    reported_yuan: 50000, low_yuan: -18000, high_yuan: -12000 };
  const outlook = { period: '2025-12-31', first_seen: '2026-01-28', issued: '2026-02-01', low: 32000, high: 38000,
    previous: -8000, before: '2026-01-27', peers: 0, price_pct: null, peer_pct: null, quarter };
  const prior = { previous_yuan: 0, low_change_yuan: -18000, high_change_yuan: -12000 };
  const items = [{ outlook, quarter_comparison: prior }, { outlook: { ...outlook,
    high: 32000, quarter: { ...quarter, high_yuan: -18000 } } }, { outlook, conflict: true }]
    .map((market, i) => ({ ...study, id: String(i), market }));
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items });
  await render();
  const text = container.textContent;
  expect(text?.split('按预告推算的单季归母净利润')).toHaveLength(3);
  for (const phrase of ['得到 -18,000 至 -12,000 元', '得到 -18,000 元', '上年同季推算为 0 元',
    '使用 2025-10-23 可见版本', '缺少可核对的上年单季对照', '记录不一致']) expect(text).toContain(phrase);
});

it('keeps the gross dividend precision and the raw price gap in a conditional scenario', async () => {
  const event = { article: 'a', issued: '2026-01-05', record: '2026-01-07', ex: '2026-01-08',
    cash_per_share: 0.286, amount_page: 2 };
  const row = { source: 'report', period: '2025-09-30', first: '2026-01-07', visible: '2026-01-07',
    break_even: { low_pe: 8, high_pe: 8, changes: {} }, cash_basis: { before: '2026-01-06', events: [event] },
    estimates: [] };
  const market = { scenario: { gap: 'price_basis_changed' }, pricing_tests: [row] };
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items: [
    { ...study, market }, { ...study, id: 'conflict', market: { ...market, conflict: true } },
  ] });
  await render();
  const [valid, conflict] = container.querySelectorAll('.bot-research-record');
  for (const word of ['前后价格口径可能发生变化', '2026-01-07 登记，2026-01-08 除息', '每股税前派发 0.286 元',
    '实施公告第 2 页', '若上述现金分红能解释报价差异', '2026-01-06', '原区间涨跌仍不可直接比较', '所需市盈率为 8 倍']) {
    expect(valid.textContent).toContain(word);
  }
  expect(conflict.textContent).not.toContain('每股税前派发');
});

it('distinguishes earnings sensitivity from the publication order of both forecast years', async () => {
  const row = { source: 'guidance', period: '2025-12-31', first: '2026-01-03', visible: '2026-01-12',
    truncated: true, partial: true, break_even: { low_pe: 8.5, high_pe: 10, changes: {
      prior_close: { pe: 10, low_pct: -15, high_pct: 0 },
      prior_median: { pe: 8, low_pct: 6.25, high_pct: 25 },
      selected: { pe: 9, low_pct: -5.55555555, high_pct: 11.1111111 },
    } }, estimates: [{ year: 2026, earlier: 2, overlap: 1, later: 0, conflicts: 1 },
      { year: 2027, earlier: 1, overlap: 0, later: 3, conflicts: 0 }] };
  const items = [
    { ...study, market: { pricing_tests: [row] } },
    { ...study, id: 'other', market: { pricing_tests: [{ ...row, visible: row.first, break_even: null }] } },
    { ...study, id: 'conflict', market: { pricing_tests: [row], conflict: true } },
  ];
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items });
  await render();
  const [together, timing, conflict] = container.querySelectorAll('.bot-research-record');
  for (const word of ['估值敏感性与研报时点', '维持观察日股价所需市盈率为 8.5 至 10 倍', '-15.00% 至 0.00%',
    '6.25% 至 25.00%', '-5.56% 至 11.11%', '2026 年盈利预测，披露前 2 家，披露至可见版本期间 1 家，之后 0 家',
    '2027 年盈利预测，披露前 1 家', '1 家同日预测不一致', '仅有部分研报可用', '可查预告可能不完整']) {
    expect(together.textContent).toContain(word);
  }
  expect(timing.textContent).toContain('同日 1 家，之后 0 家');
  expect(timing.textContent).not.toContain('所需市盈率');
  expect(conflict.textContent).not.toContain('研报时点');
  expect(conflict.textContent).not.toContain('所需市盈率');
});

const choice = {
  board: '制造业', question: '订单能否兑现', reason: '对照账期和回款', candidates: 6,
  completed: true, studies: [study.id], alternative: { board: '运输业', question: '运价是否领先', test: '复查运量' },
};

it('shows actual market choices and can open a quiet study without marking it for review', async () => {
  const next = { ...choice, board: '零售业', completed: false, question: '客流是否恢复', studies: [],
    alternative: null, pending: { subject: '000001.SZ', question: '复核同店销售' } };
  vi.mocked(api.botApi).mockResolvedValueOnce({
    ...book, status: 'pending', items: [{ ...study, review: false }],
    allocation: { state: 'open', directions: [choice, next] },
  });
  await render();
  const route = container.querySelector('.bot-research-choices')!;
  expect([...route.querySelectorAll('li strong')].map(el => el.textContent)).toEqual(['制造业', '零售业']);
  expect(route.textContent).toContain('当时的备选方向为运输业');
  expect(route.textContent).toContain('复核同店销售');
  expect(route.textContent).not.toContain('停止选题');
  expect(find('复核记录 0')).toBeDefined();
  expect(container.querySelector('.bot-research-record')).toBeNull();
  await click('示例公司');
  expect(container.querySelector('details.bot-research-record')?.hasAttribute('open')).toBe(true);
  expect(find('复核记录 0')).toBeDefined();
  expect(vi.mocked(api.botApi).mock.calls).toHaveLength(1);
});

it('shows the joint condition, missing data and actual scope even before opening any industry', async () => {
  const check = {
    question: '盈利改善的公司股价是否也落后？',
    match: { guidance_floor_change: 'positive', guidance_peer_return: 'negative' },
    boards: 3, tested: 18, matched: 1, unknown: 16, without_title: 1, opened: [],
  };
  const empty = { ...book, status: 'pending', items: [] };
  const review = { state: 'checking', directions: [] };
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...empty, allocation: { ...review, state: 'open', checks: [check] } })
    .mockResolvedValueOnce({ ...empty, allocation: { ...review, checks: [
      { ...check, matched: 0, without_title: 0, opened: [{ board: '运输业', tested: 6, matched: 0, unknown: 5 }] },
    ] } })
    .mockResolvedValueOnce({ ...empty, allocation: { ...review, checks: null } });
  await render();
  const text = container.textContent;
  for (const term of ['跨行业比较 · 1 家符合条件', check.question, '归母净利润预告下限同比变化大于零，且预告以来相对同行的涨跌幅差小于零',
    '3 个行业的 18 家公司', '16 家资料不足', '1 家当日未见公告']) expect(text).toContain(term);
  expect(text).not.toContain('展开 3 个行业');
  expect(text).not.toContain('guidance_floor_change');
  await click('刷新');
  expect(container.textContent).toContain('还需核对候选公司');
  expect(container.textContent).toContain('运输业 · 6 家中有 0 家符合，5 家资料不足');
  expect(container.textContent).not.toContain('当日未见公告');
  await click('刷新');
  expect(container.textContent).toContain('跨行业比较记录无法核对');
  expect(container.textContent).not.toContain('家符合条件');
});

it('distinguishes checking, incomplete evidence and a decision to stop without an issuer', async () => {
  const empty = { ...book, items: [] };
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...empty, status: 'pending', allocation: { state: 'checking', directions: [] } })
    .mockResolvedValueOnce({ ...empty, allocation: { state: 'unverified' } })
    .mockResolvedValueOnce({ ...empty, allocation: { state: 'stopped', directions: [], reason: '信号已经反映在价格中' } });
  await render();
  expect(container.textContent).toContain('还需核对公告线索');
  expect(container.textContent).not.toContain('停止选题');
  await click('刷新');
  expect(container.textContent).toContain('选题记录无法核对');
  await click('刷新');
  expect(container.textContent).toContain('停止选题');
  expect(container.textContent).toContain('信号已经反映在价格中');
  expect(container.textContent).not.toContain('选题记录无法核对');
});

it('separates cumulative adjusted profit from the implied quarter, including zero and a missing prior', async () => {
  const outlook = { low: 80, high: 100, previous: 40, issued: '2026-02-10', first_seen: '2026-02-10', period: '2025-12-31',
    recurring: { gap: null, low: -40.5, high: -20.5, previous: 0 } };
  const q = { baseline: '2025-09-30', reported_yuan: -60.5, low_yuan: 20, high_yuan: 40,
    previous_yuan: 10, low_change_yuan: 10, high_change_yuan: 30 };
  const market = { outlook, recurring_change: 'up_down', recurring_quarter: q };
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items: [{ ...study, market }] })
    .mockResolvedValueOnce({ ...book, items: [{ ...study, market: { outlook: { ...outlook, recurring: { gap: 'different_version' } } } }] })
    .mockResolvedValueOnce({ ...book, items: [{ ...study, market: { ...market, conflict: true } }] });
  await render();
  expect(container.textContent).toContain('-40.5 至 -20.5 元。上年同期为 0 元。');
  expect(container.textContent).toContain('扣非后预计同比回落');
  expect(container.textContent).toContain('得到 20 至 40 元。');
  expect(container.textContent).toContain('上年同季推算为 10 元，同比差额为 10 至 30 元。');
  await click('刷新');
  expect(container.textContent).toContain('最新日期不同');
  expect(container.textContent).not.toContain('单季扣非');
  await click('刷新');
  expect(container.textContent).toContain('记录不一致');
  expect(container.textContent).not.toContain('扣非后预计');
  expect(container.textContent).not.toContain('单季扣非');
});

it('reads the actual research state after a pause and an uncertain resume', async () => {
  const paused = { ...book, active: false, status: 'paused', control: { available: 'resume', revision: 1 } };
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, control: { available: 'pause', revision: 0 } })
    .mockResolvedValueOnce({ paused: true, revision: 1 }).mockResolvedValueOnce(paused)
    .mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce(paused);
  await render();
  await click('暂停主动研究');
  expect(api.botApi).toHaveBeenCalledWith('/a/discovery/control', 'POST',
    expect.objectContaining({ action: 'pause', expected_revision: 0 }));
  expect(container.textContent).toContain('主动研究已暂停');
  await click('恢复主动研究');
  expect(container.textContent).toContain('无法确认操作结果');
  expect(find('暂停主动研究')).toBeUndefined();
  expect(find('恢复主动研究')).toBeDefined();
});

it('shows the actual delivery receipt and preserves the original conclusion', async () => {
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items: [
    { ...study, review: false, correction: '票据已收回', delivery: { status: 'delivered', kind: 'correction' } },
    { ...study, id: 'prior', delivery: { status: 'local', kind: 'risk' } },
  ] });
  await render();
  expect(container.textContent).toContain('票据已收回');
  expect(container.textContent).toContain('已写入主对话和本机通知');
  expect(container.textContent).not.toContain('未发送');
  expect(container.querySelectorAll('.bot-research-record')).toHaveLength(2);
});

it('confirms taking over just one study and reads the resulting condition', async () => {
  const condition = { state: 'waiting', kind: 'new_filing', until: '2026-10-12', on_hit: '核对回款' };
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items: [{ ...study, condition, takeover_revision: 3,
    delivery: { status: 'scheduled' }, briefing: { at: '21:30' } }] })
    .mockResolvedValueOnce({ state: 'taken_over' })
    .mockResolvedValueOnce({ ...book, items: [{ ...study, condition: { ...condition, state: 'taken_over' } }] });
  await render();
  expect(container.textContent).toContain('北京时间 21:30');
  await click('接管这项跟踪');
  await click('取消');
  expect(api.botApi).toHaveBeenCalledTimes(1);
  await click('接管这项跟踪');
  await click('确认接管');
  expect(api.botApi).toHaveBeenCalledWith('/a/discovery/control', 'POST', expect.objectContaining({
    action: 'takeover', study_id: study.id, expected_revision: 3,
  }));
  expect(container.textContent).toContain('已由你接管');
  expect(find('接管这项跟踪')).toBeUndefined();
});

it('identifies a comparison review without implying a price or disclosure trigger', async () => {
  const condition = { kind: 'comparison', until: '2026-02-27', on_hit: '核对原比较',
    on_expiry: 'expire', state: 'ready', last: '2026-02-27', cause: 'hit', incomplete: 0 };
  vi.mocked(api.botApi).mockResolvedValue({ ...book, items: [{ ...study, condition }] });
  await render();
  expect(container.textContent).toContain('关联比较的前提被反证，需要重新核实这项判断。');
  expect(container.textContent).not.toContain('原定条件为');
});

it('opens dated native findings locally and saves feedback without loading remote images', async () => {
  const entry = { id: study.id, day: study.day, live_web: false, feedback: study.feedback,
    comparisons: [{ benchmark: '000001.SZ', candidate: '000002.SZ', mechanism: '共同需求', judgment: '待核对', relative_label: '相对优势尚不明确。',
      invalidate: '回款推迟', unavailable: 0, citations: [{key: '000001.SZ/pdf/id', as_of: '2026-04-21', reused: true,
        claim: '已签约', quote: '本月签订合同', page: 2, through: 3, excerpt: '进展公告\n本月签订合同' }] }],
    method_updates: [{day: '2026-04-23', impact: '调整比较范围', lesson: '保留原值'}],
    triggered: ['000001.SZ'], due_reviews: [{ subject: '000001.SZ', hypothesis: '应收款',
      changes: { '000002.SZ': { notices: ['id'], financials: {} } },
      price_response: { status: 'observed', start: '2026-04-20', through: '2026-04-22', benchmark: '000002.SZ',
        sessions: 2, subject_pct: 3, reference_pct: 4, difference_pp: -1 } },
      { subject: '000003.SZ', price_response: { status: 'unavailable', reason: 'missing_session',
        start: '2026-04-17', through: '2026-04-22', benchmark: null } }],
    decisions: [{ id: 'd'.repeat(64), subject: '000001.SZ', hypothesis: '订单', action: 'correct', benchmark: '000002.SZ', delivery: 'delivered',
      finding: '交付推迟', invalidate: '交付恢复', revisit: '2026-05-01',
      evidence: { status: 'observed', citations: [{ key: '000004.SZ/pdf/reference', as_of: '2026-04-02', reused: true,
        claim: '对方原定交期', quote: '约定二季度交付', excerpt: '合同约定二季度交付。' }] } }],
    report: '# 新增订单\n\n存货上升 ![外部图](https://example.org/pixel)', consulted_days: ['2026-02-12'],
    reused_filings: [{ key: 'x', as_of: '2026-02-12', origin: '2026-02-12/0' }] };
  const data = { ...book, items: [], native_reviews: [entry] };
  vi.mocked(api.botApi).mockResolvedValueOnce(data)
    .mockResolvedValueOnce({ study_id: entry.id, reaction: 'useful', revision: 1 })
    .mockResolvedValue({ ...data, native_reviews: [{ ...entry, feedback: { reaction: 'useful', revision: 1 } }] });
  await render();
  expect(container.textContent).not.toContain('暂无需要复核');
  const record = container.querySelector('details')!;
  await act(async () => { record.open = true; record.dispatchEvent(new Event('toggle')); });
  expect(container.textContent).toContain('未经核验');
  expect(container.textContent).toContain('2026-02-12 留存的公告');
  expect(record.id).toBe('bot-study-' + study.id);
  expect(container.textContent).toContain('2026-04-23 · 研究方法更正');
  expect(container.textContent).toContain('调整比较范围');
  expect(container.textContent).toContain('000001.SZ 与 000002.SZ 的比较依据');
  expect(container.textContent).toContain('相对优势尚不明确。');
  expect(container.textContent).toContain('沿用存档 · 2026-04-21');
  expect(container.textContent).toContain('「本月签订合同」');
  expect(container.textContent).toContain('查看公告片段 · 第 2–3 页');
  expect(container.textContent).toContain('进展公告\n本月签订合同');
  expect(container.textContent).toContain('应收款 已达到复查条件，尚无新判断');
  expect(container.textContent).toContain('000002.SZ 为 4.00%，低于基准 1.00 个百分点');
  expect(container.textContent).toContain('交易日资料不连续，暂不比较涨跌');
  expect(container.textContent).toContain('对照原文 · 1 条引文');
  expect(container.textContent).toContain('合同约定二季度交付。');
  expect(container.textContent).toContain('订单 · 研究更正');
  expect(container.textContent).toContain('比较基准为 000002.SZ');
  expect(container.textContent).toContain('000002.SZ · 新见 1 份公告、财务数据更新');
  expect(container.textContent).toContain('已写入主对话和本机提醒');
  expect(container.textContent).toContain('观察日达到 2026-05-01');
  expect(container.textContent).not.toContain('未发送');
  expect(container.querySelector('.bot-prose')?.textContent).toContain('存货上升');
  expect(container.querySelector('img')).toBeNull();
  await click('有帮助');
  expect(find('撤回')).toBeDefined();
  expect(api.botApi).toHaveBeenCalledWith('/a/discovery/feedback', 'POST',
    expect.objectContaining({ study_id: study.id, expected_revision: 0, reaction: 'useful' }));
});

it('shows a fixed sample and separate reactions without implying an index or hiding gaps', async () => {
  const id = 'c'.repeat(64);
  const entry = { id: study.id, day: study.day, report: '样本复查', feedback: study.feedback,
    consulted_days: [], reused_filings: [],
    decisions: [{ id, subject: '运输设备', hypothesis: '海外交付', members: ['000001.SZ', '000002.SZ'],
      action: 'watch', finding: '交付有所恢复', invalidate: '退货增加', revisit: '2026-04-24',
      evidence: { status: 'observed', indices: ['CSI:123456 · 价格 -4.00%，全收益 -1.00%'], observations: [
        { key: 'a', subject: '000001.SZ', label: '财务质量指标' },
        { key: 'b', subject: '000002.SZ', label: '公告 AN001', excerpt: '本月交付' },
      ] } }],
    due_reviews: [{ subject: '运输设备', hypothesis: '海外交付', missing_members: ['000001.SZ'],
      member_reactions: { '000001.SZ': { start: '2026-04-17', through: '2026-04-22',
        status: 'unavailable', reason: 'missing_quote' } } }],
  };
  vi.mocked(api.botApi).mockResolvedValue({ ...book, items: [], native_reviews: [entry] });
  await render();
  for (const text of ['本次未覆盖 000001.SZ', '缺少可比行情', '原观察样本 · 2 家',
    '000001.SZ · 财务质量指标', '000002.SZ · 公告 AN001', '本月交付', 'CSI:123456 · 价格 -4.00%，全收益 -1.00%']) {
    expect(container.textContent).toContain(text);
  }
  expect(container.textContent).not.toContain('标的涨跌幅为');
});

it('controls a specific native finding and refreshes its revision before takeover', async () => {
  const id = 'b'.repeat(64);
  const view = (state: string, revision: number) => ({ ...book, items: [], native_reviews: [{
    id: study.id, day: study.day, report: '行业复查', consulted_days: [], reused_filings: [], feedback: study.feedback,
    decisions: [{ id, subject: '000001.SZ', hypothesis: '回款', action: 'watch', finding: '复查',
      invalidate: '回落', revisit: '2026-04-01', control: { state, revision } }],
  }] });
  vi.mocked(api.botApi).mockResolvedValueOnce(view('active', 0)).mockResolvedValueOnce({})
    .mockResolvedValueOnce(view('paused', 1)).mockResolvedValueOnce({}).mockResolvedValueOnce(view('active', 2))
    .mockResolvedValueOnce({}).mockResolvedValue(view('taken_over', 3));
  await render();
  await click('暂停这项跟踪');
  expect(container.textContent).toContain('已暂停这项跟踪');
  await click('恢复这项跟踪');
  await click('接管这项跟踪');
  await click('确认接管');
  expect(api.botApi).toHaveBeenCalledWith('/a/discovery/control', 'POST',
    expect.objectContaining({ action: 'takeover', study_id: id, expected_revision: 2 }));
  expect(container.textContent).toContain('已由你接管');
  expect(find('恢复这项跟踪')).toBeUndefined();
});

it('keeps multiple observations about one issuer distinct from a sample of issuers', async () => {
  const entry = { id: study.id, day: study.day, report: '回款进度', feedback: study.feedback,
    consulted_days: [], reused_filings: [],
    decisions: [{ id: 'b'.repeat(64), subject: '000001.SZ', source: '000001.SZ/quality',
      source_name: '2 项公开资料', action: 'alert', finding: '部分款项未收回', invalidate: '全部到账',
      evidence: { status: 'observed', observations: [
        { key: 'a', subject: '000001.SZ', label: '财务质量指标' },
        { key: 'b', subject: '000001.SZ', label: '公告 AN001', excerpt: '本月交付' },
      ] } }],
  };
  vi.mocked(api.botApi).mockResolvedValue({ ...book, items: [], native_reviews: [entry] });
  await render();
  expect(container.textContent).toContain('财务质量指标');
  expect(container.textContent).toContain('公告 AN001');
  expect(container.textContent).toContain('本月交付');
  expect(container.textContent).not.toContain('原观察样本');
});

it('shows source periods, dated forecasts and uncertainty without inventing a price', async () => {
  const page = { start: '2024-09-01', through: '2025-03-31', hits: 3, page: 1,
    basis: '按发布日期回溯，缺少历史入库时刻。', rows: [
      { id: 'AP202413', org: '机构甲', org_id: '8', published: '2024-12-31', title: '现金流分析',
        eps: { '2025': 0, '2026': -1.23 }, target_price: '9.85' },
      { id: 'AP202412', org: '', org_id: '9', published: '2024-09-20', title: '财报分析',
        eps: {}, target_price: '' },
    ] };
  const entry = { id: study.id, day: study.day, report: '复查到期预测', feedback: study.feedback,
    consulted_days: [], reused_filings: [],
    decisions: [{ id: 'b'.repeat(64), subject: '000001.SZ', source: '000001.SZ/quality',
      source_name: '2 项公开资料', action: 'watch', finding: '核对现金流', invalidate: '收到款项',
      evidence: { status: 'observed', observations: [
        { key: 'a', subject: '000001.SZ', label: '财务质量指标' },
        { key: 'b', subject: '000001.SZ', label: '机构研报明细', publications: page },
      ] } }],
  };
  vi.mocked(api.botApi).mockResolvedValue({ ...book, items: [], native_reviews: [entry] });
  await render();
  expect(container.textContent).toContain('2024-09-01 至 2025-03-31');
  expect(container.textContent).toContain('机构甲');
  expect(container.textContent).toContain('2024-12-31');
  expect(container.textContent).toContain('2025 年 0 元');
  expect(container.textContent).toContain('2026 年 -1.23 元');
  expect(container.textContent).toContain('目标价 9.85 元');
  expect(container.textContent).toContain('缺少历史入库时刻');
  expect(container.textContent).not.toContain('查看公告节选');
  expect(container.querySelector('a[href="https://data.eastmoney.com/report/info/AP202413.html"]')?.textContent)
    .toContain('现金流分析');
  expect(container.textContent?.match(/目标价 [0-9]/g)?.length).toBe(1);
});

it('distinguishes the notice directory cutoff, late records, corrections and missing times', async () => {
  const entry = { id: study.id, day: study.day, report: '梳理已有公告', feedback: study.feedback,
    consulted_days: [], reused_filings: [],
    statement_sources: { '2025-06-30': { status: 'execution_failed' }, '2025-03-31': { status: 'observed', missing_time: 3 },
      '2024-12-31': { status: 'unavailable' } },
    notice_window: { start: '2025-07-25',
      cutoff: '2025-07-28T19:23:57+08:00', earlier: 43, revised: 2, missing_time: 1 } };
  vi.mocked(api.botApi).mockResolvedValue({ ...book, items: [], native_reviews: [entry] });
  await render();
  expect(container.textContent).toContain('公告目录截至 2025-07-28 19:23:57');
  expect(container.textContent).toContain('43 条公告日期早于当日');
  expect(container.textContent).toContain('2 条原有记录发生变化');
  expect(container.textContent).toContain('1 条入库时间无法核实，已排除');
  expect(container.textContent).toContain('未能取得截至 2025-06-30 的财报数据');
  expect(container.textContent).toContain('截至 2025-03-31 的财报中，有 3 条入库时间无法核实');
  expect(container.textContent).not.toContain('未能取得截至 2024-12-31');
});

it('distinguishes withheld, unknown and unrecorded delivery from a saved chat message', async () => {
  const decision = { subject: '000001.SZ', action: 'alert', finding: '回款变化', invalidate: '收回款项', revisit: '2026-05-12' };
  const records = [
    { delivery: 'pending' }, { delivery: 'published' }, { delivery: 'local', delivery_reason: 'inactive' },
    { delivery: 'scheduled', briefing: { at: '19:40' } },
    { delivery: 'withheld', delivery_reason: 'expired' },
    { delivery: 'withheld', delivery_reason: 'insufficient' },
    { delivery: 'withheld' }, { delivery: 'withheld', delivery_reason: 'constructor' },
    { delivery: 'future' }, { delivery: null, action: 'correct' }, { delivery: null, action: 'watch' },
  ];
  const entry = { id: study.id, day: study.day, feedback: study.feedback, live_web: false, report: '回款变化',
    consulted_days: [], reused_filings: [], decisions: records.map((r, i) => ({ ...decision, id: String(i), ...r })) };
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items: [], native_reviews: [entry] });
  await render();
  const labels = records.map((_, i) => container.querySelector('#bot-followup-' + i + ' > p:last-child')?.textContent);
  expect(labels.slice(0, -1)).toEqual(['主对话写入待确认', '已写入主对话，本机提醒待确认', '已写入主对话',
    '已写入主对话，等待合并提醒（北京时间 19:40）', '未发布 · 已过有效期或已有后续判断', '未发布 · 未满足提醒条件',
    '未发布', '未发布', '消息状态待核实', '暂无投递记录']);
  expect(labels[labels.length - 1]).toContain('复查条件');
});

it('keeps later disputes and repairs beside the affected method without changing the report', async () => {
  const method = { day: '2026-02-16', impact: '恢复遗漏样本', lesson: '校正比较范围' };
  const test = { day: '2026-02-17', impact: '新增记录包含重复公告', lesson: '核对原件后去重', same_output: false };
  const entry = { id: study.id, day: study.day, feedback: study.feedback, live_web: false, report: '原始判断',
    consulted_days: [], reused_filings: [],
    method_updates: ['a', 'b', 'c'].map(program => ({ ...method, program })),
    method_checks: {
      a: { state: 'conflict', trial_days: 1, trials: [{ ...test, disposition: 'suspend' }, { ...test, disposition: 'restore' }] },
      b: { state: 'needs_repair', trial_days: 0, trials: [], plans: [
        { day: '2026-02-16', through: '2026-02-27', criterion: '核实缺失样本，任一漏计则撤回', observations: 3,
          matched_days: [], failed_days: ['2026-02-18'], expired: true },
      ] }, c: { state: 'unverified' },
    } };
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items: [], native_reviews: [entry] });
  await render();
  expect(container.textContent).toContain('原始判断');
  expect(container.textContent).toContain('后续复验 · 1 个观察日 · 复验意见有冲突，暂不沿用');
  const records = container.querySelector('.bot-research-record details')!;
  expect(records.textContent).toContain('2026-02-17 · 暂停沿用');
  expect(records.textContent).toContain('2026-02-17 · 恢复参考');
  expect(records.textContent).toContain('新旧方法计算结果不同。新增记录包含重复公告');
  expect(container.textContent).toContain('复算未完成，方法待修复');
  expect(container.textContent).toContain('核实缺失样本，任一漏计则撤回');
  expect(container.textContent).toContain('已结束');
  expect(container.textContent).toContain('3 个观察日，0 日有配对复验');
  expect(container.textContent).toContain('复算失败或未完成的日期为 2026-02-18');
  expect(records.textContent).toContain('未关联事先判据');
  expect(container.textContent).toContain('无法核对后续复验记录');
  expect(container.textContent).not.toContain('可供参考');
});

it('distinguishes full-day suspension from unavailable quote coverage in subsequent reviews', async () => {
  const entry = { id: study.id, day: study.day, feedback: study.feedback, live_web: false, report: '新公告',
    consulted_days: [], reused_filings: [], suspension_check: { status: 'execution_failed', suspended: 0, unconfirmed: 2 },
    due_reviews: ['suspended', 'unconfirmed'].map((reason, i) => ({
      subject: ['标的甲', '标的乙'][i],
      price_response: { status: 'unavailable', reason, start: '2026-02-10', through: '2026-02-13', benchmark: null },
    })) };
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items: [], native_reviews: [entry] });
  await render();
  expect(container.textContent).toContain('未能取得停复牌资料。已排除 2 只证券的当日价格');
  expect(container.textContent).toContain('标的或基准有全天停牌，暂不比较涨跌');
  expect(container.textContent).toContain('无法核对标的或基准的停复牌行情，暂不比较涨跌');
  expect(container.textContent).not.toContain('与基准持平');
});

it('links a published correction to the original and to a different quiet recheck without another request', async () => {
  const report = (id: string, date: string, action: string, links: object[]) => ({
    id, day: date, report: '回款节奏', feedback: study.feedback, live_web: false, consulted_days: [], reused_filings: [],
    decisions: [{ id: 'd' + id, subject: '样本', finding: date, invalidate: '未到账', action, links }],
  });
  const records = [
    report('4', '2026-04-18', 'watch', []),
    report('3', '2026-04-17', 'correct', [
      { id: 'd1', report_id: '1', day: '2026-04-15', relation: 'corrects' },
      { id: 'd2', report_id: '2', day: '2026-04-16', relation: 'previous' },
      { id: 'd4', report_id: '2', day: '2026-04-18', relation: 'next' },
    ]),
    report('2', '2026-04-16', 'watch', [{ id: 'd1', report_id: '1', day: '2026-04-15', relation: 'previous' }]),
    report('1', '2026-04-15', 'alert', [{ id: 'd3', report_id: '3', day: '2026-04-17', relation: 'corrected_by' }]),
  ];
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items: [], native_reviews: records });
  await render();
  container.querySelector<HTMLDetailsElement>('#bot-study-3')!.open = true;
  await click('查看后续复查 · 2026-04-18');
  expect(container.textContent).toContain('找不到关联的判断');
  expect(container.querySelector<HTMLDetailsElement>('#bot-study-2')!.open).toBe(false);
  await click('查看上次判断 · 2026-04-16');
  expect(container.textContent).not.toContain('找不到关联的判断');
  expect(document.activeElement!.id).toBe('bot-followup-d2');
  await click('查看被更正的判断 · 2026-04-15');
  expect(document.activeElement!.id).toBe('bot-followup-d1');
  expect(container.querySelector<HTMLDetailsElement>('#bot-study-1')!.open).toBe(true);
  await click('查看更正 · 2026-04-17');
  expect(document.activeElement!.id).toBe('bot-followup-d3');
  expect(api.botApi).toHaveBeenCalledTimes(1);
});

it('opens the oldest unanswered trigger without confusing two judgments on one issuer', async () => {
  const entry = (id: string, day: string, since: string, state: string) => ({
    id, day, report: '跟踪情况', feedback: study.feedback, live_web: false, consulted_days: [], reused_filings: [],
    decisions: [{ id: 'd' + id, subject: '样本', hypothesis: id, finding: day, invalidate: '撤销', action: 'watch',
      control: { state, revision: 1 },
      pending_review: { since, last: '2026-05-21', observations: 2, reasons: ['financials', 'above'] } }],
  });
  const entries = [entry('交货', '2026-05-11', '2026-05-20', 'active'), entry('回款', '2026-05-08', '2026-05-12', 'paused')];
  vi.mocked(api.botApi).mockResolvedValueOnce({ ...book, items: [], native_reviews: entries });
  await render();
  const index = container.querySelector<HTMLDetailsElement>('details[aria-label="复查进度"]')!;
  expect(index.textContent).toContain('2 条');
  index.open = true;
  const first = index.querySelector('button')!;
  expect(first.textContent).toBe('样本 · 回款');
  expect(index.textContent).toContain('已暂停');
  expect(index.textContent).toContain('财务数据更新、收盘价达到或高于设定值');
  await click('样本 · 回款');
  expect(document.activeElement!.id).toBe('bot-followup-d回款');
  expect(container.querySelector<HTMLDetailsElement>('#bot-study-交货')!.open).toBe(false);
  expect(api.botApi).toHaveBeenCalledTimes(1);
});
