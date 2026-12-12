import { test, expect, chromium, type Worker } from '@playwright/test';

async function clickTaskNotification(worker: Worker, id: string, existingWindow: boolean) {
  return worker.evaluate(async ({ id, existingWindow }) => {
    const sw = self as any;
    const notification = (await sw.registration.getNotifications()).find((n: Notification) => n.tag === id);
    if (!notification) throw new Error('Task notification was not displayed');
    const originalMatch = sw.clients.matchAll;
    const originalOpen = sw.clients.openWindow;
    let opened: string | null = null;
    const work: Promise<unknown>[] = [];
    // Execute the registered notificationclick handler, using real displayed notifications,
    // worker storage and postMessage. Only OS window activation is simulated.
    sw.clients.matchAll = async (options: unknown) => existingWindow
      ? (await originalMatch.call(sw.clients, options)).map((client: any) => ({
          url: client.url, focused: true, visibilityState: 'visible',
          postMessage: client.postMessage.bind(client), focus: async () => client,
        })) : [];
    sw.clients.openWindow = async (url: string) => { opened = url; return null; };
    try {
      const event = new Event('notificationclick');
      Object.defineProperty(event, 'notification', { value: notification });
      Object.defineProperty(event, 'waitUntil', { value: (promise: Promise<unknown>) => work.push(promise) });
      sw.dispatchEvent(event);
      await Promise.all(work);
      return opened;
    } finally { sw.clients.matchAll = originalMatch; sw.clients.openWindow = originalOpen; }
  }, { id, existingWindow });
}

