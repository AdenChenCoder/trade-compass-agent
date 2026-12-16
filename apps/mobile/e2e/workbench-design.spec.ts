import { test, expect, type Page } from '@playwright/test';

test('workbench themes, narrow navigation and failed route loads preserve user work', async ({ page, context }, testInfo) => {
  test.setTimeout(120000);
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.setViewportSize({ width: 1360, height: 920 });
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  const writes: string[] = [];
  page.on('request', request => { if (request.method() === 'POST') writes.push(new URL(request.url()).pathname); });
  await page.goto('/agent');
  await page.getByRole('button', { name: /看市场/ }).click();
  await expect(page.getByRole('textbox', { name: '消息', exact: true })).toHaveValue('今天大盘资金情况');
  await expect(page.locator('.welcome-prompts')).toHaveCount(0);
  await page.getByRole('textbox', { name: '消息', exact: true }).fill('这段草稿和附件先保留，不要发送。');
  await page.locator('input[type=file]').setInputFiles({ name: 'research.txt', mimeType: 'text/plain', buffer: Buffer.from('尚未发送的研究附件') });
  await expect(page.getByRole('button', { name: '移除附件 research.txt', exact: true })).toBeVisible();
  const settings = await context.newPage();
  await settings.emulateMedia({ reducedMotion: 'reduce' });
  await settings.goto('/settings');
  for (const [theme, label] of [['ember', '朱砂橙'], ['glacier', '冰川青'], ['berry', '莓果红']]) {
    await settings.getByRole('radio', { name: new RegExp(label) }).check();
    await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
    await expect(page.getByRole('textbox', { name: '消息', exact: true })).toHaveValue('这段草稿和附件先保留，不要发送。');
    await expect(page.getByRole('button', { name: '移除附件 research.txt', exact: true })).toBeVisible();
    await settings.screenshot({ path: testInfo.outputPath(`${theme}-settings.png`), animations: 'disabled' });
  }
  // A stale lazy chunk must leave the active conversation mounted, without a reload.
  await page.route('**/assets/SkillsPage-*.js', route => route.abort());
  await page.getByRole('link', { name: '技能', exact: true }).click();
  await expect(page.getByText('页面暂时无法打开', { exact: true })).toBeVisible();
  await expect(page).toHaveURL(/\/agent$/);
  await expect(page.getByRole('textbox', { name: '消息', exact: true })).toHaveValue('这段草稿和附件先保留，不要发送。');
  await expect(page.getByRole('button', { name: '移除附件 research.txt', exact: true })).toBeVisible();
  expect(writes.filter(path => path.endsWith('/turn'))).toEqual([]);

  const inspection = await context.newPage();
  await inspection.emulateMedia({ reducedMotion: 'reduce' });
  inspection.on('pageerror', error => errors.push(error.message));
  const routes = ['agent', 'portfolio', 'research', 'memory', 'rules', 'skills', 'jobs', 'audit', 'settings'];
  for (const width of [1360, 390, 320]) {
    await inspection.setViewportSize({ width, height: width === 320 ? 568 : 920 });
    for (const route of routes) {
      await inspection.goto(`/${route}`);
      await expect(inspection.locator('main#workspace')).toBeVisible();
      await expect(inspection.locator('.workspace-recovery')).toHaveCount(0);
      await expect(inspection.locator('main#workspace').locator('h1').first()).toBeVisible();
      expect(await inspection.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);
      if (route === 'research') {
        await expect(inspection.getByRole('form', { name: '策略假设' })).toBeVisible();
        await expect(inspection.getByRole('form', { name: '运行回测' })).toBeVisible();
      }
      if (['jobs', 'skills', 'agent'].includes(route)) await inspection.screenshot({ path: testInfo.outputPath(`${route}-${width}.png`), animations: 'disabled' });
    }
    if (width < 768) {
      await inspection.getByRole('button', { name: '展开导航' }).click();
      for (const route of routes) await expect(inspection.locator(`nav a[href="/${route}"]`)).toBeVisible();
      await inspection.getByRole('link', { name: '定时任务', exact: true }).click();
      await expect(inspection.getByRole('button', { name: '展开导航' })).toHaveAttribute('aria-expanded', 'false');
      await inspection.getByRole('tab', { name: '日程设置' }).click();
      await inspection.getByLabel('晨间计划', { exact: true }).fill('09:21');
      await inspection.getByRole('tab', { name: '任务', exact: true }).click();
      await inspection.getByRole('tab', { name: '日程设置' }).click();
      await expect(inspection.getByLabel('晨间计划', { exact: true })).toHaveValue('09:21');
    }
  }
  expect(errors.filter(message => !message.includes('Failed to fetch dynamically imported module'))).toEqual([]);
  await settings.close(); await inspection.close();
});

