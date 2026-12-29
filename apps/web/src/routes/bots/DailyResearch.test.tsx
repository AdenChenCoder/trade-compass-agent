import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import * as api from '@/lib/bot-api';
import { DailyResearch } from './DailyResearch';
import { HoldingComparisons } from './HoldingComparisons';
import { DiscoveryWork } from './DiscoveryWork';

vi.mock('@/lib/bot-api', async original => ({ ...await original<typeof api>(), botApi: vi.fn() }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const call = vi.mocked(api.botApi);
const defaults = {
  stage: 'stopped', day: '2026-08-04', revision: 2, bot_revision: 4, runtime: { stage: 'idle' },
  gaps: [], can_read_positions: true, can_use_web: false, notifications_enabled: false, holdings_current: true,
  options: { enabled: true, local_updates: true, live_web: false, notify: false, independent_review: false,
    account_id: null, share_position_symbols: false },
};
let root: Root;
let container: HTMLDivElement;
let client: QueryClient;
const button = (label: string) => [...container.querySelectorAll('button')].find(b => b.textContent === label);
const checkbox = (label: string) => [...container.querySelectorAll('label')].find(b => b.textContent?.includes(label))!.querySelector('input')!;
const settle = () => act(async () => { await new Promise(r => setTimeout(r, 20)); });
async function render(content: ReactNode) {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={client}>{content}</QueryClientProvider>));
  await settle();
}
async function click(item: string | HTMLElement) {
  const node = typeof item === 'string' ? button(item)! : item;
  await act(async () => node.click());
  await settle();
}
async function fill(selector: string, value: string) {
  const node = container.querySelector(selector)!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(node), 'value')!.set!.call(node, value);
    node.dispatchEvent(new Event(node.tagName === 'SELECT' ? 'change' : 'input', { bubbles: true }));
  });
  await settle();
}
async function refresh(data: object) {
  await act(async () => { client.setQueryData(['bots', 'desk', 'daily'], data); });
  await settle();
}
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  client.clear();
  vi.resetAllMocks();
});

it('requires explicit consent for the selected current ledger, even after a background change', async () => {
  const catalog = { ledger: 'a'.repeat(64), accounts: [{ id: 'first', name: '模拟账户' }] };
  call.mockResolvedValueOnce(defaults).mockResolvedValueOnce(catalog).mockResolvedValueOnce({ revision: 3 })
    .mockResolvedValue({ ...defaults, revision: 3 });
  await render(<DailyResearch botId="desk" />);
  expect(call).toHaveBeenCalledTimes(1);
  await click('调整');
  expect(checkbox('同时写入本机提醒').disabled).toBe(true);
  expect(checkbox('允许补查公开网页').disabled).toBe(true);
  await click(checkbox('比较模拟持仓'));
  expect(button('保存范围')!.disabled).toBe(true);
  await fill('select', 'first');
  expect(button('保存范围')!.disabled).toBe(true);
  await click(checkbox('同意将匹配'));
  expect(button('保存范围')!.disabled).toBe(false);
  const ledger = 'c'.repeat(64);
  await act(async () => { client.setQueryData(['bots', 'desk', 'research-accounts'], { ...catalog, ledger }); });
  await settle();
  expect(checkbox('同意将匹配').checked).toBe(false);
  expect(button('保存范围')!.disabled).toBe(true);
  await click(checkbox('同意将匹配'));
  await click('保存范围');
  expect(call.mock.calls[2]).toEqual(['/desk/discovery/settings', 'POST', expect.objectContaining({
    expected_revision: 2, bot_revision: 4, options: { ...defaults.options, account_id: 'first', share_position_symbols: true, ledger },
  })]);
  expect(container.textContent).toContain('日常研究设置已保存');
});

it('keeps edits visible but prevents a stale draft from overwriting newer permissions', async () => {
  call.mockResolvedValue(defaults);
  await render(<DailyResearch botId="desk" />);
  await click('调整');
  await click(checkbox('需要时另做独立调查'));
  await refresh({ ...defaults, bot_revision: 5 });
  expect(checkbox('需要时另做独立调查').checked).toBe(true);
  expect(button('保存范围')!.disabled).toBe(true);
  expect(button('关闭研究')!.disabled).toBe(true);
  await click('载入最新设置');
  expect(checkbox('需要时另做独立调查').checked).toBe(false);
  expect(call).toHaveBeenCalledTimes(1);
});