test('browser pairs over HTTPS, shares history, receives a test push, survives offline and is revoked', async ({ page }, testInfo) => {
  const fixture = await (await page.request.get('/test/pwa')).json();
  // Narrow test-only trust override, without modifying the machine trust store.
  // This is not evidence that an iPhone trusts a production certificate.
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    args: [`--ignore-certificate-errors-spki-list=${fixture.spki}`] });
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, permissions: ['notifications'] });
  try {
    // Only vendor subscription creation is simulated. All pairing/API requests use real browser fetch.
    await context.addInitScript(subscription => {
      // A real browser subscription survives reloads; persist the synthetic
      // subscription too, so UI permission checks exercise the same lifecycle.
      const wrap = (options: any) => ({ ...subscription, options, toJSON: () => subscription,
        unsubscribe: async () => { localStorage.removeItem('test.push.key'); return true; } });
      PushManager.prototype.subscribe = async function(options: any) {
        localStorage.setItem('test.push.key', JSON.stringify(Array.from(new Uint8Array(options.applicationServerKey))));
        return wrap(options);
      };
      PushManager.prototype.getSubscription = async () => {
        const stored = localStorage.getItem('test.push.key');
        return stored ? wrap({ applicationServerKey: new Uint8Array(JSON.parse(stored)).buffer }) : null;
      };
    }, fixture.subscription);
    await page.goto('/settings');
    await page.getByRole('tab', { name: '手机连接', exact: true }).click();
    await page.getByText('连接遇到问题？', { exact: true }).click();
    const mobileLink = page.getByRole('link', { name: '打开移动端入口' });
    await expect(mobileLink).toHaveAttribute('href', 'https://localhost:19746/mobile/');
    const mobileURL = await mobileLink.getAttribute('href');
    await expect(page.getByRole('button', { name: '生成直连信息', exact: true })).not.toBeVisible();
    await page.getByRole('button', { name: '生成配对二维码', exact: true }).click();
    await expect(page.getByAltText('用手机相机扫描，打开交易罗盘并申请配对')).toBeVisible();
    let clipboard = '';
    await page.exposeFunction('captureClipboard', (text: string) => { clipboard = text; });
    await page.evaluate(() => Object.defineProperty(navigator, 'clipboard', { value: { writeText: (text: string) => (window as any).captureClipboard(text) } }));
    await page.getByRole('button', { name: '复制配对链接', exact: true }).click();
    await expect.poll(() => clipboard.length).toBeGreaterThan(100);
    await page.getByText('连接遇到问题？', { exact: true }).click();
    await page.screenshot({ path: testInfo.outputPath('desktop-qr.png'), fullPage: true, animations: 'disabled' });
    const phone = await context.newPage();
    const cdp = await context.newCDPSession(phone);
    let registrationId = '';
    cdp.on('ServiceWorker.workerRegistrationUpdated', (event: any) => {
      for (const registration of event.registrations) if (registration.scopeURL === `${mobileURL}`) registrationId = registration.registrationId;
    });
    await cdp.send('ServiceWorker.enable');
    await phone.goto(clipboard);
    await expect(phone.getByRole('button', { name: '生成手机返回信息' })).toHaveCount(0);
    await expect.poll(() => new URL(phone.url()).hash).toBe('');
    await expect.poll(() => phone.evaluate(() => !!navigator.serviceWorker.controller)).toBe(true);
    await expect.poll(() => registrationId).not.toBe('');
    await expect(phone.getByLabel('手机名称')).toHaveValue('我的手机');
    await phone.screenshot({ path: testInfo.outputPath('phone-connect.png'), fullPage: true, animations: 'disabled' });
    await phone.getByRole('button', { name: '连接这台电脑', exact: true }).click();
    const desktopCode = page.getByLabel('我的手机的配对码');
    await expect(desktopCode).toBeVisible();
    const code = (await desktopCode.textContent())!;
    await expect(phone.getByText(code, { exact: true })).toHaveCount(0);
    await expect(page.getByRole('button', { name: '数字一致，批准' })).toHaveCount(0);
    await page.screenshot({ path: testInfo.outputPath('desktop-code.png'), fullPage: true, animations: 'disabled' });
    await phone.screenshot({ path: testInfo.outputPath('phone-code.png'), fullPage: true, animations: 'disabled' });
    await phone.getByLabel('电脑上的六位配对码').fill(String((Number(code) + 1) % 1000000).padStart(6, '0'));
    await expect(phone.getByRole('alert')).toContainText('配对码不正确');
    await phone.reload();
    await expect(phone.getByLabel('电脑上的六位配对码')).toBeVisible();
    await phone.getByLabel('电脑上的六位配对码').fill(code);
    const botTab = phone.getByRole('button', { name: 'Bot', exact: true });
    const botComposer = phone.getByRole('textbox', { name: '给 Bot 发消息' });
    await expect(botTab).toHaveAttribute('aria-current', 'page');
    await expect(botComposer).toBeVisible();
    await botComposer.fill('配对后留在主 Bot 的草稿');
    await phone.reload();
    await expect(botTab).toHaveAttribute('aria-current', 'page');
    await expect(botComposer).toHaveValue('配对后留在主 Bot 的草稿');
    await phone.getByRole('button', { name: '对话', exact: true }).click();
    await expect(phone.getByRole('button', { name: /消费行业观察/ })).toBeVisible();
    await expect(desktopCode).toHaveCount(0);
    await page.screenshot({ path: testInfo.outputPath('desktop-paired.png'), fullPage: true, animations: 'disabled' });
    for (const width of [320, 390]) {
      await phone.setViewportSize({ width, height: 844 });
      expect(await phone.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    }
    await phone.screenshot({ path: testInfo.outputPath('phone-sessions.png'), fullPage: true, animations: 'disabled' });
    await phone.getByRole('button', { name: /消费行业观察/ }).click();
    // Navigation must leave the conversation and composer usable on small screens.
    for (const viewport of [{ width: 320, height: 568 }, { width: 390, height: 420 }, { width: 390, height: 844 }]) {
      await phone.setViewportSize(viewport);
      await phone.getByLabel('消息', { exact: true }).fill('通过 PWA 继续这个会话');
      await expect(phone.getByRole('button', { name: '发送', exact: true })).toBeInViewport();
      await expect(phone.getByLabel('消息', { exact: true })).toBeInViewport();
      await expect(phone.getByRole('button', { name: '手机连接', exact: true })).toBeInViewport();
      expect(await phone.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    }
    await phone.getByRole('button', { name: '发送', exact: true }).click();
    await expect(phone.getByText('已在电脑上的同一个会话收到：通过 PWA 继续这个会话')).toBeVisible();
    await phone.screenshot({ path: testInfo.outputPath('phone-chat.png'), fullPage: true, animations: 'disabled' });
    expect(await phone.evaluate(() => document.cookie)).not.toContain('__Host-compass-device');
    const cookie = (await context.cookies()).find(cookie => cookie.name === '__Host-compass-device')!;
    expect(cookie.httpOnly && cookie.secure && cookie.sameSite === 'Strict').toBe(true);
    expect(await phone.evaluate(() => JSON.stringify(localStorage))).not.toContain(cookie.value);
    await phone.getByRole('button', { name: '手机连接', exact: true }).click();
    const connectionChecks = await phone.evaluate(() => performance.getEntriesByType('resource').filter(entry => entry.name.includes('/pairing/status')).length);
    await phone.getByRole('button', { name: '刷新连接状态', exact: true }).click();
    await expect.poll(() => phone.evaluate(() => performance.getEntriesByType('resource').filter(entry => entry.name.includes('/pairing/status')).length)).toBeGreaterThan(connectionChecks);
    await expect(phone.getByText(/^已刷新 ·/)).toBeVisible();
    const connectionCard = phone.getByRole('region', { name: '电脑连接状态' });
    await connectionCard.getByText('连接管理', { exact: true }).click();
    await expect(connectionCard.getByRole('button', { name: '移除连接' })).toBeVisible();
    await expect(connectionCard.getByText('移除连接后，需要重新扫码。电脑中的对话会保留。')).toBeVisible();
    await connectionCard.getByText('连接管理', { exact: true }).click();
    await expect(phone.getByText('通知未收到？')).toHaveCount(0);
    await phone.getByRole('switch', { name: '手机通知', exact: true }).click();
    await expect(phone.getByRole('switch', { name: '手机通知', exact: true })).toBeChecked();
    await expect(phone.getByText('通知已开启')).toBeVisible();
    await page.getByText('通知检查', { exact: true }).click();
    await page.getByRole('button', { name: '发送测试通知' }).click();
    await expect(page.getByText('已发送，等待手机接收')).toBeVisible();
    const sent = await (await page.request.get('/test/pwa')).json();
    expect(sent.payloads).toHaveLength(1);
    await cdp.send('ServiceWorker.deliverPushMessage', { origin: 'https://localhost:19746', registrationId, data: JSON.stringify(sent.payloads[0]) });
    await expect(page.getByText('手机已接收')).toBeVisible();
    await expect.poll(() => phone.evaluate(async () => (await (await navigator.serviceWorker.ready).getNotifications()).length)).toBe(1);
    const cacheURLs = await phone.evaluate(async () => (await Promise.all((await caches.keys()).map(async name => (await (await caches.open(name)).keys()).map(request => request.url)))).flat());
    expect(cacheURLs.some(url => url.includes('/mobile/v1/'))).toBe(false);
    await phone.screenshot({ path: testInfo.outputPath('pwa-notifications.png'), fullPage: true, animations: 'disabled' });
    await context.setOffline(true);
    await phone.reload();
    await expect(phone.getByText('Bot 对话暂不可用')).toBeVisible();
    await phone.getByRole('button', { name: '对话', exact: true }).click();
    await phone.getByRole('button', { name: /消费行业观察/ }).click();
    await expect(phone.getByText('已在电脑上的同一个会话收到：通过 PWA 继续这个会话')).toBeVisible();
    await expect(phone.getByRole('button', { name: '发送', exact: true })).toBeDisabled();
    await context.setOffline(false);
    await phone.reload();
    await expect(botTab).toHaveAttribute('aria-current', 'page');
    await phone.getByRole('button', { name: '对话', exact: true }).click();
    await expect(phone.getByRole('button', { name: /消费行业观察/ })).toBeVisible();
    await expect(page.getByRole('button', { name: '数字一致，批准' })).toHaveCount(0);
    await phone.getByRole('button', { name: /消费行业观察/ }).click();
    await expect(phone.getByText('已在电脑上的同一个会话收到：通过 PWA 继续这个会话')).toBeVisible();
    await phone.getByRole('button', { name: '手机连接', exact: true }).click();
    await expect(phone.getByRole('switch', { name: '接收任务提醒' })).not.toBeChecked();
    // Existing test subscriptions stay test-only. A fresh task appears in the queue only after opt-in.
    await page.request.post('/test/task');
    await phone.getByRole('switch', { name: '接收任务提醒' }).check();
    await expect(page.getByText('已配对 · 任务提醒已开启', { exact: true })).toBeVisible();
    // Changing browser permission must update effective notification status
    // without silently changing the saved task preference.
    await context.clearPermissions();
    await phone.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    await expect(phone.getByRole('switch', { name: '手机通知', exact: true })).not.toBeChecked();
    await expect(phone.getByText('提醒偏好已保留，开启手机通知后生效')).toBeVisible();
    await expect(page.getByText('已配对 · 任务提醒已开启', { exact: true })).toBeVisible();
    await context.grantPermissions(['notifications']);
    await phone.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    await expect(phone.getByRole('switch', { name: '手机通知', exact: true })).toBeChecked();
    await expect(phone.getByRole('switch', { name: '接收任务提醒' })).toBeEnabled();
    await page.request.post('/test/task');
    await expect.poll(async () => (await (await page.request.get('/test/pwa')).json()).payloads.length).toBe(2);
    const taskPush = (await (await page.request.get('/test/pwa')).json()).payloads[1];
    expect(taskPush.kind).toBe('task');
    expect(JSON.stringify(taskPush)).not.toContain('手机页面资源检查完成');
    await cdp.send('ServiceWorker.deliverPushMessage', { origin: 'https://localhost:19746', registrationId, data: JSON.stringify(taskPush) });
    await expect.poll(() => phone.evaluate(async () => (await (await navigator.serviceWorker.ready).getNotifications()).some(n => n.data.kind === 'task'))).toBe(true);
    expect(await phone.evaluate(async () => (await (await navigator.serviceWorker.ready).getNotifications()).some(n => n.title === '交易罗盘任务消息' && n.data.kind === 'task'))).toBe(true);
    const worker = context.serviceWorkers().find(w => w.url().startsWith(mobileURL!))!;
    await phone.getByRole('button', { name: '对话', exact: true }).click();
    await phone.getByLabel('消息', { exact: true }).fill('收到通知时保留这份未发送草稿');
    await phone.getByRole('button', { name: '任务消息', exact: true }).click();
    await phone.getByRole('button', { name: '查看任务详情：收盘复盘已完成', exact: true }).click();
    await expect(phone.getByRole('dialog')).toBeVisible();
    expect(await clickTaskNotification(worker, taskPush.id, true)).toBeNull();
    await expect(phone.getByRole('dialog')).toHaveCount(0);
    await expect(phone.getByText('任务推送验证：手机页面资源检查完成。')).toHaveCount(2);
    await phone.getByRole('button', { name: '对话', exact: true }).click();
    await expect(phone.getByLabel('消息', { exact: true })).toHaveValue('收到通知时保留这份未发送草稿');
    await phone.getByRole('button', { name: '任务消息', exact: true }).click();
    await expect(phone.getByText('任务推送验证：手机页面资源检查完成。')).toHaveCount(2);
    await phone.screenshot({ path: testInfo.outputPath('phone-alerts.png'), fullPage: true, animations: 'disabled' });
    await phone.getByRole('button', { name: '手机连接', exact: true }).click();
    await expect(phone.getByRole('switch', { name: '接收任务提醒' })).toBeChecked();
    await phone.screenshot({ path: testInfo.outputPath('phone-settings.png'), fullPage: true, animations: 'disabled' });
    await phone.setViewportSize({ width: 320, height: 568 });
    expect(await phone.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await phone.getByRole('button', { name: '对话', exact: true }).click();
    await expect(phone.getByLabel('消息', { exact: true })).toHaveValue('收到通知时保留这份未发送草稿');
    await phone.setViewportSize({ width: 390, height: 844 });
    // Cold launch: simulate the OS opening only the application's home URL, losing ?view=notices.
    await page.request.post('/test/task');
    await expect.poll(async () => (await (await page.request.get('/test/pwa')).json()).payloads.length).toBe(3);
    const nextPush = (await (await page.request.get('/test/pwa')).json()).payloads[2];
    await cdp.send('ServiceWorker.deliverPushMessage', { origin: 'https://localhost:19746', registrationId, data: JSON.stringify(nextPush) });
    await expect.poll(() => phone.evaluate(async id => (await (await navigator.serviceWorker.ready).getNotifications()).some(n => n.tag === id), nextPush.id)).toBe(true);
    await phone.close();
    expect(await clickTaskNotification(worker, nextPush.id, false)).toBe(`${mobileURL}?view=notices`);
    const reopened = await context.newPage();
    await reopened.goto(mobileURL!);
    await expect(reopened.getByText('任务推送验证：手机页面资源检查完成。')).toHaveCount(3);
    await reopened.reload();
    await expect(reopened.getByRole('button', { name: 'Bot', exact: true })).toHaveAttribute('aria-current', 'page');
    // Bot notifications carry only a delivery ID. A paired browser resolves the
    // card from the host after resuming, and its current draft stays mounted.
    await expect(reopened.getByRole('heading', { name: '罗盘幕僚' })).toBeVisible();
    await expect(reopened.getByRole('button', { name: /项待你决定/ })).toHaveCount(0);
    await reopened.getByRole('textbox', { name: '给 Bot 发消息' }).fill('未发送的幕僚草稿');
    await reopened.getByRole('button', { name: '工作与设置', exact: true }).click();
    await expect(reopened.getByRole('dialog', { name: '工作与设置' })).toBeVisible();
    const target = await (await page.request.post('/test/bot-attention')).json();
    await expect.poll(async () => (await (await page.request.get('/test/pwa')).json()).payloads.length).toBe(4);
    const botPush = (await (await page.request.get('/test/pwa')).json()).payloads[3];
    expect(botPush.kind).toBe('bot_attention');
    expect(JSON.stringify(botPush)).not.toContain(target.attention_id);
    expect(JSON.stringify(botPush)).not.toContain('观察窗口');
    const reopenedCDP = await context.newCDPSession(reopened);
    await reopenedCDP.send('ServiceWorker.enable');
    await reopenedCDP.send('ServiceWorker.deliverPushMessage', { origin: 'https://localhost:19746', registrationId, data: JSON.stringify(botPush) });
    await expect.poll(() => reopened.evaluate(async id => (await (await navigator.serviceWorker.ready).getNotifications()).some(n => n.tag === id), botPush.id)).toBe(true);
    await expect(reopened.getByRole('dialog', { name: '工作与设置' })).toBeVisible();
    await context.setOffline(true);
    await expect(reopened.getByRole('status', { name: '等待连接' })).toBeVisible();
    expect(await clickTaskNotification(worker, botPush.id, true)).toBeNull();
    await reopened.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve(null)))));
    await context.setOffline(false);
    const attention = reopened.getByRole('region', { name: '确认观察窗口' });
    await expect(reopened.getByRole('dialog', { name: '工作与设置' })).toHaveCount(0);
    await expect(attention).toBeFocused();
    await expect(reopened.getByRole('textbox', { name: '给 Bot 发消息' })).toHaveValue('未发送的幕僚草稿');
    await reopened.screenshot({ path: testInfo.outputPath('phone-bot-attention.png'), fullPage: true, animations: 'disabled' });
    // Simulate the OS opening only the home URL when the same delivery is displayed again.
    await reopenedCDP.send('ServiceWorker.deliverPushMessage', { origin: 'https://localhost:19746', registrationId, data: JSON.stringify(botPush) });
    await expect.poll(() => reopened.evaluate(async id => (await (await navigator.serviceWorker.ready).getNotifications()).some(n => n.tag === id), botPush.id)).toBe(true);
    await reopened.close();
    expect(await clickTaskNotification(worker, botPush.id, false)).toBe(mobileURL);
    const cold = await context.newPage();
    await cold.goto(mobileURL!);
    const coldAttention = cold.getByRole('region', { name: '确认观察窗口' });
    await expect(coldAttention).toBeFocused();
    await expect(cold.getByRole('textbox', { name: '给 Bot 发消息' })).toHaveValue('未发送的幕僚草稿');
    await expect.poll(() => cold.evaluate(async () => {
      const registration = await navigator.serviceWorker.ready;
      return new Promise(resolve => {
        const channel = new MessageChannel();
        channel.port1.onmessage = event => { channel.port1.close(); resolve(event.data); };
        registration.active!.postMessage({ type: 'compass-navigation-get' }, [channel.port2]);
      });
    })).toBeNull();
    await cold.reload();
    await expect(cold.getByRole('button', { name: 'Bot', exact: true })).toHaveAttribute('aria-current', 'page');
    await expect(cold.getByRole('textbox', { name: '给 Bot 发消息' })).toHaveValue('未发送的幕僚草稿');
    await coldAttention.getByRole('button', { name: '采用 20 日' }).click();
    await coldAttention.getByRole('button', { name: '回复并继续' }).click();
    await expect(coldAttention.getByText('已处理')).toBeVisible();
    await expect(cold.getByRole('button', { name: /项待你决定/ })).toHaveCount(0);
    await page.getByRole('button', { name: '移除', exact: true }).click();
    await page.getByRole('button', { name: '确认移除', exact: true }).click();
    await expect(cold.getByRole('alert')).toContainText('连接已失效');
  } finally { await context.close(); await browser.close(); }
});

