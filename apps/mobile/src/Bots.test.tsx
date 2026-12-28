// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { api } from './native';
import { Bots } from './Bots';

vi.mock('./native', async (importOriginal) => ({ ...await importOriginal<typeof import('./native')>(), api: vi.fn() }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

it('distinguishes missing messages from a first conversation without losing the draft', async () => {
  const bot = { id: 'bot', is_primary: true, spec: { name: '研究' }, lifecycle: 'active' };
  localStorage.setItem('compass.bot-draft.v1:isolated-computer:bot', '核对合同');
  vi.mocked(api).mockImplementation(async path => {
    if (path === 'bots') return [bot];
    if (path === 'bots/bot') return { bot, conversation_issue: 'missing_message', work: [], messages: [], attentions: [], labs: [], artifacts: [], decisions: [] };
    throw new Error(path);
  });
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(<Bots computerId="isolated-computer" />));
    expect(host.textContent).toContain('主对话缺少已保存的消息');
    expect(host.querySelector('.conversation-welcome')).toBeNull();
    expect(host.querySelector('textarea')?.value).toBe('核对合同');
    expect(host.querySelector<HTMLButtonElement>('.mobile-bot-send')?.disabled).toBe(true);
  } finally {
    await act(async () => root.unmount());
    host.remove();
    localStorage.clear();
    vi.resetAllMocks();
  }
});

it('distinguishes incomplete evidence from completed and failed work', async () => {
  const bot = { id: 'bot', is_primary: true, spec: { name: '罗盘幕僚' }, lifecycle: 'active' };
  const work = [
    { id: 'partial', title: '集中度核对', state: 'completed', evidence_state: 'partial', outcome: '分钟行情已过期。' },
    { id: 'complete', title: '核对可用现金', state: 'completed', outcome: '已核对现金。' },
    { id: 'failed', title: '分析审阅', state: 'failed', outcome: '事实审阅尚未完成。' },
  ];
  vi.mocked(api).mockImplementation(async path => {
    if (path === 'bots') return [bot];
    if (path === 'bots/bot') return { bot, work, messages: [], attentions: [], labs: [], artifacts: [], decisions: [] };
    throw new Error(path);
  });
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(<Bots computerId="isolated-computer" />));
    const open = [...host.querySelectorAll('button')].find(button => button.textContent?.includes('工作与设置'));
    await act(async () => open!.click());
    const badges = [...host.querySelectorAll('.task-card .section-heading span')].map(node => node.textContent);
    expect(badges).toEqual(['部分待核实', '已完成', '执行失败']);
    expect(host.textContent).toContain('分钟行情已过期。');
  } finally {
    await act(async () => root.unmount());
    host.remove();
    localStorage.clear();
    vi.resetAllMocks();
  }
});