it('never carries an end confirmation to a different observation or offers an incompatible resume', async () => {
  const recovery = { cause: 'uncertain', observation: 'a', day: defaults.day, can_resume: true, saved: 5 };
  call.mockResolvedValueOnce({ ...defaults, stage: 'incomplete', recovery }).mockResolvedValue(defaults);
  await render(<DailyResearch botId="desk" />);
  expect(button('从已存进度继续')).toBeDefined();
  await click('结束这次研究');
  expect(button('确认结束')).toBeDefined();
  await refresh({ ...defaults, stage: 'incomplete', recovery: { ...recovery, observation: 'b', cause: 'model_limited', can_resume: false } });
  expect(container.textContent).toContain('因模型限流中断');
  expect(button('确认结束')).toBeUndefined();
  expect(button('从已存进度继续')).toBeUndefined();
  await click('结束这次研究');
  expect(call).toHaveBeenCalledTimes(1);
  await click('确认结束');
  expect(call.mock.calls[1][2]).toMatchObject({ observation: 'b', action: 'end', expected_revision: 2 });
});

it('retries an unconfirmed assignment using the original request and retains its draft', async () => {
  const targets = { settings_revision: 2, bot_revision: 4, work: [] };
  call.mockResolvedValueOnce(targets).mockRejectedValueOnce(new Error('lost response'))
    .mockResolvedValueOnce({ created: true }).mockResolvedValue(targets);
  await render(<DiscoveryWork botId="desk" study="observation" revision={3} />);
  await click('交给 Bot 复核');
  expect(button('开始只读研究')!.disabled).toBe(true);
  await fill('textarea', '核对费用归属。');
  await click('开始只读研究');
  expect(container.querySelector('textarea')!.value).toBe('核对费用归属。');
  expect(container.querySelector('fieldset')!.disabled).toBe(true);
  await click('用原请求重试');
  expect(call.mock.calls[1]).toEqual(call.mock.calls[2]);
  expect(call.mock.calls[1][2]).toMatchObject({ expected_revision: 3, bot_revision: 4,
    objective: '核对费用归属。', follow_updates: false, request_id: expect.any(String) });
  expect(container.textContent).toContain('复核已排队');
});

it('adds a reference to existing work without changing the objective or leaking an earlier draft', async () => {
  const targets = { settings_revision: 2, bot_revision: 4, work: [{ id: 'alpha', title: '存量跟踪', revision: 5 }] };
  call.mockResolvedValueOnce(targets).mockResolvedValueOnce({ created: false }).mockResolvedValue(targets);
  await render(<DiscoveryWork botId="desk" study="observation" revision={0} />);
  await click('交给 Bot 复核');
  await fill('textarea', '新工作的想法');
  await fill('select', 'alpha/5');
  await click(checkbox('同一判断的新证据'));
  await click('确认附入');
  const submitted = call.mock.calls[1][2];
  expect(submitted).toMatchObject({ work_id: 'alpha', expected_work_revision: 5, follow_updates: true });
  expect(submitted).not.toHaveProperty('objective');
  expect(container.textContent).toContain('待下次执行时核对');
});