test('untrusted test certificate is rejected without the test-only trust override', async ({ page }) => {
  await expect(page.goto('https://localhost:19746/phone/')).rejects.toThrow(/ERR_CERT/);
});

test('desktop opens the primary Bot and keeps approval in the conversation', async ({ page }, testInfo) => {
  await page.goto('/bots');
  await expect(page.getByRole('heading', { name: '罗盘幕僚', exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: /项待你决定/ })).toHaveCount(0);
  const draft = page.getByRole('textbox', { name: '给 Bot 发消息' });
  await draft.fill('未发送的桌面草稿');
  await page.getByRole('button', { name: 'Bot 工作与设置', exact: true }).click();
  await expect(page.getByRole('dialog', { name: 'Bot 工作与设置' })).toBeVisible();
  await page.getByRole('dialog', { name: 'Bot 工作与设置' }).getByRole('button', { name: '关闭', exact: true }).click();
  await expect(draft).toHaveValue('未发送的桌面草稿');

  const response = await page.request.post('/test/bot-attention?kind=responsibility');
  expect(response.ok()).toBe(true);
  await page.getByRole('button', { name: /1 项待你决定/ }).click();
  const { attention_id: id } = await response.json();
  const card = page.locator(`#bot-attention-${id}`);
  await expect(card).toBeFocused();
  await page.screenshot({ path: testInfo.outputPath('desktop-bot-attention.png'), animations: 'disabled' });
  await card.getByRole('button', { name: '同意', exact: true }).click();
  await expect(card.getByText('已处理')).toBeVisible();
  await page.getByRole('button', { name: 'Bot 工作与设置', exact: true }).click();
  const workspace = page.getByRole('dialog', { name: 'Bot 工作与设置' });
  await expect(workspace.getByRole('tab')).toHaveText(['工作', '成果', '设置']);
  await workspace.getByRole('button', { name: '查看观察记录', exact: true }).click();
  await expect(workspace.getByText('这段时间还没有观察记录。')).toBeVisible();
  await workspace.getByRole('button', { name: '关闭', exact: true }).click();
  await expect(card.getByText('已处理')).toBeVisible();
  await expect(draft).toHaveValue('未发送的桌面草稿');
});