it('keeps recent fills visible in archived sandbox details and reports missing fill history', async () => {
  const bot = { id: 'bot', is_primary: true, spec: { name: '罗盘幕僚' }, lifecycle: 'active' };
  const lab = { lab_id: 'lab', work_id: 'test-work', name: '策略实验仓', hypothesis: '核对隔离记账', state: 'archived',
    initial_capital: 100000, available_cash: 100039, total_equity: 100039, total_return_pct: 0.04,
    valuation_is_fresh: true, trade_count: 3, positions: [],
    recent_trades: [
      { trade_id: 'sell', symbol: '000001', side: 'sell', quantity: 100, quantity_unit: '股', price: 10.5, timestamp: '2026-12-02T10:05:00' },
      { trade_id: 'buy', symbol: '510300', side: 'buy', quantity: 100, quantity_unit: '份', price: 1.311, timestamp: '2026-12-01T02:05:00Z' },
    ],
  };
  const legacy = { ...lab, work_id: null, lab_id: 'legacy', name: '旧实验仓', trade_count: 1, recent_trades: undefined };
  const empty = { ...lab, work_id: null, lab_id: 'empty', name: '新实验仓', trade_count: 0, recent_trades: [] };
  vi.mocked(api).mockImplementation(async path => {
    if (path === 'bots') return [bot];
    if (path === 'bots/bot') return { bot, artifacts: [], messages: [], attentions: [], labs: [lab, legacy, empty], decisions: [], work: [{ id: 'test-work', title: '策略核对', state: 'completed' }] };
    const detail = [lab, legacy, empty].find(item => path === `bots/bot/labs/${item.lab_id}`);
    if (detail) return detail;
    throw new Error(path);
  });
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  const click = async (label: string) => {
    const button = [...host.querySelectorAll('button')].find(item => item.textContent === label);
    expect(button).toBeDefined();
    await act(async () => button!.click());
  };
  try {
    await act(async () => root.render(<Bots computerId="isolated-computer" />));
    await click('工作与设置');
    await click('查看实验仓');
    expect(host.textContent).not.toContain('旧实验仓');
    expect(host.textContent).not.toContain('新实验仓');
    expect(host.textContent).toContain('最近 2 笔成交');
    expect([...host.querySelectorAll('time')].map(item => item.textContent)).toEqual(['2026-12-02 10:05:00', '2026-12-01 10:05:00']);
    expect(host.textContent).toContain('卖出 000001 · 100 股 · ¥10.5/股');
    expect(host.textContent).toContain('买入 510300 · 100 份 · ¥1.311/份');
    expect(host.textContent).not.toContain('归档实验仓');
    await click('返回工作');
    await click('查看未关联工作的历史实验仓');
    expect(host.textContent).not.toContain('策略实验仓');
    await click('旧实验仓 · 已归档');
    expect(host.textContent).toContain('1 笔成交');
    expect(host.textContent).toContain('成交明细暂不可查看');
    await click('新实验仓 · 已归档');
    expect(host.textContent).toContain('0 笔成交');
    expect(host.textContent).not.toContain('成交明细暂不可查看');
  } finally {
    await act(async () => root.unmount());
    host.remove();
    localStorage.clear();
    vi.resetAllMocks();
  }
});

it('shows only scoped missing requirements inside the selected specialist receipt', async () => {
  const bot = { id: 'bot', is_primary: true, spec: { name: '罗盘幕僚' }, lifecycle: 'active' };
  const messages = [
    { state: 'missing_evidence' },
    { state: 'missing_evidence', missing_items: ['股东大会实际赞成票数'] },
    { state: 'execution_failed', missing_items: ['另一项工作资料'] },
  ].map((receipt, index) => ({
    message_id: `receipt-${index}`, role: 'assistant', timestamp: `2026-12-02T02:0${index}:00Z`,
    content: '专员回执', metadata: { delegation_receipt: { specialist_name: '独立复核席', ...receipt } },
  }));
  vi.mocked(api).mockImplementation(async path => {
    if (path === 'bots') return [bot];
    if (path === 'bots/bot') return { bot, artifacts: [], messages, attentions: [], labs: [], decisions: [], work: [] };
    throw new Error(path);
  });
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(<Bots computerId="isolated-computer" />));
    const [legacy, current, failed] = host.querySelectorAll<HTMLDetailsElement>('.bot-delegation-receipt');
    expect(current.open).toBe(false);
    await act(async () => current.querySelector('summary')!.click());
    expect(current.open).toBe(true);
    expect(current.querySelector('ul[aria-label="待核实事项"] li')?.textContent).toBe('股东大会实际赞成票数');
    expect(current.querySelector('button')).toBeNull();
    expect(legacy.textContent).toContain('资料不足');
    expect(legacy.querySelector('ul')).toBeNull();
    expect(failed.textContent).toContain('执行失败');
    expect(failed.querySelector('ul')).toBeNull();
  } finally {
    await act(async () => root.unmount());
    host.remove();
    localStorage.clear();
    vi.resetAllMocks();
  }
});