it('distinguishes missing and zero costs and clears results on invalid input and stale authorization', async () => {
  const daily = { ...defaults, options: { ...defaults.options, account_id: 'owned', share_position_symbols: true } };
  const result = (cost?: number) => ({ scope: 'matched', positions: 1, unmatched: 0, researched: 1,
    comparisons: [{ benchmark: '持仓甲', candidate: '对象乙', mechanism: '毛利变化', judgment: '没有明显优势',
      invalidate: '费用减少', unavailable: 0, research_stress: { status: 'missing_assumption' },
      independent: cost === undefined ? { status: 'unknown_cost' } : { status: 'conditional', cost_bps: cost, scenarios: [] },
    }],
  });
  call.mockResolvedValueOnce(daily).mockResolvedValueOnce(result()).mockResolvedValueOnce(result(0))
    .mockRejectedValueOnce(new api.BotApiError(422, '无效'));
  await render(<HoldingComparisons botId="desk" />);
  expect(call).toHaveBeenCalledTimes(1);
  await click(container.querySelector('summary')!);
  expect(container.textContent).toContain('填写换仓成本');
  expect(call.mock.calls[1][2]).toMatchObject({ cost_bps: null });
  await fill('input', '0');
  expect(container.textContent).toContain('仍为上次测算结果');
  await click('测算');
  expect(call.mock.calls[2][2]).toEqual({ day: defaults.day, expected_revision: 2, cost_bps: 0 });
  expect(container.textContent).toContain('扣除 0 个基点');
  expect(container.textContent).toContain('缺少双方可比的盈利假设');
  await fill('input', '10000');
  await click('测算');
  expect(container.querySelector('input')!.value).toEqual('10000');
  expect(container.textContent).toContain('小于 10000');
  expect(container.textContent).not.toContain('对象乙');
  await refresh({ ...daily, holdings_current: false });
  expect(container.textContent).toContain('账本已变化');
  expect(container.querySelector('input')).toBeNull();
});

it('makes a local brief optional and ties its time to current notice consent', async () => {
  call.mockResolvedValue({ ...defaults, notifications_enabled: true });
  await render(<DailyResearch botId="desk" />);
  await click('调整');
  expect(container.querySelector('input[type=time]')).toBeNull();
  await click(checkbox('同时写入本机提醒'));
  await fill('input[type=time]', '17:00');
  expect(button('保存范围')!.disabled).toBe(true);
  await fill('input[type=time]', '21:30');
  expect(button('保存范围')!.disabled).toBe(false);
  await click(checkbox('将重要发现和更正'));
  expect(container.querySelector('input[type=time]')).toBeNull();
  await click(checkbox('将重要发现和更正'));
  expect(checkbox('同时写入本机提醒').checked).toBe(false);
  await click('保存范围');
  expect(call.mock.calls[1][2]).toMatchObject({ options: { brief_at: null, local_updates: true, notify: false } });
});

it('keeps personal scenarios separate from unverifiable research and submits only complete assumptions', async () => {
  const daily = { ...defaults, options: { ...defaults.options, account_id: 'owned', share_position_symbols: true } };
  const result = (applied = false) => ({ scope: 'matched', positions: 1, unmatched: 0, researched: 1,
    comparisons: [{ benchmark: '甲', candidate: '乙', mechanism: '新产能', judgment: '需求待核实', downside: '交付违约',
      invalidate: '订单延迟', unavailable: 1, evidence_status: 'unavailable', research_stress: { status: 'unavailable_evidence' },
      independent: applied ? { status: 'conditional', cost_bps: 20, scenarios: [] } : { status: 'unknown_cost' },
      sensitivity: applied ? { status: 'conditional', growth_range: [0.95, 1.1], scenario_edge: 'sensitive' }
        : { status: 'unknown_cost' },
    }],
  });
  call.mockResolvedValueOnce(daily).mockResolvedValueOnce(result()).mockResolvedValueOnce(result(true))
    .mockRejectedValueOnce(new api.BotApiError(422, '无效')).mockResolvedValue(result());
  await render(<HoldingComparisons botId="desk" />);
  await click(container.querySelector('summary')!);
  expect(container.textContent).toContain('无法核对比较双方');
  expect(container.textContent).toContain('暂停估算差额');
  expect(container.textContent).toContain('交付违约');
  await click(container.querySelector<HTMLElement>('.bot-comparison-bounds summary')!);
  await fill('[name=low]', '0.95');
  expect(button('测算')!.disabled).toBe(true);
  await fill('[name=high]', '1.1');
  expect(button('测算')!.disabled).toBe(true);
  expect(call).toHaveBeenCalledTimes(2);
  await fill('[name=cost]', '20');
  await click('测算');
  expect(call.mock.calls[2][2]).toEqual({ day: defaults.day, expected_revision: 2, cost_bps: 20, growth_range: [0.95, 1.1] });
  expect(container.textContent).toContain('区间与打平线有交叠');
  await fill('[name=low]', '1.25');
  await click('测算');
  expect(container.textContent).toContain('下限不能高于上限');
  expect(container.textContent).not.toContain('区间与打平线有交叠');
  await click('清除试算条件');
  expect(call.mock.calls[4][2]).toEqual({ day: defaults.day, expected_revision: 2, cost_bps: null });
});