test('desktop edits a rejected Bot message before sending again', async ({ page }) => {
  const roster = await (await page.request.get('/api/bots')).json();
  const route = `/api/bots/${roster.primary_bot_id}`;
  const postBodies: Record<string, unknown>[] = [];
  page.on('request', request => {
    if (request.method() === 'POST' && new URL(request.url()).pathname === `${route}/messages`) {
      postBodies.push(request.postDataJSON());
    }
  });
  await page.goto('/bots?task_job=morning_plan&task_run=missing-run&task_step=screening');
  const composer = page.getByRole('textbox', { name: '给 Bot 发消息' });
  const form = page.locator('form.bot-composer');
  const text = '请复核这条消息的任务来源。';
  await composer.fill(text);
  await form.getByRole('button', { name: '发送', exact: true }).click();
  await expect(form.getByRole('alert')).toContainText('找不到关联的日常任务运行');
  expect(postBodies).toHaveLength(1);
  await page.reload();
  await form.getByRole('button', { name: '编辑原消息', exact: true }).click();
  await expect(composer).toBeEditable();
  await expect(composer).toHaveValue(text);
  await form.getByRole('button', { name: '取消关联任务', exact: true }).click();
  await expect(form.getByRole('link', { name: '查看关联任务' })).toHaveCount(0);
  expect(postBodies).toHaveLength(1);
  await form.getByRole('button', { name: '发送', exact: true }).click();
  await expect(composer).toHaveValue('');
  expect(postBodies).toHaveLength(2);
  expect(postBodies[1]).not.toHaveProperty('task_context');
  expect(postBodies[1].request_id).not.toBe(postBodies[0].request_id);
  const view = await (await page.request.get(route)).json();
  expect(view.messages.filter((message: { content: string; role: string }) => message.role === 'user' && message.content === text)).toHaveLength(1);
});