it('keeps text and structured bot reports readable with their evidence state and retry', async () => {
  const bot = { id: 'bot', is_primary: true, spec: { name: '研究伙伴', instructions: '核实研究证据。' }, lifecycle: 'active' };
  const structuredId = 'ab'.repeat(16);
  const artifacts = [
    { id: 'text', title: '纯文本成果', revision: 1 },
    { id: structuredId, title: '结构化成果', revision: 2 },
  ];
  let textReads = 0;
  vi.mocked(api).mockImplementation(async path => {
    switch (path) {
      case 'bots': return [bot];
      case 'bots/bot': return { bot, artifacts, messages: [], attentions: [], labs: [], decisions: [], work: [] };
      case 'bots/bot/artifacts/text':
        if (++textReads === 1) throw new Error('暂时无法读取成果');
        return { title: artifacts[0].title, content: '原始研究正文', evidence_state: 'partial' };
      case `bots/bot/artifacts/${structuredId}`: return { title: artifacts[1].title, content: { report: '结构化报告正文' }, evidence_state: 'validated', can_delegate: true };
      default: throw new Error(path);
    }
  });
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  const click = async (label: string) => {
    const button = [...host.querySelectorAll('button')].find(button => button.textContent?.startsWith(label) || button.querySelector('h3')?.textContent === label);
    expect(button).toBeDefined();
    await act(async () => button!.click());
  };
  try {
    await act(async () => root.render(<Bots computerId="isolated-computer" />));
    await click('工作与设置');
    await click('成果');
    await click('纯文本成果');
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('暂时无法读取成果');
    await click('重试');
    expect(host.textContent).toContain('原始研究正文');
    expect(host.textContent).toContain('部分资料待核实');
    expect(host.textContent).not.toContain('复制成果引用');
    await click('返回成果');
    await click('结构化成果');
    expect(host.textContent).toContain('结构化报告正文');
    expect(host.textContent).not.toContain('部分资料待核实');
    await click('复制成果引用');
    expect(host.textContent).toContain(`#bot-artifact-${structuredId}`);
  } finally {
    await act(async () => root.unmount());
    host.remove();
    localStorage.clear();
    vi.resetAllMocks();
  }
});

it('opens the strategy of the selected weekly message and retries its own read', async () => {
  const bot = { id: 'bot', is_primary: true, spec: { name: '罗盘幕僚' }, lifecycle: 'active' };
  const messages = ['older-run', 'newer-run'].map((id, index) => ({
    message_id: id, role: 'assistant', timestamp: `2026-12-${index ? '12' : '05'}T02:00:00Z`,
    content: `## 周末回顾\n\n[查看本次周度任务](/jobs/weekly/workspace?run=${id})`, metadata: { weekly_run_id: id },
  }));
  messages.push({ message_id: 'unbound', role: 'assistant', timestamp: '2026-12-13T02:00:00Z',
    content: '[其他运行](/jobs/weekly/workspace?run=unbound)', metadata: { weekly_run_id: 'newer-run' } });
  let failFirstRead: () => void = () => {};
  let olderReads = 0;
  vi.mocked(api).mockImplementation(async path => {
    if (path === 'bots') return [bot];
    if (path === 'bots/bot') return { bot, artifacts: [], messages, attentions: [], labs: [], decisions: [], work: [] };
    if (path === 'bots/bot/weekly-reviews/older-run') {
      if (++olderReads === 1) return new Promise((_resolve, reject) => { failFirstRead = () => reject(new Error('offline')); });
      return { status: 'completed', report: '旧周已发布正文' };
    }
    if (path === 'bots/bot/weekly-reviews/newer-run') return { status: 'degraded', report: '本周分类待核对。' };
    throw new Error(path);
  });
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  const click = async (label: string, index = 0) => {
    const button = [...host.querySelectorAll('button')].filter(button => button.textContent === label)[index];
    expect(button).toBeDefined();
    await act(async () => button!.click());
  };
  try {
    await act(async () => root.render(<Bots computerId="isolated-computer" />));
    expect([...host.querySelectorAll('button')].some(button => button.textContent === '其他运行')).toBe(false);
    await click('查看本次周度任务');
    expect(host.querySelector('dialog [role="status"]')?.textContent).toBe('正在读取周度策略正文…');
    await act(async () => failFirstRead());
    expect(host.querySelector('dialog [role="alert"]')?.textContent).toContain('暂时无法读取本次周度策略正文');
    await click('重试');
    expect(host.querySelector('dialog')?.textContent).toContain('旧周已发布正文');
    await click('关闭');
    await click('查看本次周度任务', 1);
    expect(host.querySelector('dialog')?.textContent).toContain('本周分类待核对');
    expect(host.querySelector('dialog [role="status"]')?.textContent).toBe('部分完成');
    expect(host.querySelector('dialog')?.textContent).not.toContain('旧周已发布正文');
  } finally {
    await act(async () => root.unmount());
    host.remove();
    localStorage.clear();
    vi.resetAllMocks();
  }
});