test('Bot work pane resizes without covering the conversation or its draft', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.setViewportSize({ width: 1360, height: 860 });
  await page.goto('/bots');

  const input = page.getByRole('textbox', { name: '给 Bot 发消息' });
  const send = page.getByRole('button', { name: '发送', exact: true });
  const panel = page.getByRole('dialog', { name: 'Bot 工作与设置' });
  const divider = page.getByRole('separator', { name: '调整工作与设置面板宽度' });
  const draft = '这个草稿在调整分屏后也应保留';
  await input.fill(draft);
  await page.getByRole('button', { name: 'Bot 工作与设置', exact: true }).click();
  await expect(divider).toHaveAttribute('aria-valuenow', '42');

  const handle = (await divider.boundingBox())!;
  await page.mouse.move(handle.x + handle.width / 2, handle.y + handle.height / 2);
  await page.mouse.down();
  await page.mouse.move(handle.x - 100, handle.y + handle.height / 2, { steps: 6 });
  await page.mouse.up();
  await expect(divider).not.toHaveAttribute('aria-valuenow', '42');
  await divider.focus();
  await divider.press('End');
  await expect(divider).toHaveAttribute('aria-valuenow', '58');
  await input.click();
  await send.click({ trial: true });
  await divider.press('Home');
  await expect(divider).toHaveAttribute('aria-valuenow', '36');

  for (const width of [960, 767, 689, 390]) {
    await page.setViewportSize({ width, height: 700 });
    await panel.getByRole('tab', { name: '成果', exact: true }).click();
    await expect(panel.getByRole('tab', { name: '成果', exact: true })).toHaveAttribute('aria-selected', 'true');
    await input.click();
    await expect(input).toHaveValue(draft);
    await send.click({ trial: true });

    const pane = (await panel.boundingBox())!;
    const composer = (await input.locator('xpath=ancestor::form').boundingBox())!;
    expect(composer.x + composer.width <= pane.x || pane.y + pane.height <= composer.y).toBe(true);
    await panel.getByRole('tab', { name: '工作', exact: true }).click();
  }

  await expect(divider).toBeHidden();
  await panel.getByRole('button', { name: '关闭', exact: true }).click();
  await page.reload();
  await expect(input).toHaveValue(draft);
});

async function mockObservations(page: Page) {
  await page.route('**/api/bots/*/why?event=*', route => {
    const event = new URL(route.request().url()).searchParams.get('event');
    return route.fulfill({ json: { records: [{
      event_id: event, observed_at: '2026-11-10T09:00:00+08:00', outcome: 'observation_gap',
      evidence: { objective: '观察目标 ' + event, condition: { kind: 'holding_announcements' } },
    }] } });
  });
}

test('Bot observation search fields align side by side and wrap within the pane', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.setViewportSize({ width: 1360, height: 880 });
  await mockObservations(page);
  await page.goto('/bots?observation=' + 'a'.repeat(32));
  const panel = page.getByRole('dialog', { name: 'Bot 工作与设置' });
  await panel.getByRole('button', { name: '查看事件去向' }).click();
  const dimension = panel.getByLabel('检索维度');
  const fields = panel.locator('.bot-why-fields');
  const id = '9da1cbce44d2408c9474ccc20aff0026';
  for (const [kind, label] of [['date', '日期'], ['event', '事件编号'], ['work', '工作编号']]) {
    await dimension.selectOption(kind);
    const first = (await dimension.boundingBox())!;
    const second = (await fields.getByLabel(label, { exact: true }).boundingBox())!;
    expect(second.x).toBeGreaterThan(first.x);
    expect(second.y).toBeCloseTo(first.y, 0);
    expect(second.height).toBeCloseTo(first.height, 0);
  }
  await fields.getByLabel('工作编号', { exact: true }).fill(id);
  await page.setViewportSize({ width: 320, height: 760 });
  const first = (await dimension.boundingBox())!;
  const field = fields.getByLabel('工作编号', { exact: true });
  const second = (await field.boundingBox())!;
  expect(second.x).toBeCloseTo(first.x, 0);
  expect(second.y).toBeGreaterThan(first.y + first.height);
  expect(await fields.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  await expect(field).toHaveValue(id);
});

test('observation links update an open Bot without replacing its draft', async ({ page }) => {
  await mockObservations(page);
  await page.goto('/bots');
  const input = page.getByRole('textbox', { name: '给 Bot 发消息' });
  await input.fill('保留正在编辑的草稿');
  for (const id of ['a'.repeat(32), 'b'.repeat(32)]) {
    await page.evaluate(eventId => {
      const url = new URL(location.href);
      url.searchParams.set('observation', eventId);
      history.pushState({}, '', url);
      dispatchEvent(new PopStateEvent('popstate'));
    }, id);
    await expect(page.getByText('观察目标 ' + id, { exact: true })).toBeVisible();
    await expect(input).toHaveValue('保留正在编辑的草稿');
  }
  await page.goBack();
  await expect(page.getByText('观察目标 ' + 'a'.repeat(32), { exact: true })).toBeVisible();
  await expect(input).toHaveValue('保留正在编辑的草稿');
});

