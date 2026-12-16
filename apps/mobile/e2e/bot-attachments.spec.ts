import { chromium, expect, test } from '@playwright/test';

const note = '核对附件中记录的营业收入。';
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEklEQVR4nGNkiMpjYGBgYgADAAkcAMwILAF/AAAAAElFTkSuQmCC', 'base64');

function financialPdf() {
  const content = 'BT /F1 14 Tf 30 100 Td (Operating revenue: RMB 6,000,000) Tj ET';
  const attachmentPadding = ' '.repeat(1_200_000);
  const objects = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 200] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    `<< /Length ${content.length} >>\nstream\n${content}\nendstream`,
    `<< /Length ${attachmentPadding.length} >>\nstream\n${attachmentPadding}\nendstream`,
  ];
  let file = '%PDF-1.4\n';
  const offsets = objects.map((object, index) => {
    const offset = file.length;
    file += `${index + 1} 0 obj\n${object}\nendobj\n`;
    return `${String(offset).padStart(10, '0')} 00000 n \n`;
  });
  const size = objects.length + 1;
  return Buffer.from(`${file}xref\n0 ${size}\n0000000000 65535 f \n${offsets.join('')}trailer\n<< /Size ${size} /Root 1 0 R >>\nstartxref\n${file.length}\n%%EOF\n`);
}