it('leaves the notification click pending until its card can receive focus', async () => {
  const bot = { id: 'bot', is_primary: true, spec: { name: '罗盘幕僚' }, lifecycle: 'active' };
  const card = { id: 'ab'.repeat(16), kind: 'question', state: 'open', title: '确认观察窗口',
    question: '使用哪个窗口？', choices: [], created_at: '2026-12-02T02:00:00Z' };
  const message = { message_id: 'weekly', role: 'assistant', timestamp: '2026-12-03T02:00:00Z',
    content: '[查看本次周度任务](/jobs/weekly/workspace?run=weekly)', metadata: { weekly_run_id: 'weekly' } };
  vi.mocked(api).mockImplementation(async path => {
    if (path === 'bots') return [bot];
    if (path === 'bots/bot') return { bot, messages: [message], attentions: [card], artifacts: [], labs: [], decisions: [], work: [] };
    if (path === 'bots/bot/weekly-reviews/weekly') return { status: 'completed', report: '已发布周度回顾' };
    throw new Error(path);
  });
  localStorage.setItem('compass.bot-draft.v1:isolated-computer:bot', '保留的草稿');
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  const opened = vi.fn();
  const focus = HTMLElement.prototype.focus;
  let blocked = true;
  const spy = vi.spyOn(HTMLElement.prototype, 'focus').mockImplementation(function (this: HTMLElement, options) {
    if (!blocked || this.id !== `bot-attention-${card.id}`) focus.call(this, options);
  });
  const target = { bot_id: bot.id, attention_id: card.id };
  const finishNavigation = () => {
    opened();
    root.render(<Bots computerId="isolated-computer" />);
  };
  try {
    await act(async () => root.render(<Bots computerId="isolated-computer" />));
    const showReport = [...host.querySelectorAll('button')].find(button => button.textContent === '查看本次周度任务')!;
    await act(async () => showReport.click());
    expect(host.querySelector('dialog')?.textContent).toContain('已发布周度回顾');
    await act(async () => root.render(<Bots computerId="isolated-computer" target={target} onTargetOpened={finishNavigation} />));
    expect(host.querySelector('dialog')).toBeNull();
    expect(opened).not.toHaveBeenCalled();
    blocked = false;
    await act(async () => root.render(<Bots computerId="isolated-computer" target={target} onTargetOpened={finishNavigation} />));
    expect(document.activeElement?.id).toBe(`bot-attention-${card.id}`);
    expect(opened).toHaveBeenCalledOnce();
    expect(host.querySelector('textarea')?.value).toBe('保留的草稿');
  } finally {
    spy.mockRestore();
    await act(async () => root.unmount());
    host.remove();
    localStorage.clear();
    vi.resetAllMocks();
  }
});

it('opens only the issuer document recorded by the scheduled briefing', async () => {
  const bot = { id: 'bot', is_primary: true, spec: { name: '研究伙伴', instructions: '' }, lifecycle: 'active' };
  const issuer = 'https://static.cninfo.com.cn/finalpage/2026-11-25/1225687058.PDF#page=3';
  const inferred = 'https://static.cninfo.com.cn/finalpage/2026-11-25/1225686991.PDF#page=1';
  const messages = [
    { message_id: 'brief', role: 'assistant', timestamp: '2026-12-02T00:50:00Z',
      content: `[发行人公告已核对](${issuer}) · [尚未核实](${inferred})`,
      metadata: { premarket_run_id: 'run', premarket_issuer_links: [issuer] } },
    { message_id: 'ordinary', role: 'assistant', timestamp: '2026-12-02T02:00:00Z',
      content: `[聊天中的公告](${issuer})`, metadata: {} },
    { message_id: 'user-entry', role: 'user', timestamp: '2026-12-02T02:01:00Z',
      content: `[用户输入](${issuer})`, metadata: { premarket_run_id: 'run', premarket_issuer_links: [issuer] } },
  ];
  vi.mocked(api).mockImplementation(async path => {
    if (path === 'bots') return [bot];
    if (path === 'bots/bot') return { bot, artifacts: [], messages, attentions: [], labs: [], decisions: [], work: [] };
    throw new Error(path);
  });
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(<Bots computerId="isolated-computer" />));
    const anchors = [...host.querySelectorAll('article a')];
    expect(anchors.map(anchor => anchor.textContent)).toEqual(['发行人公告已核对']);
    expect(anchors[0]?.getAttribute('href')).toBe(issuer);
    expect(anchors[0]?.getAttribute('rel')).toBe('noreferrer');
    expect(host.textContent).toContain('尚未核实');
    expect(host.textContent).toContain('聊天中的公告');
  } finally {
    await act(async () => root.unmount());
    host.remove();
    localStorage.clear();
    vi.resetAllMocks();
  }
});

