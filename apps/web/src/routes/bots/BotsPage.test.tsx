import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { timeline, type Attention } from '../../../../shared/bot-attention';
import { BotsPage } from './BotsPage';
import * as api from '@/lib/bot-api';
import * as submissions from './bot-submission-store';
vi.mock('@/lib/bot-api', async original => ({ ...await original<typeof api>(), botApi: vi.fn() }));
vi.mock('./bot-submission-store', async original => ({
  ...await original<typeof submissions>(),
  loadSubmission: vi.fn(),
  stageSubmission: vi.fn(),
  settleSubmission: vi.fn(),
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let root: Root; let container: HTMLDivElement;
const settle = () => new Promise(r => setTimeout(r, 20));
const bot: api.Bot = { id: 'bot-one', revision: 1, spec: api.defaultSpec, lifecycle: 'active', created_at: '2026-11-12', main_session_id: 'bot-bot-one' };
const snapshot: api.Snapshot = { bot, messages: [], work: [], attentions: [], labs: [], decisions: [], artifacts: [], sources: [], memory: [], responsibilities: [], runs: [], cursor: 0 };
async function render(path='/bots/bot-one') {
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
  if (!vi.mocked(submissions.loadSubmission).getMockImplementation()) vi.mocked(submissions.loadSubmission).mockResolvedValue(null);
  await act(async () => root.render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter initialEntries={[path]}><Routes><Route path="/bots/:botId?" element={<BotsPage />} /></Routes></MemoryRouter></QueryClientProvider>));
  await act(settle); await act(settle);
}
afterEach(async () => { await act(async () => root?.unmount()); container?.remove(); localStorage.clear(); vi.resetAllMocks(); });
it('does not describe a failed read as an empty Bot roster', async () => {
  vi.mocked(api.botApi).mockRejectedValue(new Error('连接中断'));
  await render('/bots');
  expect(container.textContent).toContain('连接中断');
  expect(container.textContent).not.toContain('先认识你的第一位 Bot');
});
it('retains the draft while the main conversation is unavailable', async () => {
  localStorage.setItem('trade-compass:bot-draft:v1:bot-one', '接着研究');
  vi.mocked(api.botApi).mockImplementation(async (path = '') => (path
    ? { ...snapshot, conversation_issue: 'unreadable_message' }
    : { bots: [bot], runtime: { running: true, model_configured: true, automatic: true } }) as never);
  await render();
  expect(container.textContent).toContain('主对话暂时无法读取');
  expect(container.querySelector('.bot-welcome')).toBeNull();
  expect(container.querySelector<HTMLTextAreaElement>('form.bot-composer textarea')?.value).toBe('接着研究');
  expect(container.querySelector<HTMLButtonElement>('form.bot-composer button[type="submit"]')?.disabled).toBe(true);
  await act(async () => container.querySelector('form.bot-composer')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
  expect(submissions.stageSubmission).not.toHaveBeenCalled();
});
it('keeps the original working body when message delivery is uncertain and the page reopens', async () => {
  localStorage.setItem('trade-compass:bot-draft:v1:bot-one', '待发送的笔记');
  let saved: submissions.StoredSubmission | null = null;
  vi.mocked(submissions.loadSubmission).mockImplementation(async () => saved);
  vi.mocked(submissions.stageSubmission).mockImplementation(async (_id, request) => saved ??= { request });
  const task = { job_id: 'morning_plan', run_id: 'run-original', step_id: 'screening' };
  const work: api.Work = { id: 'work-original', title: '原研究', objective: '核实笔记', revision: 3,
    state: 'queued', outcome: '', updated_at: '2026-11-12' };
  let currentRevision = work.revision;
  vi.mocked(api.botApi).mockImplementation(async (path='', method='GET') => {
    if (method === 'POST') { currentRevision = 4; throw new Error('连接中断'); }
    return (path ? { ...snapshot, work: [{ ...work, revision: currentRevision }] } :
      { bots: [bot], runtime: { running: true, model_configured: true, automatic: true } }) as never;
  });
  const submit = async () => {
    await act(async () => container.querySelector('form.bot-composer')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
    await act(settle);
  };
  await render('/bots/bot-one?work&task_job=morning_plan&task_run=run-original&task_step=screening');
  const selectWork = [...container.querySelectorAll('button')].find(button => button.textContent === '补充要求');
  expect(selectWork).toBeDefined();
  await act(async () => selectWork!.click());
  await submit();
  await act(async () => root.unmount()); container.remove();
  await render();
  expect(container.querySelector('textarea')?.readOnly).toBe(true);
  expect(container.textContent).toContain('重试原消息');
  expect(container.querySelector('a.bot-text-link')?.getAttribute('href')).toContain('run-original');
  await submit();
  const calls = vi.mocked(api.botApi).mock.calls.filter(row => row[1] === 'POST');
  expect(calls).toHaveLength(2); expect(calls[0][2]).toEqual(calls[1][2]);
  expect(calls[1][2]).toMatchObject({ task_context: task, sources: [], work_id: work.id, expected_work_revision: 3 });
  expect(container.querySelector('textarea')?.value).toBe('待发送的笔记');
  expect(container.textContent).toContain('连接中断');
});
it('keeps the existing draft editable alongside the work split pane and keeps responsibilities manageable', async () => {
  localStorage.setItem('trade-compass:bot-draft:v1:bot-one', '每周五帮我整理笔记');
  const view: api.Snapshot = { ...snapshot, responsibilities: [{ id: 'existing', state: 'active', revision: 1, spec: {
    objective: '已有的价格观察', trigger: { kind: 'price_condition', symbol: '000001', comparison: 'price_above', threshold: 10 },
  } }] };
  vi.mocked(api.botApi).mockImplementation(async (path='') => (path ? view : {
    bots: [bot], runtime: { running: true, model_configured: true, automatic: true },
  }) as never);
  await render('/bots/bot-one?work');
  const drawer = container.querySelector('.bot-drawer')!;
  expect(drawer.textContent).toContain('已有的价格观察');
  expect(drawer.textContent).toContain('结束职责');
  expect(drawer.querySelector('form')).toBeNull();
  expect(container.querySelectorAll('button[aria-label="关闭"]')).toHaveLength(1);
  expect(container.querySelector('textarea')?.value).toBe('每周五帮我整理笔记');
  const close = drawer.querySelector<HTMLButtonElement>('button[aria-label="关闭"]')!;
  await act(async () => close.click());
  expect(container.querySelector('.bot-drawer')).toBeNull();
  expect(container.querySelectorAll('button[aria-label="Bot 工作与设置"]')).toHaveLength(1);
  expect(container.querySelector('textarea')?.value).toBe('每周五帮我整理笔记');
  expect(vi.mocked(api.botApi).mock.calls.some(call => call[1] === 'POST')).toBe(false);
});
it('renders persisted attentions and partial results without inventing completion', async () => {
  vi.mocked(api.botApi).mockResolvedValueOnce({ bots: [bot], runtime: { running: true, model_configured: true, automatic: true } } as never).mockResolvedValue({ ...snapshot,
    attentions: [{ id:'d1', kind:'health_diagnostic', question:'观察来源暂时不可读', choices:[], state:'open', revision:1,
                   payload:{ diagnostics: [], reported_at:'2026-12-03T02:10:00Z' } },
                 { id:'q1', kind:'question', question:'突破窗口是多少？\n\n1. **价格条件**\n2. 观察周期', choices:['20 日','60 日'], state:'open', revision:1, work_id:'w1' }],
    work: [{ id:'w1', title:'研究笔记', objective:'验证观点', state:'waiting_input', revision:1, outcome:'待确认窗口', updated_at:'2026-11-12' }],
  } as never);
  await render();
  expect(container.textContent).toContain('突破窗口是多少');
  await vi.waitFor(async () => {
    await act(async () => {});
    expect(container.querySelector('#bot-attention-q1 ol')).not.toBeNull();
    expect(container.querySelector('#bot-attention-q1 strong')?.textContent).toBe('价格条件');
  });
  expect(container.querySelector('.bot-pending-pill')).toBeNull();
  expect(container.querySelector('#bot-attention-d1')?.textContent).toContain('知道了');
  expect(container.querySelector('#bot-attention-q1 input')).toBeNull();
  expect(container.querySelector('#bot-attention-q1 ul')?.textContent).toContain('20 日');
  expect(container.querySelector('#bot-attention-q1')?.closest('.bot-message.assistant')).not.toBeNull();
  expect(container.textContent).not.toContain('已完成');
});

it.each(['latest', 'two questions', 'new topic', 'existing draft'] as const)(
  'sends the primary composer with the visible reply target only (%s)', async scenario => {
    const question = (id: string, revision: number, question: string, created_at: string): api.Snapshot['attentions'][number] => ({
      id, kind: 'question', revision, question, created_at, state: 'open', title: '请补充', choices: [],
      uncertainty: '', work_id: null, dedupe_key: id, expires_at: null, payload: null, resolution: null,
    });
    const first = question('q1', 3, '用哪一季？', '2026-12-01T01:00:00Z');
    const second = question('q2', 1, '比较哪家公司？', '2026-12-01T01:10:00Z');
    const attentions = scenario === 'two questions' ? [first, second] : [first];
    const messages = attentions.map(card => ({
      message_id: card.id, role: 'assistant', content: card.question, timestamp: card.created_at, metadata: { attention_id: card.id },
    }));
    if (scenario === 'existing draft') localStorage.setItem(submissions.botDraftKey(bot.id), '原有草稿');
    vi.mocked(submissions.stageSubmission).mockImplementation(async (_id, request) => ({ request }));
    vi.mocked(api.botApi).mockImplementation(async (path = '', method = 'GET') => {
      if (method === 'POST') throw new Error('连接中断');
      return (path ? { ...snapshot, messages, attentions } :
        { bots: [bot], runtime: { running: true, model_configured: true, automatic: true } }) as never;
    });
    await render();
    const composer = container.querySelector('form.bot-composer')!;
    const selected = () => composer.querySelector('.bot-question-reply')?.textContent;
    if (scenario === 'two questions') {
      expect(selected()).toBeUndefined();
      await act(async () => container.querySelector<HTMLButtonElement>('#bot-attention-q1 button')!.click());
    }
    if (scenario === 'new topic') {
      await act(async () => [...composer.querySelectorAll('button')].find(button => button.textContent === '新话题')!.click());
    }
    const attaches = scenario === 'latest' || scenario === 'two questions';
    expect(Boolean(selected()?.includes(first.question))).toBe(attaches);
    const input = composer.querySelector('textarea')!;
    if (scenario !== 'existing draft') {
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, '第三季');
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
    }
    await act(async () => composer.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
    await vi.waitFor(() => expect(vi.mocked(submissions.stageSubmission)).toHaveBeenCalledOnce());
    const request = vi.mocked(submissions.stageSubmission).mock.calls[0][1];
    expect(request.content).toBe(scenario === 'existing draft' ? '原有草稿' : '第三季');
    expect(request.reply_to_question).toEqual(attaches ? { attention_id: first.id, expected_revision: 3 } : undefined);
  },
);
it('renders the security unit on the order and its edit input', async () => {
  const view: api.Snapshot = { ...snapshot, attentions: [{
    id: 'etf-order', kind: 'order_card', title: '买入 510300 100 份 · 订单卡片',
    question: '复核 ETF 方案', choices: [], state: 'open', revision: 1, work_id: null,
    created_at: '2026-12-03T02:00:00Z', expires_at: '2026-12-03T03:00:00Z',
    dedupe_key: 'etf-order', uncertainty: '', resolution: null, quantity_unit: '份',
    payload: {
      account: 'short_stock', symbol: '510300', name: '', side: 'buy', quantity: 100,
      price_min: 1.298, price_max: 1.312, reference_price: 1.311,
      reference_price_source: '行情', reference_price_as_of: '2026-12-03T02:00:00Z',
      expires_at: '2026-12-03T03:00:00Z', risks: [],
    },
  }] };
  vi.mocked(api.botApi).mockImplementation(async (path='') => (path ? view : {
    bots: [bot], runtime: { running: true, model_configured: true, automatic: true },
  }) as never);
  await render();
  const card = container.querySelector('#bot-attention-etf-order')!;
  expect(card.textContent).toContain('买入 100 份');
  expect([...card.querySelectorAll('button')].some(button => button.textContent?.trim() === '同意')).toBe(true);
  const edit = [...card.querySelectorAll('button')].find(button => button.textContent === '修改订单')!;
  await act(async () => edit.click());
  expect(card.querySelector('button[type="submit"]')?.textContent?.trim()).toBe('修改并同意');
  const quantity = card.querySelector<HTMLInputElement>('input[name="quantity"]');
  expect(quantity?.labels?.[0].textContent).toBe('份数');
  expect(quantity?.value).toBe('100');
});
it('shows the bound order in Work and reconciles a withdrawal against the stored result', async () => {
  const card: api.Snapshot['attentions'][number] = {
    id: 'waiting-order', kind: 'order_card', title: '买入 510300 100 份', question: '复核 ETF 方案',
    choices: [], state: 'waiting_price', revision: 3, work_id: null, created_at: '2026-12-03T02:00:00Z',
    expires_at: '2026-12-03T03:00:00Z', dedupe_key: 'waiting-order', uncertainty: '', resolution: null,
    payload: {
      account: 'etf_rotation', account_name: '我的模拟 ETF 账户', symbol: '510300', name: '沪深300ETF',
      side: 'buy', quantity: 100, price_min: 1.298, price_max: 1.312, reference_price: 1.311,
      reference_price_source: '行情', reference_price_as_of: '2026-12-03T02:00:00Z',
      expires_at: '2026-12-03T03:00:00Z', risks: [],
    },
  };
  let current = card;
  let lost = true;
  vi.mocked(api.botApi).mockImplementation(async (path='', method='GET') => {
    if (method === 'POST') {
      if (lost) { lost = false; throw new Error('连接中断'); }
      current = { ...card, state: 'resolved', revision: 4, resolution: { executed_price: 1.305 } };
      throw new Error('订单状态已更新');
    }
    return (path ? { ...snapshot, attentions: [current] } : {
      bots: [bot], runtime: { running: true, model_configured: true, automatic: true },
    }) as never;
  });

  await render('/bots/bot-one?work');
  const drawer = container.querySelector('.bot-drawer')!;
  const orders = drawer.querySelector('.bot-conditional-orders')!;
  expect(orders.textContent).toContain('我的模拟 ETF 账户');
  expect(orders.textContent).toContain('¥1.298 – ¥1.312');
  expect(orders.querySelector('time')?.textContent).toBe('2026-12-03 11:00:00');
  const withdraw = [...orders.querySelectorAll('button')].find(button => button.textContent === '撤单')!;
  await act(async () => withdraw.click());
  expect(orders.querySelector('[role="alert"]')?.textContent).toBe('连接中断');
  await act(async () => withdraw.click());
  await vi.waitFor(async () => {
    await act(async () => {});
    expect(orders.querySelector('[role="status"]')?.textContent).toBe('已成交 · ¥1.305');
  });
  expect(orders.querySelector('[role="alert"]')).toBeNull();
  expect(orders.contains(withdraw)).toBe(false);
  const writes = vi.mocked(api.botApi).mock.calls.filter(call => call[1] === 'POST');
  expect(writes).toHaveLength(2);
  expect(writes[0]).toEqual(['/bot-one/attentions/waiting-order/resolve', 'POST', {
    decision: 'withdraw', expected_revision: 3, request_id: expect.any(String),
  }]);
  expect(writes[1]).toEqual(writes[0]);
  expect(vi.mocked(api.botApi).mock.calls.some(call => call[0]?.endsWith('/quote'))).toBe(false);
});
it('populates the composer from welcome starter tiles without auto-sending or overwriting drafts', async () => {
  vi.mocked(api.botApi).mockImplementation(async (path='') => (path ? snapshot : {
    bots: [bot], runtime: { running: true, model_configured: true, automatic: true },
  }) as never);
  await render();
  const starters = container.querySelectorAll<HTMLButtonElement>('.bot-welcome-starters button');
  expect(starters).toHaveLength(3);
  await act(async () => starters[0]!.click());
  await act(settle);
  const input = container.querySelector('textarea')!;
  expect(input.value).toContain('帮我核对当前模拟持仓');
  expect(document.activeElement).toBe(input);
  expect(vi.mocked(api.botApi).mock.calls.some(call => call[1] === 'POST')).toBe(false);
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!;
    setter.call(input, '保留我的未发草稿');
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
  await act(async () => starters[1]!.click());
  await act(settle);
  expect(input.value).toBe('保留我的未发草稿');
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!;
    setter.call(input, '');
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
  expect(input.value).toBe('');
});
it('sends a selected answer once with its question revision, preserves the draft, and validates price bands', async () => {
  const view: api.Snapshot = {
    ...snapshot,
    messages: [{ message_id: 'm1', role: 'assistant', content: '请选择观察周期：', timestamp: '2026-12-03T02:00:00Z', metadata: { attention_id: 'q-chip' } }],
    attentions: [
      {
        id: 'q-chip', kind: 'question', title: '确认周期', question: '请选择观察周期：',
        choices: ['20 个交易日', '60 个交易日'], state: 'open', revision: 2, work_id: null,
        created_at: '2026-12-03T02:00:00Z', expires_at: null, dedupe_key: 'q-chip', uncertainty: '', payload: null, resolution: null,
      },
      {
        id: 'o-band', kind: 'order_card', title: '买入 510300 100 份', question: '复核区间',
        choices: [], state: 'open', revision: 1, work_id: null, created_at: '2026-12-03T02:05:00Z',
        expires_at: '2026-12-03T03:00:00Z', dedupe_key: 'o-band', uncertainty: '', resolution: null, quantity_unit: '份',
        payload: {
          account: 'etf_rotation', symbol: '510300', name: '沪深300ETF', side: 'buy', quantity: 100,
          price_min: 3.92, price_max: 3.96, reference_price: 3.94, reference_price_source: 'sina_realtime',
          reference_price_as_of: '2026-12-03T02:05:00Z', expires_at: '2026-12-03T03:00:00Z', risks: [],
        },
      },
    ],
  };
  vi.mocked(api.botApi).mockImplementation(async (path='', method) => {
    if (method === 'POST') throw new Error('网络断开');
    return (path ? view : {
      bots: [bot], runtime: { running: true, model_configured: true, automatic: true },
    }) as never;
  });
  vi.mocked(submissions.stageSubmission).mockImplementation(async (_id, request) => ({ request }));
  const draft = '留给下一条的草稿';
  localStorage.setItem(submissions.botDraftKey(bot.id), draft);
  await render();
  const chip = [...container.querySelectorAll<HTMLButtonElement>('#bot-attention-q-chip .bot-choice-chip')].find(b => b.textContent === '20 个交易日')!;
  await act(async () => { chip.click(); chip.click(); });
  await act(settle);
  const writes = () => vi.mocked(api.botApi).mock.calls.filter(call => call[1] === 'POST');
  expect(writes()).toHaveLength(1);
  const request = writes()[0][2];
  expect(request).toEqual({
    request_id: expect.any(String), content: '20 个交易日', sources: [],
    reply_to_question: { attention_id: 'q-chip', expected_revision: 2 },
  });
  const input = container.querySelector<HTMLTextAreaElement>('[aria-label="给 Bot 发消息"]')!;
  expect(input.value).toBe(draft);
  const retry = [...container.querySelectorAll<HTMLButtonElement>('#bot-attention-q-chip button')].find(button => button.textContent === '重试回答')!;
  await act(async () => retry.click());
  await act(settle);
  expect(writes()).toHaveLength(2);
  expect(writes()[1][2]).toEqual(request);
  const orderCard = container.querySelector('#bot-attention-o-band')!;
  expect(orderCard.textContent).toContain('新浪实时行情');
  expect(orderCard.textContent).not.toContain('sina_realtime');
  const edit = [...orderCard.querySelectorAll('button')].find(b => b.textContent === '修改订单')!;
  await act(async () => edit.click());
  const minInput = orderCard.querySelector<HTMLInputElement>('input[name="price_min"]')!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(minInput, '4.10');
    minInput.dispatchEvent(new Event('input', { bubbles: true }));
  });
  await act(async () => orderCard.querySelector('form.bot-order-edit-form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
  expect(orderCard.querySelector('[role="alert"]')?.textContent).toContain('价格区间下限不能高于上限');
  expect(writes()).toHaveLength(2);
  await act(async () => orderCard.querySelector('form.bot-order-edit-form')!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })));
  expect(orderCard.querySelector('form.bot-order-edit-form')).toBeNull();
});
it('renders concise animated live activity with work context and elapsed time when running', async () => {
  const startedAt = new Date(Date.now() - 8000).toISOString();
  const view: api.Snapshot = {
    ...snapshot,
    messages: [{ message_id: 'u1', role: 'user', content: '核对 510300 配置空间', timestamp: startedAt }],
    work: [{ id: 'w-live', title: '沪深300ETF 区间核对', objective: '核实模拟仓现金与日线支撑带', state: 'active', revision: 1, outcome: '', updated_at: startedAt }],
    runs: [{ run_id: 'r-live', work_id: 'w-live', purpose: 'work', status: 'running', error: null, created_at: startedAt,
      activity: { turn_id: 'r-live', revision: 1, phase: null, outcome: 'running',
        entries: [{ id: 'read', label: '查询历史行情', status: 'running' }] } }],
  };
  vi.mocked(api.botApi).mockImplementation(async (path='') => (path ? view : {
    bots: [bot], runtime: { running: true, model_configured: true, automatic: true },
  }) as never);
  await render();
  const live = container.querySelector('.bot-live-activity')!;
  expect(live).not.toBeNull();
  expect(container.textContent).toContain('查询历史行情');
  expect(live.textContent).toContain('正在研究 · 沪深300ETF 区间核对');
  expect(live.textContent).toContain('核实模拟仓现金与日线支撑带');
  expect(live.querySelector('.bot-live-elapsed')?.textContent).toMatch(/^\d+s$/);
  expect(live.textContent).not.toContain('你仍可以补充信息或交办其他工作');
  const openWorkBtn = live.querySelector<HTMLButtonElement>('.bot-live-link')!;
  await act(async () => openWorkBtn.click());
  expect(container.querySelector('.bot-drawer')).not.toBeNull();
});
it('shows the four newest configured works with their states and keeps the work pane accessible', async () => {
  const work = (id: string, title: string, state: string, day: number, fields: Partial<api.Work> = {}): api.Work => ({
    id, title, state, objective: title, revision: 1, outcome: '',
    created_at: `2026-12-0${day}T02:00:00Z`, updated_at: '2026-12-07T03:00:00Z',
    ...fields,
  });
  const view: api.Snapshot = {
    ...snapshot,
    work: [
      work('old', '更早设置的工作', 'completed', 1, { updated_at: '2026-12-08T02:00:00Z' }),
      work('w1', '策略核对', 'completed', 4, { evidence_state: 'partial' }),
      work('w2', '每周复查', 'waiting_source', 6, { next_review_at: '2026-12-09T02:00:00Z' }),
      work('w3', '已取消的跟进', 'cancelled', 3),
      work('occurrence', '盯盘触发的执行', 'active', 7, { responsibility_id: 'watch' }),
    ],
    responsibilities: [
      { id: 'watch', revision: 1, created_at: '2026-12-05T02:00:00Z', state: 'active', spec: {
        objective: '跟踪黄金走势', trigger: { kind: 'price_condition', symbol: '000001', comparison: 'price_above', threshold: 10 },
      } },
    ],
    artifacts: [{ id: 'a1', title: '轮动复盘报告', revision: 1, work_id: 'w1', evidence_state: 'validated', created_at: '2026-12-05T02:00:00Z' }],
    decisions: [{ id: 'd1', revision: 1, kind: 'standing_decision', user_quote: '默认 20 日窗口', enabled: true }],
  };
  vi.mocked(api.botApi).mockImplementation(async (path='') => (path ? view : {
    bots: [bot], runtime: { running: true, model_configured: true, automatic: true },
  }) as never);
  await render();
  const overview = container.querySelector<HTMLElement>('aside[aria-label="运行概览"]')!;
  expect([...overview.querySelectorAll('li')].map(row => [...row.children].map(cell => cell.textContent))).toEqual([
    ['每周复查', '等待下次复查'],
    ['跟踪黄金走势', '已启用'],
    ['策略核对', '部分待核实'],
    ['已取消的跟进', '已停止'],
  ]);
  expect(overview.textContent).not.toMatch(/工作与职责|实验模拟仓|研究报告|我的决定/);
  await act(async () => overview.querySelector<HTMLButtonElement>('button[aria-label="收起概览小窗"]')!.click());
  expect(overview.querySelector('ul')).toBeNull();
  await act(async () => overview.querySelector<HTMLButtonElement>('button[title="展开概览小卡片"]')!.click());
  expect(overview.querySelectorAll('li')).toHaveLength(4);
  await act(async () => overview.querySelector<HTMLButtonElement>('button[aria-label="Bot 工作与设置"]')!.click());
  const pane = container.querySelector('.bot-split-pane.bot-drawer')!;
  expect(pane.getAttribute('aria-modal')).toBe('false');
  expect(pane.textContent).toContain('更早设置的工作');
  expect(pane.textContent).toContain('盯盘触发的执行');
  const input = container.querySelector('textarea')!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, '查看工作时继续对话');
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
  expect(input.value).toBe('查看工作时继续对话');
});

