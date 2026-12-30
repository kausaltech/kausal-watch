import { expect, type Page, test } from '@playwright/test';

// Created by seed.py
const EMAIL = 'admin@visual.test';
const DARK_THEME_EMAIL = 'dark@visual.test';
const PASSWORD = 'visual-test-password';

async function takeScreenshot(page: Page, name: string) {
  await page.waitForLoadState('networkidle');
  await page.evaluate(() => document.fonts.ready);
  await expect(page).toHaveScreenshot(`${name}.png`);
}

async function signIn(page: Page, email = EMAIL) {
  await page.goto('/admin/login/');
  await page.getByLabel('Email address').fill(email);
  await page.getByRole('button', { name: 'Sign in' }).click();
  await page.getByLabel('Password').fill(PASSWORD);
  await page.getByRole('button', { name: 'Sign in' }).click();
  await page.waitForURL('/admin/');
}

let externalRequests: string[] = [];

test.beforeEach(async ({ page, baseURL }) => {
  externalRequests = [];
  page.on('request', (request) => {
    const url = request.url();
    // Wagtail loads the avatars of users without a profile photo from Gravatar
    const isAvatar = new URL(url).hostname === 'www.gravatar.com';
    if (url.startsWith('http') && !url.startsWith(baseURL!) && !isAvatar) {
      externalRequests.push(url);
    }
  });
  // The React views show times relative to the browser's clock, e.g. "a month ago"
  await page.clock.setFixedTime(new Date('2024-02-15T12:00:00Z'));
});

test.afterEach(() => {
  // Fonts etc. must come from our own server, so that users' IP addresses aren't given to third parties
  expect(externalRequests).toEqual([]);
});

test.describe('Login page', () => {
  // Users who aren't signed in get the theme of their operating system
  for (const colorScheme of ['light', 'dark'] as const) {
    test(`with the ${colorScheme} theme`, async ({ page }) => {
      await page.emulateMedia({ colorScheme });
      await page.goto('/admin/login/');
      await expect(page.getByLabel('Password')).toBeHidden();
      await takeScreenshot(page, `login-${colorScheme}`);
    });
  }
});

test.describe('Signed in', () => {
  test.beforeEach(async ({ page }) => {
    await signIn(page);
  });

  test('Dashboard', async ({ page }) => {
    // Show the tasks of an action, too
    await page.getByRole('row', { name: 'Electrify the bus fleet' }).getByRole('button').click();
    await expect(page.getByText('Choose a contractor').filter({ visible: true })).toBeVisible();
    await takeScreenshot(page, 'dashboard');
  });

  test('Action list', async ({ page }) => {
    await page.goto('/admin/actions/action/');
    await expect(page.getByRole('link', { name: 'Restore wetlands' })).toBeVisible();
    await takeScreenshot(page, 'action-list');
  });

  test('Action form', async ({ page }) => {
    await page.goto('/admin/actions/action/');
    await page.getByRole('link', { name: 'Extend the cycling network' }).click();
    await expect(page.getByRole('tab', { name: 'Basic information' })).toBeVisible();
    await takeScreenshot(page, 'action-form');
  });

  test('Action table view', async ({ page }) => {
    await page.goto('/admin/actions/action-grid/');
    await expect(page.getByRole('gridcell', { name: 'Restore wetlands' }).first()).toBeVisible();
    await takeScreenshot(page, 'action-table-view');
  });

  test('Plan list', async ({ page }) => {
    await page.goto('/admin/actions/plan/');
    await expect(page.getByRole('link', { name: 'Scheduled Plan' }).first()).toBeVisible();
    await takeScreenshot(page, 'plan-list');
  });

  test('Page not found', async ({ page }) => {
    await page.goto('/admin/nonexistent/');
    await expect(page.getByRole('heading', { name: 'The requested page could not be found.' })).toBeVisible();
    await takeScreenshot(page, 'not-found');
  });
});

test.describe('Signed in with the dark theme', () => {
  test.beforeEach(async ({ page }) => {
    await signIn(page, DARK_THEME_EMAIL);
  });

  test('Action list', async ({ page }) => {
    await page.goto('/admin/actions/action/');
    await expect(page.getByRole('link', { name: 'Restore wetlands' })).toBeVisible();
    await takeScreenshot(page, 'action-list-dark');
  });

  test('Action form', async ({ page }) => {
    await page.goto('/admin/actions/action/');
    await page.getByRole('link', { name: 'Extend the cycling network' }).click();
    await expect(page.getByRole('tab', { name: 'Basic information' })).toBeVisible();
    await takeScreenshot(page, 'action-form-dark');
  });

  test('Action table view', async ({ page }) => {
    await page.goto('/admin/actions/action-grid/');
    await expect(page.getByRole('gridcell', { name: 'Restore wetlands' }).first()).toBeVisible();
    await takeScreenshot(page, 'action-table-view-dark');
  });

  test('Plan list', async ({ page }) => {
    await page.goto('/admin/actions/plan/');
    await expect(page.getByRole('link', { name: 'Scheduled Plan' }).first()).toBeVisible();
    await takeScreenshot(page, 'plan-list-dark');
  });
});