it.each(['active', 'ended'])('keeps price observation history for a %s duty with the correct controls', async state => {
  const bot = { id: 'bot', is_primary: true, spec: { name: '研究伙伴', instructions: '' }, lifecycle: 'active' };
  const condition = { kind: 'price_condition', symbol: '000001', comparison: 'price_above', threshold: 1 };
  const evidence = { condition, actual_wake_at: '2026-12-03T05:16:07Z', price: 12.13, price_as_of: '2026-12-03T05:16:00Z' };
  vi.mocked(api).mockImplementation(async path => {
    if (path === 'bots') return [bot];
    if (path === 'bots/bot/why?responsibility=rule') return {
      records: [
        {
          event_id: 'sourced', outcome: 'would_notify', evidence: { ...evidence, objective: '有来源的观察', source: 'sina' },
          price_analysis: { state: 'withdrawn', reason: 'quote_outside_approval' },
        },
        { event_id: 'legacy', outcome: 'would_notify', evidence: { ...evidence, objective: '旧观察', source: null } },
      ],
      rules: [], window_days: 7, next_before: null,
    };
    return { bot, artifacts: [], messages: [], attentions: [], labs: [], decisions: [], work: [],
      responsibilities: [{ id: 'rule', state, spec: { objective: '观察平安银行价格', trigger: condition } }] };
  });
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(<Bots computerId="isolated-computer" />));
    for (const label of ['工作与设置', '查看观察记录']) {
      if (label === '查看观察记录') {
        const duties = host.querySelector('[aria-label="长期职责"]')!;
        expect(duties.textContent).toContain('观察平安银行价格');
        expect(duties.textContent?.includes('结束观察')).toBe(state === 'active');
        expect(duties.textContent?.includes('已结束')).toBe(state === 'ended');
      }
      const button = [...host.querySelectorAll('button')].find(item => item.textContent === label);
      expect(button).toBeDefined();
      await act(async () => button!.click());
    }
    const entries = [...host.querySelectorAll('section[aria-label="观察回放"] article')];
    expect(entries).toHaveLength(2);
    const [sourced, legacy] = entries;
    expect(sourced?.textContent).toMatch(/行情时间 .* · sina/);
    expect(sourced?.textContent).toContain('无法确认价格命中发生在你同意之后');
    expect(legacy?.textContent).toContain('行情时间');
    expect(legacy?.textContent).not.toContain('sina');
  } finally {
    await act(async () => root.unmount());
    host.remove();
    localStorage.clear();
    vi.resetAllMocks();
  }
});