test('desktop confirms the original Bot message after the response is lost', async ({ page }) => {
  const roster = await (await page.request.get('/api/bots')).json();
  const route = `/api/bots/${roster.primary_bot_id}`;
  const submitted: string[] = [];
  await page.addInitScript(() => {
    const send = window.fetch.bind(window);
    window.fetch = async (input, init) => {
      const response = await send(input, init);
      if (response.ok && typeof input === 'string' && input.includes('?message_request_id=')
          && sessionStorage.getItem('test.hide-desktop-receipt')) {
        return Response.json({ ...await response.json(), message_receipt: null });
      }
      if (response.status === 202 && typeof input === 'string' && /\/api\/bots\/[^/]+\/messages$/.test(input)
          && sessionStorage.getItem('test.drop-desktop-receipt')) {
        sessionStorage.removeItem('test.drop-desktop-receipt');
        throw new TypeError('The response was lost');
      }
      return response;
    };
  });
  page.on('request', request => {
    if (request.method() === 'POST' && new URL(request.url()).pathname === `${route}/messages`) submitted.push(request.postData()!);
  });
  await page.goto('/bots');
  const form = page.locator('form.bot-composer');
  const composer = form.getByRole('textbox', { name: '给 Bot 发消息' });
  const text = '桌面看见这条回执后应自行确认。';
  await composer.fill(text);
  await page.evaluate(() => {
    sessionStorage.setItem('test.hide-desktop-receipt', '1');
    sessionStorage.setItem('test.drop-desktop-receipt', '1');
  });
  await form.getByRole('button', { name: '发送', exact: true }).click();
  await expect(form.getByRole('button', { name: '重试原消息', exact: true })).toBeVisible();
  expect(submitted).toHaveLength(1);
  await page.reload();
  await expect(composer).toHaveValue(text);
  await expect(form.getByRole('button', { name: '重试原消息', exact: true })).toBeVisible();
  await page.evaluate(() => sessionStorage.removeItem('test.hide-desktop-receipt'));
  await expect(composer).toHaveValue('');
  expect(submitted).toHaveLength(1);
  const view = await (await page.request.get(route)).json();
  expect(view.messages.filter((message: { content: string; role: string }) => message.role === 'user' && message.content === text)).toHaveLength(1);
});