it.each([['suspended', '持仓或候选当日全天停牌'], ['unconfirmed', '无法核对持仓或候选的停复牌行情']])(
  'retains business comparisons without price estimates when quotes are %s', async (reason, label) => {
    const daily = { ...defaults, options: { ...defaults.options, account_id: 'owned', share_position_symbols: true } };
    call.mockResolvedValueOnce(daily).mockResolvedValueOnce({
      scope: 'matched', positions: 1, unmatched: 0, researched: 1,
      comparisons: [{ benchmark: '持仓甲', candidate: '对象乙', mechanism: '毛利变化', judgment: '等待新报价',
        invalidate: '费用减少', unavailable: 0, evidence_status: 'observed', research_stress: { status: 'unavailable_quote', reason },
        independent: { status: 'unavailable' }, sensitivity: { status: 'unavailable' } }],
    });
    await render(<HoldingComparisons botId="desk" />);
    await click(container.querySelector('summary')!);
    const pair = container.querySelector('.bot-comparison-pair')!;
    expect(pair.textContent).toContain('毛利变化');
    expect(pair.textContent).toContain(label + '，暂不估算差额和打平条件。');
    expect(pair.textContent).not.toMatch(/填写换仓成本|缺少可比估值|打平比值|扣除/);
    expect(pair.querySelector('table')).toBeNull();
  },
);

it('applies private criteria only on submit and discards them when the account panel closes', async () => {
  const daily = { ...defaults, options: { ...defaults.options, account_id: 'owned', share_position_symbols: true } };
  const side = { status: 'observed', start: '2026-08-05', through: '2026-09-01', sessions: 20, median_amount_yuan: 1100000 };
  const pair = {
    benchmark: '持仓甲', candidate: '对象乙', mechanism: '设备需求', judgment: '核对价格反应', relative_label: '相对优势取决于情景。',
    invalidate: '停单', unavailable: 0, research_stress: { status: 'missing_assumption' }, independent: { status: 'unknown_cost' },
  };
  const result = (extra = {}) => ({ scope: 'matched', positions: 1, unmatched: 0, researched: 1,
    comparisons: [{ ...pair, ...extra }] });
  const fit = { status: 'outside', issues: ['loss_limit'], held: side, peer: side, held_loss_pct: 3, candidate_loss_pct: 8 };
  call.mockResolvedValueOnce(daily).mockResolvedValueOnce(result()).mockResolvedValueOnce(result({ fit }))
    .mockResolvedValueOnce(result({ fit: { ...fit, status: 'incomparable', issues: ['different_horizon'] } }))
    .mockResolvedValueOnce(result());
  await render(<HoldingComparisons botId="desk" />);
  await click(container.querySelector('summary')!);
  await fill('input[name="cost"]', '0');
  await fill('input[name="horizon"]', '12');
  await fill('input[name="loss"]', '5');
  await fill('input[name="volume"]', '100');
  expect(call).toHaveBeenCalledTimes(2);
  await click('测算');
  expect(call.mock.calls[2][2]).toEqual({ day: defaults.day, expected_revision: 2, cost_bps: 0,
    criteria: { horizon_months: 12, max_scenario_loss_pct: 5, min_median_amount_wan: 100 } });
  expect(container.textContent).toContain('超过可接受损失');
  expect(container.textContent).toContain('110 万元');
  expect(container.textContent).toContain('相对优势取决于情景。');
  await fill('input[name="horizon"]', '3');
  expect(container.textContent).toContain('仍为上次测算结果');
  await click('测算');
  expect(container.textContent).toContain('持有期限与研究期限不同');
  expect(container.textContent).not.toContain('超过可接受损失');
  await click(container.querySelector('summary')!);
  await click(container.querySelector('summary')!);
  expect(call.mock.calls[call.mock.calls.length - 1][2]).not.toHaveProperty('criteria');
  expect((container.querySelector('input[name="horizon"]') as HTMLInputElement).value).toBe('');
});

