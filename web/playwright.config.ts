import { defineConfig } from '@playwright/test'

/* Real-browser BEHAVIOUR checks for the SPA (Avery: "Every
 * regression better have a check"). vitest + jsdom has no layout, so it
 * cannot see a scroll position; these drive the real TaskChatPage in Chromium
 * through the preview harness (vite.preview.config.ts: lib/api stubbed, no
 * server, no session). Runs in CI (.github/workflows/test.yml, spa job).
 *
 *   npx playwright install chromium   # once
 *   npx playwright test
 */
export default defineConfig({
  testDir: './e2e',
  timeout: 60_000,
  retries: 0,
  reporter: [['list']],
  use: { browserName: 'chromium', headless: true },
  webServer: {
    command: 'npx vite --config vite.preview.config.ts --port 5197 --strictPort',
    url: 'http://127.0.0.1:5197/preview-shell.html',
    reuseExistingServer: false,
    timeout: 60_000,
  },
})
