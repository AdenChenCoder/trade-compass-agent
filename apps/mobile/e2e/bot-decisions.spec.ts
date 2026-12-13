import { chromium, expect, test, type Page } from '@playwright/test';

const statement = '平安银行的相关提议暂时先放一放';
const decisionPath = '/api/bots/decisions';
const decisionRow = (page: Page) => page.getByRole('listitem').filter({ hasText: statement });

test('desktop and paired phone can pause and resume a decision with the same revision', async ({ page }, testInfo) => {
  const saved = await page.request.post(decisionPath, { data: {
    request_id: 'test-create-pausable-decision', kind: 'do_not_do', scope_type: 'symbol', scope_value: '000001', user_quote: statement,
  } });
  expect(saved.status()).toBe(201);
  const decision = await saved.json();
  const fixture = await (await page.request.get('/test/pwa')).json();
  const browser = await chromium.launch({
    executablePath: process.env.CHROME_PATH || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    args: [`--ignore-certificate-errors-spki-list=${fixture.spki}`],
  });
  let deviceId: string | undefined;
  try {
    const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
    const phone = await context.newPage();
    await phone.goto('https://localhost:19746/mobile/');
    const invite = await (await page.request.post('/api/mobile/pairing/invitations')).json();
    const claim = await phone.evaluate(async invitation => (await fetch('/mobile/v1/browser/claim', {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Compass-PWA': '1' },
      body: JSON.stringify({ invitation, name: '决定设置验收手机' }),
    })).json(), invite.invitation);
    deviceId = claim.device_id;
    const devices = await (await page.request.get('/api/mobile/devices')).json();
    const device = devices.devices.find((item: { device_id: string }) => item.device_id === deviceId);
    expect((await page.request.post(`/api/mobile/devices/${deviceId}/approve`, { data: { verification_code: device.verification_code } })).ok()).toBe(true);
    await phone.reload();
    const openPhoneDecisions = async () => {
      await phone.getByRole('button', { name: 'Bot', exact: true }).click();
      await phone.getByRole('button', { name: '工作与设置', exact: true }).click();
      await phone.getByRole('navigation', { name: '工作台分区' }).getByRole('button', { name: '设置', exact: true }).click();
      await phone.getByRole('button', { name: '我的决定', exact: true }).click();
    };
    await openPhoneDecisions();
    await page.goto('/bots');
    await page.getByRole('button', { name: 'Bot 工作与设置', exact: true }).click();
    await page.getByRole('tab', { name: '设置', exact: true }).click();
    await page.getByRole('button', { name: '我的决定', exact: true }).click();

    const desktop = decisionRow(page);
    const mobile = decisionRow(phone);
    await expect(desktop).toContainText('证券 000001');
    await mobile.getByRole('button', { name: '暂停决定', exact: true }).click();
    await expect(mobile).toContainText('后续同类提议可能再次需要你确认');
    await desktop.getByRole('button', { name: '暂停决定', exact: true }).click();
    await expect(mobile.getByText('生效中', { exact: true })).toBeVisible();
    await desktop.getByRole('button', { name: '确认暂停', exact: true }).click();
    await expect(mobile.getByText('已暂停', { exact: true })).toBeVisible();
    await expect(mobile.getByRole('button', { name: '确认暂停', exact: true })).toBeDisabled();
    await mobile.getByRole('button', { name: '取消', exact: true }).click();
    await phone.screenshot({ path: testInfo.outputPath('mobile-paused.png') });
    await mobile.getByRole('button', { name: '恢复决定', exact: true }).click();
    await mobile.getByRole('button', { name: '确认恢复', exact: true }).click();
    await expect(desktop.getByText('生效中', { exact: true })).toBeVisible();

    const requests: string[] = [];
    const mobileEndpoint = new URL(`/mobile/v1/bots/decisions/${decision.id}`, phone.url()).href;
    await phone.route(mobileEndpoint, async route => {
      requests.push(route.request().postData()!);
      if (requests.length === 1) await route.abort();
      else await route.continue();
    });
    await mobile.getByRole('button', { name: '暂停决定', exact: true }).click();
    await mobile.getByRole('button', { name: '确认暂停', exact: true }).click();
    await expect(mobile.getByRole('alert')).toContainText('暂时无法连接');
    await expect(mobile.getByText('生效中', { exact: true })).toBeVisible();
    await mobile.getByRole('button', { name: '确认暂停', exact: true }).click();
    await expect(desktop.getByText('已暂停', { exact: true })).toBeVisible();
    expect(requests[1]).toBe(requests[0]);
    await phone.reload();
    await openPhoneDecisions();
    await expect(decisionRow(phone).getByText('已暂停', { exact: true })).toBeVisible();

    await phone.unroute(mobileEndpoint);
    const cdp = await context.newCDPSession(phone);
    await cdp.send('Fetch.enable', { patterns: [{ urlPattern: mobileEndpoint, requestStage: 'Response' }] });
    const interrupted = new Promise<number | undefined>((resolve, reject) => {
      cdp.once('Fetch.requestPaused', event => {
        void cdp.send('Fetch.failRequest', { requestId: event.requestId, errorReason: 'Failed' })
          .then(() => resolve(event.responseStatusCode), reject);
      });
    });
    await mobile.getByRole('button', { name: '恢复决定', exact: true }).click();
    await mobile.getByRole('button', { name: '确认恢复', exact: true }).click();
    expect(await interrupted).toBe(200);
    await cdp.detach();
    await expect(mobile.getByText('生效中', { exact: true })).toBeVisible();
    await expect(mobile.getByRole('alert')).toHaveText('这条决定已有更新，请核对当前状态。');
    await expect(mobile.getByRole('button', { name: '确认恢复', exact: true })).toBeDisabled();
    await expect(desktop.getByText('生效中', { exact: true })).toBeVisible();
  } finally {
    await browser.close();
    if (deviceId) await page.request.delete(`/api/mobile/devices/${deviceId}`);
    const current = await (await page.request.get(decisionPath)).json();
    const record = current.decisions.find((item: { id: string }) => item.id === decision.id);
    if (record) await page.request.post(`${decisionPath}/${decision.id}/remove`, { data: {
      request_id: 'test-remove-pausable-decision', expected_revision: record.revision,
    } });
  }
});