it('shows an empty overview while a reply without any configured work is running', async () => {
  const view: api.Snapshot = {
    ...snapshot,
    runs: [{ run_id: 'reply', work_id: null, purpose: 'conversation', status: 'running', error: null, created_at: '2026-12-06T02:00:00Z' }],
  };
  vi.mocked(api.botApi).mockImplementation(async (path='') => (path ? view : {
    bots: [bot], runtime: { running: true, model_configured: true, automatic: true },
  }) as never);
  await render();
  const overview = container.querySelector<HTMLElement>('aside[aria-label="运行概览"]')!;
  expect(overview.textContent).toContain('暂无工作');
  expect(overview.querySelector('ul')).toBeNull();
  await act(async () => overview.querySelector<HTMLButtonElement>('button[aria-label="Bot 工作与设置"]')!.click());
  expect(container.querySelector('.bot-drawer')?.textContent).not.toContain('暂停全部工作');
});

it('keeps a custom answer at the question through a reload and an uncertain send', async () => {
  const card = {
    id: 'q-inline', kind: 'question' as const, title: '确认范围', question: '观察哪个窗口？',
    choices: ['20 天', '60 天'], state: 'open' as const, revision: 4, work_id: null,
    created_at: '2026-12-03T02:00:00Z', expires_at: null, dedupe_key: 'q-inline', uncertainty: '',
    payload: null, resolution: null,
  };
  const messages = [{
    message_id: 'm1', role: 'assistant', content: card.question, timestamp: card.created_at, metadata: { attention_id: card.id },
  }];
  let saved: submissions.StoredSubmission | null = null;
  vi.mocked(submissions.loadSubmission).mockImplementation(async () => saved);
  vi.mocked(submissions.stageSubmission).mockImplementation(async (_id, request) => saved ??= { request });
  vi.mocked(api.botApi).mockImplementation(async (path = '', method) => {
    if (method === 'POST') throw new Error('连接中断');
    return (path ? { ...snapshot, attentions: [card], messages } : {
      bots: [bot], runtime: { running: true, model_configured: true, automatic: true },
    }) as never;
  });
  const main = () => container.querySelector<HTMLTextAreaElement>('[aria-label="给 Bot 发消息"]')!;
  const inline = () => container.querySelector<HTMLTextAreaElement>('#bot-attention-q-inline textarea')!;
  const type = async (input: HTMLTextAreaElement, value: string) => act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
  await render();
  expect(container.querySelector('.bot-question-reply')).toBeNull();
  expect(inline().form?.querySelector('button')?.disabled).toBe(true);
  await type(main(), '独立的新话题草稿');
  const blockedStorage = vi.spyOn(Storage.prototype, 'setItem').mockImplementationOnce(() => {
    throw new Error('storage is unavailable');
  });
  await type(inline(), '未保存的回答');
  expect(inline().value).toBe('未保存的回答');
  expect(container.querySelector('#bot-attention-q-inline [role="alert"]')?.textContent).toContain('回答草稿尚未保存');
  blockedStorage.mockRestore();
  await type(inline(), '只观察最近 35 个交易日');
  await act(async () => root.unmount()); container.remove();
  await render();
  expect(inline().value).toBe('只观察最近 35 个交易日');
  const send = inline().form!.querySelector('button')!;
  await act(async () => { send.click(); send.click(); });
  await act(settle);
  const target = container.querySelector('#bot-attention-q-inline')!;
  expect(target.querySelector('[role="alert"]')?.textContent).toBe('连接中断');
  expect(main().value).toBe('独立的新话题草稿');
  const retry = [...target.querySelectorAll<HTMLButtonElement>('button')].find(button => button.textContent === '重试回答')!;
  await act(async () => retry.click());
  await act(settle);
  const writes = vi.mocked(api.botApi).mock.calls.filter(call => call[1] === 'POST');
  expect(writes).toHaveLength(2);
  expect(writes[0][2]).toEqual({
    request_id: expect.any(String), content: '只观察最近 35 个交易日', sources: [],
    reply_to_question: { attention_id: card.id, expected_revision: card.revision },
  });
  expect(writes[1][2]).toEqual(writes[0][2]);
});

