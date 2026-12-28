// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { TaskMessages, type Notice } from './TaskMessages';
import { researchTarget } from '../../shared/research-notice';

it('opens the original report and the exact decision for every item in a Bot brief', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const dialog = HTMLDialogElement.prototype;
  const modal = dialog.showModal, close = dialog.close;
  dialog.showModal = vi.fn();
  dialog.close = vi.fn();
  const element = document.createElement('div');
  document.body.append(element);
  const root = createRoot(element);
  const bot = 'a'.repeat(32), report = 'e'.repeat(64);
  const notices: Notice[] = [{
    bot_id: bot, title: '研究简报', message: '销售变化 · 未经核验\n投入变化 · 未经核验', severity: 'info',
    bot_research: ['b', 'c'].map((key, i) => ({
      id: key.repeat(64), subject: '同一公司', report_id: report, hypothesis: ['销售', '投入'][i],
    })),
  }];
  try {
    await act(async () => root.render(createElement(TaskMessages, { notices, notificationClick: null })));
    await act(async () => element.querySelector<HTMLButtonElement>('.task-card-open')!.click());
    const links = [...element.querySelectorAll<HTMLAnchorElement>('.notice-bot-link')];
    expect(element.querySelector('dialog .notice-research-brief')?.textContent).toBe(notices[0].message);
    expect(links.map(a => a.textContent)).toEqual(['查看依据 · 同一公司 · 销售', '查看依据 · 同一公司 · 投入']);
    for (const [i, link] of links.entries()) {
      const params = new URL(link.href).searchParams;
      expect(params.get('bot')).toBe(bot);
      expect(researchTarget(params)).toEqual({ id: report, decision: ['b', 'c'][i].repeat(64) });
    }
    expect(element.querySelector('dialog')?.textContent).toContain('未经核验');
  } finally {
    await act(async () => root.unmount());
    dialog.showModal = modal;
    dialog.close = close;
    element.remove();
    vi.unstubAllGlobals();
  }
});

it.each([
  ['failed', 'warning', '执行失败', 'error'],
  ['timed_out', 'warning', '任务超时', 'error'],
  ['degraded', 'warning', '部分完成', 'warning'],
  ['completed', 'info', '任务结果', ''],
  [null, 'warning', '提醒', 'warning'],
  [null, 'critical', '提醒', 'warning'],
  [null, 'info', '任务结果', ''],
  [null, 'error', '执行失败', 'error'],
])('renders task status %s and severity %s without treating ordinary warnings as failures', async (task_status, severity, label, tone) => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const element = document.createElement('div'); document.body.append(element);
  const root = createRoot(element);
  const notice: Notice = { title: '任务记录', message: '原始内容', severity: severity!, task_status };
  try {
    await act(async () => root.render(createElement(TaskMessages, { notices: [notice], notificationClick: null })));
    expect(element.querySelector('.result-badge')?.textContent).toBe(label);
    expect(element.querySelector('.task-card')?.classList.contains('task-error')).toBe(tone === 'error');
    expect(element.querySelector('.task-card')?.classList.contains('task-warning')).toBe(tone === 'warning');
    expect(element.textContent).toContain('原始内容');
  } finally { await act(async () => root.unmount()); element.remove(); vi.unstubAllGlobals(); }
});
