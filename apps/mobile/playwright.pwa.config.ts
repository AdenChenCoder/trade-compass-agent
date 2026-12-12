import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: ['pwa.spec.ts', 'pwa-upgrade.spec.ts', 'task-details.spec.ts', 'session-create.spec.ts', 'mobile-design.spec.ts', 'bot-attachments.spec.ts', 'bot-decisions.spec.ts', 'bot-mentions.spec.ts'], timeout: 45000, workers: 1,
  use: { baseURL: 'http://127.0.0.1:19747', headless: true,
    launchOptions: { executablePath: process.env.CHROME_PATH || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome' } },
  webServer: { command: '../../.venv/bin/python e2e/backend.py', env: { COMPASS_PWA_E2E: '1' },
    url: 'http://127.0.0.1:19747/api/mobile/status', timeout: 30000, reuseExistingServer: false },
});