it('structures work briefs, collapsible long outcomes, paginated sources, and settings navigation inside the right split pane', async () => {
  const longBrief = '请把这条投资笔记交给策略研究员做一次深度核验：某公司营收同比增长 20%，但经营现金流同比下降 30%，笔记据此判断增长质量正在变差，请核对现有证据能支持什么、还有哪些替代解释，以及最值得补查的两项财务指标并把完整报告发回当前对话。';
  const longOutcome = Array.from({ length: 8 }, (_, idx) => `${idx + 1}. **第 ${idx + 1} 条核验结论**：应收账款与存货变动仍待季报原件进一步交叉比对。`).join('\n');
  const manySources: api.Source[] = Array.from({ length: 9 }, (_, idx) => ({
    id: `s${idx + 1}`,
    name: `参考资料 ${idx + 1}`,
    collection: 'web',
    created_at: '2026-12-06T02:00:00Z',
  }));
  const view: api.Snapshot = {
    ...snapshot,
    work: [{
      id: 'w-long',
      title: '黄金与财务笔记核查',
      objective: `${longBrief}\n\n用户补充：只做提醒不下单\n\n用户补充：只做提醒不下单`,
      state: 'completed',
      revision: 2,
      outcome: longOutcome,
      updated_at: '2026-12-06T03:00:00Z',
    }],
    artifacts: [{ id: 'a-val', title: '核验研究报告', revision: 2, work_id: 'w-long', evidence_state: 'validated', created_at: '2026-12-06T03:00:00Z' }],
    sources: manySources,
    decisions: [{ id: 'd1', revision: 1, kind: 'standing_decision', user_quote: '默认 20 日窗口', enabled: true }],
    memory: [],
  };
  vi.mocked(api.botApi).mockImplementation(async (path = '') => {
    if (path.includes('/why?work=w-long')) {
      return {
        trace: {
          target: { kind: 'work', id: 'w-long', title: '黄金与财务笔记核查' },
          events: [{ id: 'e1', kind: 'user_message', created_at: '2026-12-06T02:00:00Z', summary: '初始委托' }],
          runs: [],
          dispositions: [],
          mandates: [],
          batches: [],
          artifacts: [],
          sources: [],
          operations: [],
          attentions: [],
        },
      } as never;
    }
    return (path ? view : {
      bots: [bot], runtime: { running: true, model_configured: true, automatic: true },
    }) as never;
  });

  await render('/bots/b1?work=1');
  const pane = container.querySelector('.bot-split-pane.bot-drawer')!;
  expect(pane).not.toBeNull();

  // Deduplicated consecutive user supplements + clamped brief expand toggle
  const supplements = pane.querySelectorAll('.bot-work-supplement-item');
  expect(supplements).toHaveLength(1);
  expect(supplements[0]?.textContent).toContain('只做提醒不下单');
  const briefToggle = [...pane.querySelectorAll<HTMLButtonElement>('.bot-work-expand-toggle')].find(b => b.textContent === '展开委托')!;
  expect(pane.querySelector('.bot-work-objective')?.getAttribute('data-clamped')).toBe('true');
  await act(async () => briefToggle.click());
  expect(pane.querySelector('.bot-work-objective')?.getAttribute('data-clamped')).toBeNull();

  // Collapsible long outcome preview
  const outcomeBox = pane.querySelector('.bot-work-outcome')!;
  expect(outcomeBox.getAttribute('data-collapsed')).toBe('true');
  const outcomeToggle = [...pane.querySelectorAll<HTMLButtonElement>('.bot-work-expand-toggle')].find(b => b.textContent === '展开完整结论')!;
  await act(async () => outcomeToggle.click());
  expect(outcomeBox.getAttribute('data-collapsed')).toBeNull();

  // Drill into Work History -> formatted outcome + back breadcrumb
  await act(async () => pane.querySelector<HTMLButtonElement>('#bot-work-history-w-long')!.click());
  await act(settle);
  expect(pane.querySelector('.bot-work-history-outcome')?.getAttribute('data-collapsed')).toBe('true');
  const backToWork = [...pane.querySelectorAll<HTMLButtonElement>('.bot-panel-back')].find(b => b.textContent?.includes('返回工作'))!;
  await act(async () => backToWork.click());

  // Artifacts tab -> validated badge + paginated sources (> 6)
  const artifactsTab = [...pane.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find(t => t.textContent === '成果')!;
  await act(async () => artifactsTab.click());
  expect(pane.querySelector('.bot-evidence-tag')?.textContent).toBe('已核验');
  expect(pane.querySelectorAll('.bot-file-row')).toHaveLength(1 + 6);
  const moreSourcesBtn = [...pane.querySelectorAll<HTMLButtonElement>('button')].find(b => b.textContent === '展开全部 9 份资料')!;
  await act(async () => moreSourcesBtn.click());
  expect(pane.querySelectorAll('.bot-file-row')).toHaveLength(1 + 9);

  // Settings hub -> structured governance rows preserving exact accessible labels & subview back navigation
  const settingsTab = [...pane.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find(t => t.textContent === '设置')!;
  await act(async () => settingsTab.click());
  expect(pane.querySelector('.bot-seat-profile')).not.toBeNull();
  const decisionsRow = pane.querySelector<HTMLButtonElement>('[aria-labelledby="bot-settings-decisions-title"]')!;
  expect(document.getElementById(decisionsRow.getAttribute('aria-labelledby')!)?.textContent).toBe('我的决定');
  await act(async () => decisionsRow.click());
  expect(pane.textContent).toContain('默认 20 日窗口');
  await act(async () => pane.querySelector<HTMLButtonElement>('.bot-panel-back')!.click());
  const memoryRow = pane.querySelector<HTMLButtonElement>('[aria-labelledby="bot-settings-memory-title"]')!;
  expect(document.getElementById(memoryRow.getAttribute('aria-labelledby')!)?.textContent).toBe('记忆');
  await act(async () => memoryRow.click());
  expect(pane.textContent).toContain('当前席位暂无专属记忆');
});

it('shows only the research capabilities enabled for this Bot', async () => {
  const capabilities = { ...api.defaultSpec.capabilities, portfolio_readonly: true, web_research: false,
    quantitative_research: true, experimental_lab: false };
  const selected = { ...bot, spec: { ...bot.spec, capabilities } };
  vi.mocked(api.botApi).mockImplementation(async path =>
    (path ? { ...snapshot, bot: selected } : { bots: [selected], runtime: { running: true } }) as never);
  await render();
  const labels = [...container.querySelectorAll('.bot-welcome-caps li')].map(item => item.textContent);
  expect(labels).toEqual(['只读持仓', '量化分析']);
});

function researchMessage(n: number, group: string, study = 'study'): api.Message {
  const subject = String(n).padStart(6, '0') + '.SZ';
  return {
    message_id: 'research-' + n, timestamp: '2026-10-30T14:00:0' + n + 'Z', role: 'assistant',
    content: subject + ' 原判断 ' + n + ' 的依据和复查条件',
    metadata: { discovery_study: study, research_series: {
      id: group, hypothesis: group, subject, day: '2026-10-30', finding: '调整金额 ' + n,
    } },
  };
}

it('groups related alerts in the same run and keeps each original and its own evidence link', async () => {
  localStorage.setItem('trade-compass:bot-draft:v1:bot-one', '给同事的备忘');
  const messages = ['结算周期', '订单取消', '结算周期', '订单取消'].map((label, i) => researchMessage(i+1, label));
  vi.mocked(api.botApi).mockImplementation(async (path = '') => (path ? { ...snapshot, messages, has_discovery: true } :
    { bots: [bot], runtime: { running: true, model_configured: true, automatic: true } }) as never);
  await render();
  expect(container.querySelectorAll('.bot-message')).toHaveLength(2);
  const [first, second] = container.querySelectorAll<HTMLDetailsElement>('details.bot-research-series');
  expect(first.querySelector('summary')?.textContent).toContain('结算周期');
  expect(first.querySelector('summary')?.textContent).toContain('未经核验');
  expect(second.querySelector('summary')?.textContent).toContain('订单取消');
  expect(first.open).toBe(false);
  await act(() => first.querySelector('summary')?.click());
  expect(first.open).toBe(true);
  expect(first.textContent).toContain('原判断 1 的依据和复查条件');
  expect(first.textContent).toContain('原判断 3 的依据和复查条件');
  expect(first.textContent).not.toContain('原判断 2');
  expect([...first.querySelectorAll('button')].filter(b => b.textContent?.includes('查看研究依据与跟踪'))).toHaveLength(2);
  expect(container.querySelector('textarea')?.value).toBe('给同事的备忘');
});

it('never joins alerts across an intervening turn, a question, or another study', () => {
  const a = researchMessage(1, '回款');
  const b = researchMessage(3, '回款');
  const middle = researchMessage(2, '回款');
  const card: Attention = {
    id: 'question', created_at: middle.timestamp, kind: 'question', dedupe_key: 'q', title: '选择范围',
    choices: [], question: '哪一家？', uncertainty: '', state: 'open', revision: 1, work_id: null,
    expires_at: null, payload: null, resolution: null,
  };
  expect(timeline([], [])).toEqual([]);
  expect(timeline([a], [])[0].series).toBeUndefined();
  expect(timeline([b, a], [])[0].series).toEqual([a, b]);
  for (const note of [
    { ...middle, role: 'user' }, { ...middle, metadata: {} },
    { ...middle, metadata: { ...middle.metadata, attention_id: card.id } },
    researchMessage(2, '回款', 'new-study'),
  ]) {
    const entries = timeline([a, b, note], []);
    expect(entries.map(e => e.message)).toEqual([a, note, b]);
    expect(entries.every(e => !e.series)).toBe(true);
  }
  expect(timeline([a, b], [card]).map(e => e.key)).toEqual([a.message_id, card.id, b.message_id]);
});