test('research task receipts open the requested record and distinguish missing and empty', async ({ page }) => {
  const id = '19477001-aaa1-41fb-990a-41a52aa19768';
  const task = {
    id, title: '观察行业需求', status: 'active', deadline_passed: false,
    spec: { symbols: ['SZ000001'], hypotheses: [{ id: 'a', statement: '核对需求变化', evidence_requirements: ['月度报告'] }],
      schedule: { time: '13:00', timezone: 'Asia/Shanghai' }, ends_at: '2030-01-01T00:00:00Z' },
    execution: { state: 'scheduler_stopped', checks_used: 0 },
  };
  await page.goto('/research-tasks');
  await expect(page.getByText('暂无研究任务')).toBeVisible();
  await page.goto('/research-tasks?task=' + id);
  await expect(page.getByText('没有找到这项研究任务。')).toBeVisible();
  const tasks = Array.from({ length: 50 }, (_, i) => ({
    ...task, id: id.slice(0, -2) + String(i).padStart(2, '0'), title: '观察任务 ' + i,
  }));
  await page.route('**/api/research/tasks?after=0', route => route.fulfill({ json: { tasks, next_cursor: 50 } }));
  await page.route('**/api/research/tasks?after=50', route => route.fulfill({ json: { tasks: [task], next_cursor: null } }));
  await page.route('**/api/research/tasks/' + id, route => route.fulfill({ json: task }));
  await page.route('**/api/research/tasks/' + id, route => route.fulfill({
    status: 503, json: { detail: '读取失败' },
  }), { times: 1 });
  await page.reload();
  await expect(page.getByText('无法读取研究任务')).toBeVisible();
  await page.getByRole('button', { name: '重试', exact: true }).click();
  await expect(page.getByText('核对需求变化')).toBeVisible();
  await expect(page.getByText('自动检查未运行')).toBeVisible();
  await page.setViewportSize({ width: 390, height: 690 });
  await page.getByRole('link', { name: '全部任务' }).click();
  await page.getByRole('button', { name: '加载更多' }).click();
  await page.getByRole('link', { name: /观察行业需求/ }).click();
  await expect(page.getByText('月度报告')).toBeVisible();
  await expect(page).toHaveURL('/research-tasks?task=' + id);
});

test('Bot retry window expires without claiming success', async ({ page }) => {
  const deadline = new Date(Date.now() + 4000).toISOString();
  await page.route('**/api/bots/*', async route => {
    const response = await route.fetch();
    const snapshot = await response.json();
    await route.fulfill({ response, json: { ...snapshot, execution: { ...snapshot.execution, retry_after: deadline } } });
  });
  await page.goto('/bots');
  const notice = page.getByText(/最早可在/);
  await expect(notice).toBeVisible();
  await expect(notice.locator('time')).toHaveAttribute('datetime', deadline);
  await expect(notice).toHaveCount(0, { timeout: 6000 });
});

test('same-text research notices open their own checks and never substitute the latest result', async ({ page }) => {
  const task = 'a6b7fc51-a971-4554-999a-951fb1d818af';
  const first = '53706c92-e878-41d9-b681-b31dfaf390a1';
  const next = '53706c92-e878-41d9-b681-b31dfaf390a2';
  const url = (run: string) => '/research-tasks?task=' + task + '&check=' + run;
  await page.route('**/api/notifications', route => route.fulfill({ json: [first, next].map(run => ({
    title: '行业需求变化', message: '核对报告', research_task_id: task, research_check_id: run,
  })) }));
  await page.route('**/api/research/tasks/' + task + '/checks/*', route => {
    const run = route.request().url().split('/').pop();
    return route.fulfill({ json: {
      task_id: task, run_id: run, status: run === first ? 'degraded' : 'failed',
      created_at: '2026-11-20T10:00:00Z', hypotheses: [],
      result: run === first ? { summary: '尚无可比数据', assessments: [], gaps: ['缺少上期数据'] } : null,
    } });
  });
  await page.goto('/research-tasks');
  const notices = page.getByRole('link', { name: /行业需求变化/ });
  await expect(notices).toHaveCount(2);
  await notices.last().click();
  await expect(page).toHaveURL(url(first));
  await page.reload();
  await expect(page.getByText('缺少上期数据')).toBeVisible();
  await page.getByRole('link', { name: '全部任务' }).click();
  await notices.first().click();
  await expect(page).toHaveURL(url(next));
  await expect(page.getByText('检查失败')).toBeVisible();
  await expect(page.getByText('尚无可比数据')).toHaveCount(0);
  await page.goto('/research-tasks?check=' + next);
  await expect(page.getByText('检查链接无效。')).toBeVisible();
});