test('a paired phone confirms only the submitted Bot request and preserves attachment drafts', async ({ page }, testInfo) => {
  const fixture = await (await page.request.get('/test/pwa')).json();
  const browser = await chromium.launch({
    executablePath: process.env.CHROME_PATH || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    args: [`--ignore-certificate-errors-spki-list=${fixture.spki}`],
  });
  const pairedDevices: string[] = [];
  try {
    const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
    const phone = await context.newPage();
    await phone.addInitScript(() => {
      const send = window.fetch.bind(window);
      window.fetch = async (input, init) => {
        const messagePost = typeof input === 'string' && /^\/mobile\/v1\/bots\/[^/]+\/messages$/.test(input);
        if (messagePost && sessionStorage.getItem('test.skip-bot-post')) {
          sessionStorage.removeItem('test.skip-bot-post');
          sessionStorage.setItem('test.skipped-bot-body', String(init?.body));
          throw new TypeError('The request did not reach the host');
        }
        const response = await send(input, init);
        if (response.ok && typeof input === 'string' && input.includes('?message_request_id=')
            && sessionStorage.getItem('test.hide-bot-receipt')) {
          return Response.json({ ...await response.json(), message_receipt: null });
        }
        if (response.status === 202 && messagePost) {
          if (sessionStorage.getItem('test.drop-bot-receipt')) {
            sessionStorage.removeItem('test.drop-bot-receipt');
            throw new TypeError('The response was lost');
          }
          if (sessionStorage.getItem('test.hold-bot-receipt')) {
            await new Promise<void>(resolve => {
              window.addEventListener('test-release-bot-receipt', () => resolve(), { once: true });
              sessionStorage.setItem('test.hold-bot-receipt', 'held');
            });
            sessionStorage.removeItem('test.hold-bot-receipt');
          }
        }
        return response;
      };
    });
    await phone.goto('https://localhost:19746/mobile/');
    const pairPhone = async () => {
      const invite = await (await page.request.post('/api/mobile/pairing/invitations')).json();
      const claim = await phone.evaluate(async invitation => (await fetch('/mobile/v1/browser/claim', {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Compass-PWA': '1' },
        body: JSON.stringify({ invitation, name: '附件验收手机' }),
      })).json(), invite.invitation);
      pairedDevices.push(claim.device_id);
      const devices = await (await page.request.get('/api/mobile/devices')).json();
      const device = devices.devices.find((item: { device_id: string }) => item.device_id === claim.device_id);
      expect((await page.request.post(`/api/mobile/devices/${device.device_id}/approve`, { data: { verification_code: device.verification_code } })).ok()).toBe(true);
      await phone.reload();
      return device.device_id;
    };
    const device = await pairPhone();
    const openBot = () => phone.getByRole('button', { name: 'Bot', exact: true }).click();
    await openBot();
    const composer = phone.getByLabel('给 Bot 发消息', { exact: true });
    const attachments = phone.getByLabel('添加附件', { exact: true });
    const send = phone.getByRole('button', { name: '发送', exact: true });
    const submissions: string[] = [];
    phone.on('request', request => {
      if (/\/mobile\/v1\/bots\/[^/]+\/messages$/.test(request.url())) submissions.push(request.postData()!);
    });
    const roster = await (await page.request.get('/api/bots')).json();
    const botRoute = `/api/bots/${roster.primary_bot_id}`;
    const plainText = '只核对这次的研究范围和数据日期。';
    const countPlainWrites = async () => (await (await page.request.get(botRoute)).json()).messages
      .filter((message: { role: string; content: string }) => message.role === 'user' && message.content === plainText).length;
    const loseResponse = () => phone.evaluate(() => {
      sessionStorage.setItem('test.drop-bot-receipt', '1');
      sessionStorage.setItem('test.hide-bot-receipt', '1');
    });
    const showReceipt = () => phone.evaluate(() => sessionStorage.removeItem('test.hide-bot-receipt'));
    await composer.fill(plainText);
    await loseResponse();
    await send.click();
    await expect(phone.getByRole('alert')).toContainText('草稿已保留');
    expect(await countPlainWrites()).toBe(1);
    await phone.reload();
    await openBot();
    await expect(composer).toHaveValue(plainText);
    await expect(phone.getByText('发送状态待确认，可直接重试。')).toBeVisible();
    await showReceipt();
    await expect(composer).toHaveValue('');
    expect(submissions).toHaveLength(1);
    expect(await countPlainWrites()).toBe(1);

    await composer.fill(plainText);
    const incomingReceipt = phone.waitForResponse(response => response.url().includes('?message_request_id='));
    await phone.evaluate(() => sessionStorage.setItem('test.skip-bot-post', '1'));
    await send.click();
    expect((await (await incomingReceipt).json()).message_receipt).toBeNull();
    expect(submissions).toHaveLength(1);
    await expect(composer).toHaveValue(plainText);
    await phone.reload();
    await openBot();
    await expect(composer).toHaveValue(plainText);
    await expect(phone.getByText('发送状态待确认，可直接重试。')).toBeVisible();
    const skipped = await phone.evaluate(() => sessionStorage.getItem('test.skipped-bot-body'));
    await send.click();
    await expect(composer).toHaveValue('');
    expect(submissions).toHaveLength(2);
    expect(submissions[1]).toBe(skipped);
    expect(submissions[1]).not.toBe(submissions[0]);
    expect(await countPlainWrites()).toBe(2);

    await composer.fill('让上次提交的回执延后到达。');
    await phone.evaluate(() => sessionStorage.setItem('test.hold-bot-receipt', '1'));
    await send.click();
    await expect.poll(() => phone.evaluate(() => sessionStorage.getItem('test.hold-bot-receipt'))).toBe('held');
    await phone.getByRole('navigation', { name: '主导航' }).getByRole('button', { name: '会话', exact: true }).click();
    await openBot();
    const newerDraft = '在原回执到达之前输入的新草稿。';
    await composer.fill(newerDraft);
    await phone.evaluate(() => window.dispatchEvent(new Event('test-release-bot-receipt')));
    const pendingSubmission = () => phone.evaluate(() => new Promise<boolean>((resolve, reject) => {
      const open = indexedDB.open('compass-bot-drafts', 1);
      open.onerror = () => reject(open.error);
      open.onsuccess = () => {
        const db = open.result;
        const read = db.transaction('attachments').objectStore('attachments').getAll();
        read.onsuccess = () => { db.close(); resolve(read.result.some(draft => draft.request)); };
        read.onerror = () => { db.close(); reject(read.error); };
      };
    }));
    await expect.poll(pendingSubmission).toBe(false);
    await phone.reload();
    await openBot();
    await expect(composer).toHaveValue(newerDraft);

    await phone.evaluate(() => {
      const original = indexedDB.open;
      indexedDB.open = () => { throw new DOMException('Storage unavailable', 'QuotaExceededError'); };
      window.addEventListener('test-restore-bot-storage', () => { indexedDB.open = original; }, { once: true });
    });
    const beforeStorageError = submissions.length;
    await send.click();
    await expect(phone.getByRole('alert')).toContainText('暂时无法保存发送记录');
    expect(submissions).toHaveLength(beforeStorageError);
    await expect(composer).toHaveValue(newerDraft);
    await phone.evaluate(() => window.dispatchEvent(new Event('test-restore-bot-storage')));
    await send.click();
    await expect(composer).toHaveValue('');
    expect(submissions).toHaveLength(beforeStorageError + 1);
    submissions.length = 0;

    await composer.fill(note);
    await expect(attachments).toBeAttached();
    await attachments.setInputFiles({ name: '不支持.zip', mimeType: 'application/zip', buffer: Buffer.from('zip') });
    await expect(phone.getByRole('alert')).toContainText('文本、PDF 或静态图片');
    const upload = [
      { name: '收入核对.md', mimeType: 'text/markdown', buffer: Buffer.from('本期营业收入 600 万元。') },
      { name: '收入原件.pdf', mimeType: 'application/pdf', buffer: financialPdf() },
      { name: '原图.png', mimeType: 'image/png', buffer: png },
    ];
    await attachments.setInputFiles(upload);
    await expect(phone.getByRole('button', { name: '移除 原图.png' })).toBeVisible();
    await attachments.setInputFiles({ name: '误选.txt', mimeType: 'text/plain', buffer: Buffer.from('不发送') });
    await phone.getByRole('button', { name: '移除 误选.txt' }).click();
    await expect(phone.locator('.mobile-bot-attachment-draft li')).toHaveText(upload.map(file => file.name));
    await phone.getByRole('button', { name: '工作与设置' }).click();
    await phone.getByRole('button', { name: '关闭', exact: true }).click();
    await expect(phone.getByRole('button', { name: '移除 原图.png' })).toBeVisible();
    await phone.reload();
    await openBot();
    await expect(composer).toHaveValue(note);
    await expect(phone.getByRole('button', { name: '移除 原图.png' })).toBeVisible();
    await phone.screenshot({ path: testInfo.outputPath('attachment-draft.png') });

    await loseResponse();
    await send.click();
    await expect(phone.getByRole('alert')).toContainText('草稿已保留');
    await phone.reload();
    await openBot();
    await expect(composer).toHaveValue(note);
    await expect(phone.getByRole('button', { name: '移除 原图.png' })).toBeVisible();
    await showReceipt();
    await expect(composer).toHaveValue('');
    expect(submissions).toHaveLength(1);
    await expect(phone.locator('.mobile-bot-message.user').filter({ hasText: note })).toContainText('原图.png');
    await phone.screenshot({ path: testInfo.outputPath('sent-attachments.png') });

    const bot = await (await page.request.get(botRoute)).json();
    const messages = bot.messages.filter((message: { content: string }) => message.content === note);
    expect(messages).toHaveLength(1);
    const sources = bot.sources.filter((source: { id: string; collection: string }) => messages[0].metadata.source_ids.includes(source.id) && source.collection !== 'conversation');
    expect(sources).toHaveLength(upload.length);
    for (const file of upload) {
      const source = sources.find((item: { name: string }) => item.name === file.name);
      const original = await page.request.get(`/api/bots/${roster.primary_bot_id}/sources/${source.id}/original`);
      expect(original.ok()).toBe(true);
      expect(await original.body()).toEqual(file.buffer);
    }
    await phone.reload();
    await openBot();
    await expect(composer).toHaveValue('');
    await expect(phone.getByRole('button', { name: '移除 原图.png' })).toHaveCount(0);

    // A definite rejection must release the saved specialist without losing the draft.
    const createSeat = async (name: string) => {
      const response = await page.request.post('/api/bots', {
        data: { request_id: 'phone-specialist-' + name, name, instructions: '核对研究资料。' },
      });
      expect(response.ok()).toBe(true);
      return response.json();
    };
    const original = await createSeat('原专员');
    const replacement = await createSeat('替补专员');
    await phone.reload();
    await openBot();
    const picker = phone.getByRole('button', { name: '提及 Bot' });
    await composer.fill('核对资料');
    await picker.click();
    await phone.getByRole('option', { name: /原专员/ }).click();
    const savedText = await composer.inputValue();
    await attachments.setInputFiles(upload[0]);
    expect((await page.request.post(`/api/bots/${original.id}/control`, {
      data: { action: 'archive', request_id: 'archive-original', expected_revision: original.revision },
    })).ok()).toBe(true);
    await send.click();
    const recover = phone.getByRole('button', { name: '重新选择专员' });
    await expect(recover).toBeVisible();
    const rejected = JSON.parse(submissions.at(-1)!);
    await phone.reload();
    await openBot();
    await recover.click();
    await expect(composer).toHaveValue(savedText);
    await expect(phone.getByRole('button', { name: '移除 收入核对.md' })).toBeVisible();
    await expect.poll(() => composer.evaluate((input: HTMLTextAreaElement) =>
      input.value.slice(input.selectionStart, input.selectionEnd))).toBe('@原专员');
    await picker.click();
    await phone.getByRole('option', { name: /替补专员/ }).click();
    await expect(composer).toHaveValue(savedText.replace('@原专员', '@替补专员'));
    await send.click();
    await expect(composer).toHaveValue('');
    const accepted = JSON.parse(submissions.at(-1)!);
    expect(accepted.request_id).not.toBe(rejected.request_id);
    expect(accepted.specialist_mentions.map((item: { id: string }) => item.id)).toEqual([replacement.id]);
    expect(accepted.sources).toEqual(rejected.sources);

    await composer.fill('移除连接时清理这份本地草稿。');
    await attachments.setInputFiles(upload[0]);
    await expect(phone.getByRole('button', { name: '发送', exact: true })).toBeEnabled();
    await phone.getByRole('navigation', { name: '主导航' }).getByRole('button', { name: '设置', exact: true }).click();
    await phone.getByText('连接管理', { exact: true }).click();
    await phone.getByRole('button', { name: '移除连接', exact: true }).click();
    await phone.getByRole('alertdialog').getByRole('button', { name: '移除连接', exact: true }).click();
    await expect(phone.getByRole('navigation', { name: '主导航' })).toHaveCount(0);
    const restoredDevice = await pairPhone();
    expect(restoredDevice).not.toBe(device);
    await openBot();
    await expect(composer).toHaveValue('');
    await expect(phone.getByRole('button', { name: '移除 收入核对.md' })).toHaveCount(0);
    await expect(phone.locator('.mobile-bot-message.user').filter({ hasText: note })).toContainText('收入原件.pdf');
  } finally {
    await browser.close();
    await Promise.all(pairedDevices.map(id => page.request.delete(`/api/mobile/devices/${id}`)));
  }
});
