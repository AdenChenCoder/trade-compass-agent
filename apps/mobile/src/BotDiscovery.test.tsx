// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { BotDiscovery } from './BotDiscovery';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const report = {
  id: 'report', day: '2026-06-11', report: '回款变化', live_web: false, consulted_days: [], reused_filings: [],
  decisions: [{ id: 'decision', subject: '000001.SZ', finding: '回款延迟', invalidate: '恢复', action: 'correct',
    parent: '2026-06-10', revisit: '2026-08-01', control: { state: 'active', revision: 3 } }],
  feedback: { reaction: null, revision: 0 },
};

it('opens the correction, separates feedback from tracking and avoids resending after an uncertain result', async () => {
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  const button = (name: string) => [...host.querySelectorAll('button')].find(b => b.textContent === name);
  const click = (name: string) => act(async () => { button(name)!.click(); });
  let feedback: { reaction: string | null; revision: number } = report.feedback;
  const request = vi.fn(async (path: string, method?: string, body?: unknown) => {
    if (method === 'POST') {
      if (path === '/discovery/control') throw new Error('disconnect');
      feedback = { revision: feedback.revision + 1, reaction: (body as { reaction: string }).reaction };
      return {};
    }
    return { active: true, status: 'stopped', items: [], native_reviews: [{ ...report, feedback }] };
  });
  try {
    await act(async () => root.render(<BotDiscovery request={request as never} target={{ id: 'report', decision: 'decision' }} />));
    expect(host.querySelector('details')!.open).toBe(true);
    expect(document.activeElement!.id).toBe('bot-followup-decision');
    await click('有帮助');
    expect(button('有帮助')!.getAttribute('aria-pressed')).toBe('true');
    await click('撤回反馈');
    expect(button('撤回反馈')).toBeUndefined();
    expect(host.textContent).toContain('反馈已撤回');
    expect(request).toHaveBeenCalledWith('/discovery/feedback', 'POST', expect.objectContaining({
      expected_revision: 1, study_id: report.id, reaction: 'clear',
    }));
    await click('接管这项跟踪');
    await click('取消');
    expect(request.mock.calls.filter(c => c[0] === '/discovery/control')).toHaveLength(0);
    await click('暂停这项跟踪');
    expect(host.textContent).toContain('无法确认是否保存');
    expect(button('暂停这项跟踪')!.disabled).toBe(true);
    await click('刷新');
    expect(button('暂停这项跟踪')!.disabled).toBe(false);
    expect(request.mock.calls.filter(c => c[0] === '/discovery/control')).toHaveLength(1);
    expect(request).toHaveBeenCalledWith('/discovery/control', 'POST', expect.objectContaining({
      study_id: 'decision', expected_revision: 3, action: 'pause',
    }));
  } finally {
    await act(async () => root.unmount());
    host.remove();
  }
});

it('shows the reason for a withheld correction and preserves the earlier message status', async () => {
  const host = document.createElement('div');
  const root = createRoot(host);
  const request = vi.fn(async () => ({
    active: true, status: 'stopped', items: [{ id: 'old', day: '2026-06-10', name: '回款', delivery: { status: 'local' } }],
    native_reviews: [{ ...report, decisions: [
      { ...report.decisions[0], delivery: 'withheld', delivery_reason: 'inactive' },
      { ...report.decisions[0], id: 'other', delivery: 'unknown' },
    ] }],
  }));
  try {
    await act(async () => root.render(<BotDiscovery request={request as never} />));
    expect(host.querySelector('#bot-study-old')!.textContent).toContain('已写入主对话');
    expect(host.querySelector('#bot-followup-decision')!.textContent).toContain('未发布 · 研究权限或状态已变化');
    expect(host.querySelector('#bot-followup-other')!.textContent).toContain('消息状态待核实');
    expect(host.querySelector('#bot-study-report')!.textContent).not.toContain('已写入主对话');
  } finally {
    await act(async () => root.unmount());
  }
});

it('pairs a later suspension with the historical correction that it affects', async () => {
  const host = document.createElement('div');
  const root = createRoot(host);
  const update = { day: '2026-06-12', impact: '校正观察期', lesson: '保留旧判断', program: 'revision' };
  const trial = { day: '2026-06-15', disposition: 'suspend', impact: '仍有遗漏', lesson: '留待补证', same_output: true };
  const request = vi.fn(async () => ({ active: true, status: 'stopped', items: [], native_reviews: [{
    ...report, method_updates: [update], method_checks: { revision: { state: 'suspended', trial_days: 1, trials: [trial] } },
  }] }));
  try {
    await act(async () => root.render(<BotDiscovery request={request as never} />));
    expect(host.textContent).toContain('校正观察期');
    expect(host.textContent).toContain('后续复验 · 1 个观察日 · 已暂停沿用');
    expect(host.textContent).toContain('新旧方法计算结果相同。仍有遗漏');
    expect(host.textContent).toContain('留待补证');
  } finally {
    await act(async () => root.unmount());
  }
});

it('keeps the message anchor separate from going back to a previous decision', async () => {
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  const initial = { ...report, id: 'a', day: '2026-06-10', decisions: [{ id: 'original', subject: '样本',
    finding: '款项未收', invalidate: '到款', action: 'alert',
    links: [{ report_id: report.id, id: 'decision', day: report.day, relation: 'corrected_by' }] }] };
  const update = { ...report, decisions: [{ ...report.decisions[0],
    links: [{ report_id: initial.id, id: 'original', day: initial.day, relation: 'corrects' }] }] };
  const request = vi.fn(async () => ({ active: true, status: 'stopped', items: [], native_reviews: [update, initial] }));
  const click = async (text: string) => act(async () => [...host.querySelectorAll('button')].find(b => b.textContent === text)!.click());
  try {
    await act(async () => root.render(<BotDiscovery request={request as never} target={{ id: 'report', decision: 'decision' }} />));
    expect(document.activeElement!.id).toBe('bot-followup-decision');
    await click('查看被更正的判断 · 2026-06-10');
    expect(document.activeElement!.id).toBe('bot-followup-original');
    await click('查看更正 · 2026-06-11');
    expect(document.activeElement!.id).toBe('bot-followup-decision');
    expect(request).toHaveBeenCalledTimes(1);
  } finally {
    await act(async () => root.unmount());
    host.remove();
  }
});

it('locates a pending judgment after its sharing scope has changed without resuming work', async () => {
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  const request = vi.fn(async () => ({ active: true, status: 'stopped', items: [], native_reviews: [{
    ...report, decisions: [{ ...report.decisions[0], control: undefined, tracking_blocked: 'scope',
      owner_state: 'taken_over', pending_review: {
        since: '2026-07-02', last: '2026-07-03', observations: 2, reasons: ['announcement', 'date'],
      } }],
  }] }));
  try {
    await act(async () => root.render(<BotDiscovery request={request as never} />));
    const index = host.querySelector<HTMLDetailsElement>('details[aria-label="复查进度"]')!;
    index.open = true;
    expect(index.textContent).toContain('已接管');
    expect(index.textContent).toContain('授权范围已变化');
    expect(index.textContent).toContain('公告变化、到达复查日期');
    await act(async () => index.querySelector('button')!.click());
    expect(document.activeElement!.id).toBe('bot-followup-decision');
    expect(document.activeElement!.textContent).toContain('2026-07-02 已触发复查');
    expect(request).toHaveBeenCalledTimes(1);
  } finally {
    await act(async () => root.unmount());
    host.remove();
  }
});
