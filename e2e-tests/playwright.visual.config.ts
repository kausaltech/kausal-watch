import path from 'node:path';
import { defineConfig, devices } from '@playwright/test';

const port = 8010;
const repoRoot = path.resolve(import.meta.dirname, '..');
const serverLog = 'e2e-tests/test-results/visual-server.log';

/**
 * Screenshot tests of the admin's appearance. See visual/README.md.
 *
 * They are not part of the E2E tests that CI runs (playwright.config.ts), as they need their own database.
 */
export default defineConfig({
  testDir: './visual',
  outputDir: './test-results/visual',
  snapshotPathTemplate: '{testDir}/screenshots/{arg}-{platform}{ext}',
  fullyParallel: true,
  workers: 2,
  timeout: 60_000,
  reporter: [['list'], ['html', { open: 'never' }]],
  expect: {
    timeout: 15_000,
    toHaveScreenshot: {
      animations: 'disabled',
      caret: 'hide',
      // The default (0.2) doesn't notice even a change of the brand color from green to blue
      threshold: 0.01,
    },
  },
  use: {
    ...devices['Desktop Chrome'],
    viewport: { width: 1440, height: 900 },
    baseURL: `http://localhost:${port}`,
    locale: 'en-US',
    timezoneId: 'Europe/Helsinki',
    colorScheme: 'light',
    reducedMotion: 'reduce',
  },
  webServer: {
    command:
      `mkdir -p e2e-tests/test-results && (python manage.py migrate --verbosity 0 && python e2e-tests/visual/seed.py && ` +
      `exec python manage.py runserver --noreload ${port}) > ${serverLog} 2>&1`,
    cwd: repoRoot,
    env: {
      ENV_FILE: path.join(repoRoot, 'e2e-tests/visual/visual.env'),
      // Variables set in the shell win over ENV_FILE, so make sure that these don't come from there
      DATABASE_URL: 'postgresql:///watch_visual',
      S3_MEDIA_STORAGE_URL: '',
    },
    url: `http://localhost:${port}/admin/login/`,
    timeout: 300_000,
    reuseExistingServer: false,
  },
});