it('shows announcement gaps and opens the matching disclosure from observation replay', async () => {
  const bot = { id: 'bot', is_primary: true, spec: { name: '研究伙伴', instructions: '' }, lifecycle: 'active' };
  const condition = { kind: 'announcement', symbol: '000001' };
  const evidence = { condition, objective: '观察平安银行公告', actual_wake_at: '2026-12-02T02:15:00Z', source: '东方财富公告' };
  const url = 'https://pdf.dfcfw.com/pdf/H2_AN202612021831245502_1.pdf';
  vi.mocked(api).mockImplementation(async path => {
    if (path === 'bots') return [bot];
    if (path === 'bots/bot/why?responsibility=rule') return {
      records: [
        { event_id: 'gap', outcome: 'observation_gap', evidence: { ...evidence, reason: 'announcement_coverage_unconfirmed' } },
        { event_id: 'change', outcome: 'announcement_added', evidence: { ...evidence, announcements: [
          { event_id: 'announcement', title: '关于股东大会的公告', published_on: '2026-12-02', url },
        ] } },
      ],
      rules: [{ id: 'rule', condition, objective: evidence.objective, baseline_established: true, monitoring: true }],
      window_days: 7, next_before: null,
    };
    return { bot, artifacts: [], messages: [], attentions: [], labs: [], decisions: [], work: [],
      responsibilities: [{ id: 'rule', state: 'active', spec: { objective: evidence.objective, trigger: condition } }] };
  });
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(<Bots computerId="isolated-computer" />));
    const click = async (label: string) => {
      const button = [...host.querySelectorAll('button')].find(item => item.textContent === label);
      expect(button).toBeDefined();
      await act(async () => button!.click());
    };
    await click('工作与设置');
    expect([...host.querySelectorAll('.mobile-bot-tabs button')].map(item => item.textContent)).toEqual(['工作', '成果', '设置']);
    await click('查看观察记录');
    expect(host.querySelector('.bot-observation-timeline')?.textContent).toContain('本次观察未能确认');
    expect(host.textContent).toContain('公告来源这次没有返回列表，无法确认有无新增');
    expect(host.textContent).not.toContain('公告无新增');
    expect(host.textContent).not.toContain('申请开启对话提醒');
    const announcement = host.querySelector(`a[href="${url}"]`);
    expect(announcement?.closest('details')?.querySelector('summary')?.textContent).toBe('查看 1 条新增公告');
    expect(announcement?.textContent).toBe('关于股东大会的公告');
  } finally {
    await act(async () => root.unmount());
    host.remove();
    localStorage.clear();
    vi.resetAllMocks();
  }
});


it('opens only the report delivered for the selected work and returns to its timeline', async () => {
  const bot = { id: 'bot', is_primary: true, spec: { name: '研究伙伴' }, lifecycle: 'active' };
  const work = [
    { id: 'verified', title: '已核验的研究', state: 'completed', outcome: '核验已完成。' },
    { id: 'incomplete', title: '缺资料的研究', state: 'failed', outcome: '本次没有可交付的报告。' },
  ];
  vi.mocked(api).mockImplementation(async path => {
    if (path === 'bots') return [bot];
    if (path === 'bots/bot') return { bot, artifacts: [], messages: [], attentions: [], labs: [], decisions: [], work };
    if (path === 'bots/bot/artifacts/verified-report') return { title: '已核验报告', content: '核验后的正文。' };
    const selected = work.find(item => path === 'bots/bot/why?work=' + item.id);
    if (selected) return { trace: {
      target: { kind: 'work', id: selected.id, title: selected.title },
      events: [
        { id: 'result', kind: 'delegation_result', created_at: '2026-12-06T06:42:23Z',
          artifact_id: selected.id === 'verified' ? 'verified-report' : undefined },
        { id: 'request', kind: 'user_message', created_at: '2026-12-06T06:40:03Z', summary: '帮我核对原始证据。' },
      ],
      runs: [], artifacts: [], attentions: [],
    } };
    throw new Error(path);
  });
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  const click = async (label: string, within: ParentNode = host) => {
    const button = [...within.querySelectorAll('button')].find(item => item.textContent?.trim() === label);
    expect(button).toBeDefined();
    await act(async () => button!.click());
  };
  const card = (title: string) =>
    [...host.querySelectorAll('article')].find(item => item.querySelector('h3')?.textContent === title)!;
  try {
    await act(async () => root.render(<Bots computerId="isolated-computer" />));
    await click('工作与设置');
    await click('查看工作记录', card('已核验的研究'));
    expect([...host.querySelectorAll('.bot-work-timeline strong')].map(item => item.textContent))
      .toEqual(['你的委托或补充', '专员已回传处理结果']);
    expect(host.textContent).not.toContain('查看原始执行记录');
    await click('查看研究报告');
    expect(vi.mocked(api)).toHaveBeenCalledWith('bots/bot/artifacts/verified-report');
    expect(host.textContent).toContain('核验后的正文。');
    await click('返回工作记录');
    expect(host.querySelector('.bot-work-timeline')?.textContent).toContain('核验已完成。');
    await click('返回工作');
    expect(document.activeElement?.id).toBe('bot-work-history-verified');
    await click('查看工作记录', card('缺资料的研究'));
    expect(host.querySelector('.bot-work-timeline')?.textContent).toContain('本次没有可交付的报告。');
    expect(host.querySelector('.bot-work-timeline button')).toBeNull();
  } finally {
    await act(async () => root.unmount());
    host.remove();
    localStorage.clear();
    vi.resetAllMocks();
  }
});