it('shows both forward samples with distinct source dates, partial coverage and missing rolling assumptions', async () => {
  const daily = { ...defaults, options: { ...defaults.options, account_id: 'owned', share_position_symbols: true } };
  const side = (id: string, date: string, eps: number) => ({ close: 27, partial: true,
    sample: [{ org: '1', id, published: date, eps }] });
  const separate = { status: 'conditional', held_eps: 5.1, peer_eps: 3, required_exit_pe_ratio: 1.7 };
  const projection = { status: 'observed', fiscal_year: 2027, cost_bps: null, overlap: 1, separate, common: separate,
    held: side('AP101', '2026-06-10', 5.1), peer: side('AP103', '2026-06-04', 3) };
  const pair = {
    benchmark: '甲', candidate: '乙', mechanism: '同向驱动', judgment: '仍需验证', invalidate: '涨价',
    unavailable: 0, research_stress: { status: 'missing_assumption' }, independent: { status: 'unknown_cost' },
  };
  call.mockResolvedValueOnce(daily).mockResolvedValueOnce({ scope: 'matched', positions: 1, unmatched: 0, researched: 1,
    comparisons: [{ ...pair, fiscal_parity: projection }] });
  await render(<HoldingComparisons botId="desk" />);
  await click(container.querySelector('summary')!);
  for (const s of ['2027 年', '共同覆盖', '1.7000', '部分研报', '扣费前', '2026-06-10', '2026-06-04', '滚动']) {
    expect(container.textContent).toContain(s);
  }
  expect(container.querySelector('a[href$="/AP103.html"]')?.getAttribute('rel')).toBe('noreferrer');
  expect(container.textContent).not.toContain('扣除 0 个基点');
});

it.each([[0, '当前模拟账户没有持仓'], [2, '未匹配行情']])(
  'separates an empty portfolio from unquoted positions (%d)', async (unmatched, message) => {
    const daily = { ...defaults, options: { ...defaults.options, account_id: 'owned', share_position_symbols: true } };
    call.mockResolvedValueOnce(daily).mockResolvedValueOnce({ scope: 'not_researched', positions: 0, unmatched,
      researched: 0, comparisons: [] });
    await render(<HoldingComparisons botId="desk" />);
    await click(container.querySelector('summary')!);
    expect(container.textContent).toContain(message);
    if (unmatched) expect(container.textContent).not.toContain('没有持仓');
    expect(container.querySelector('form')).toBeNull();
  });

it.each([false, true])('reports an untestable growth interval with other account conditions set to %s', async (withCriteria) => {
  const daily = { ...defaults, options: { ...defaults.options, account_id: 'owned', share_position_symbols: true } };
  const side = { status: 'observed', start: '2026-08-05', through: '2026-09-01', sessions: 20, median_amount_yuan: 1100000 };
  const result = (applied = false) => ({ scope: 'matched', positions: 1, unmatched: 0, researched: 1,
    comparisons: [{ benchmark: '甲', candidate: '乙', mechanism: '运价', judgment: '供给待核实', invalidate: '产能上调',
      unavailable: 0, evidence_status: 'observed', independent: { status: 'unavailable' }, sensitivity: { status: 'unavailable' },
      research_stress: { status: 'conditional', held_growth_pct: -25, peer_growth_pct: 20, cost_bps: 20, scenarios: [] },
      ...(applied && withCriteria && { fit: { status: 'incomplete', issues: ['range_unavailable'], held: side, peer: side } }),
    }],
  });
  call.mockResolvedValueOnce(daily).mockResolvedValueOnce(result()).mockResolvedValueOnce(result(true)).mockResolvedValue(result());
  await render(<HoldingComparisons botId="desk" />);
  await click(container.querySelector('summary')!);
  await fill('[name=low]', '0.1');
  await fill('[name=high]', '0.2');
  await fill('[name=cost]', '20');
  if (withCriteria) await fill('[name=horizon]', '12');
  const gap = '无法核对所填盈利区间';
  expect(container.textContent).not.toContain(gap);
  await click('测算');
  const pair = container.querySelector('.bot-comparison-pair')!;
  expect(pair.textContent!.split(gap)).toHaveLength(2);
  expect(pair.textContent).not.toMatch(/候选符合所填条件|条件待核实/);
  expect(pair.textContent).toContain('未来 12 个月每股盈利增幅假设');
  await click('清除试算条件');
  expect(container.textContent).not.toContain(gap);
});
