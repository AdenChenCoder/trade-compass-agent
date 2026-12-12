import { randomUUID } from 'node:crypto';
import { chromium, expect, test, type Page } from '@playwright/test';

test('desktop and paired PWA preserve each inline Bot mention', async ({ page }) => {
  const seats = [];
  for (const name of ['策略核验席', '公告审阅席']) {
    const response = await page.request.post('/api/bots', {
      data: { name, instructions: '只核对测试资料。', request_id: randomUUID().replaceAll('-', '') },
    });
    expect(response.ok()).toBe(true);
    seats.push(await response.json() as { id: string });
  }
  async function checkComposer(dialogue: Page, mobile: boolean) {
    const input = dialogue.getByRole('textbox', { name: '给 Bot 发消息' });
    const options = dialogue.getByRole('listbox', { name: '选择 Bot' });
    const marks = dialogue.locator('.bot-mention-highlights mark');
    await input.fill('🧪：先请核对证据，再请比较结论。');
    async function insert(before: string, query: string) {
      await input.focus();
      await input.evaluate((node, word) => {
        const field = node as HTMLTextAreaElement;
        const start = field.value.indexOf(word);
        field.setSelectionRange(start, start);
      }, before);
      await dialogue.keyboard.insertText('@' + query);
      const option = options.getByRole('option', { name: new RegExp(query) });
      if (mobile) await option.tap();
      else await option.click();
    }
    await insert('核对', '策略核验席');
    await insert('比较', '公告审阅席');
    const content = '🧪：先请@策略核验席 核对证据，再请@公告审阅席 比较结论。';
    await expect(input).toHaveValue(content);
    await expect(marks).toHaveText(['@策略核验席', '@公告审阅席']);
    await dialogue.reload();
    if (mobile) await dialogue.getByRole('button', { name: 'Bot', exact: true }).click();
    await expect(input).toHaveValue(content);
    await expect(marks).toHaveText(['@策略核验席', '@公告审阅席']);

    const mentions = ['@策略核验席', '@公告审阅席'].map((label, index) => ({
      id: seats[index].id,
      start: Array.from(content.slice(0, content.indexOf(label))).length,
    }));
    await dialogue.route('**/bots/*/messages', async route => {
      if (route.request().method() !== 'POST') return route.continue();
      await route.fulfill({ status: 503, json: { detail: '隔离验收' } });
    });
    const submission = dialogue.waitForRequest(request =>
      request.method() === 'POST' && /\/bots\/[^/]+\/messages$/.test(new URL(request.url()).pathname));
    await dialogue.getByRole('button', { name: '发送', exact: true }).click();
    expect((await submission).postDataJSON()).toMatchObject({ content, specialist_mentions: mentions });
  }

  await page.goto('/bots');
  await checkComposer(page, false);

  const { spki } = await (await page.request.get('/test/pwa')).json();
  const browser = await chromium.launch({
    executablePath: process.env.CHROME_PATH || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    args: [`--ignore-certificate-errors-spki-list=${spki}`],
  });
  let deviceId: string | undefined;
  try {
    const phone = await browser.newPage({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true, serviceWorkers: 'block' });
    await phone.goto('https://localhost:19746/mobile/');
    const invitation = await (await page.request.post('/api/mobile/pairing/invitations')).json();
    const claim = await phone.evaluate(async token => (await fetch('/mobile/v1/browser/claim', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Compass-PWA': '1' },
      body: JSON.stringify({ invitation: token, name: 'Bot 点名回归' }),
    })).json(), invitation.invitation);
    deviceId = claim.device_id;
    const { devices } = await (await page.request.get('/api/mobile/devices')).json();
    const device = devices.find((item: { device_id: string }) => item.device_id === deviceId);
    const approved = await page.request.post(`/api/mobile/devices/${deviceId}/approve`, {
      data: { verification_code: device.verification_code },
    });
    expect(approved.ok()).toBe(true);
    await phone.reload();
    await phone.getByRole('button', { name: 'Bot', exact: true }).click();
    await checkComposer(phone, true);
  } finally {
    if (deviceId) await page.request.delete(`/api/mobile/devices/${deviceId}`);
    await browser.close();
  }
});
