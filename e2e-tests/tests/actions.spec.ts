import {
  expect,
  type Page,
  test,
} from '@playwright/test';
import crypto from 'node:crypto';

const listActionsPath = '/admin/actions/action/';

test.describe('Test admin', () => {
  test.describe.configure({ mode: 'serial', timeout: 15000 });
  test('List actions', async ({ page }) => {
    await page.goto('/admin/');
    await page.getByRole('link', { name: 'Actions', exact: true }).click();
    await expect(page.getByLabel('Filter actions')).toBeVisible();
  });

  test('Create action', async ({ page }) => {
    const identifier = crypto.randomInt(10, 2000);
    await page.goto(listActionsPath);
    await page.getByRole('link', { name: 'Add action' }).click();
    await page.getByRole('textbox', { name: 'Identifier' }).fill(`TA${identifier}`);
    await page.getByRole('textbox', { name: 'Name' }).fill(`Test action ${identifier}`);
    const descBox = page.getByRole('region', { name: 'Description' }).getByRole('textbox');
    await descBox.fill(`Test action ${identifier} description`);
    await page.getByRole('button', { name: 'Save', exact: true }).click();
    await page.waitForURL(listActionsPath);
    const messages = page.locator('#main .messages');
    await expect(messages).toBeVisible();
    await expect(messages.locator('li.success')).toBeVisible();
    await expect(messages.locator('li.success').getByText(`Test action ${identifier}`)).toBeVisible();
  });

  test('Filter actions by name', async ({ page }) => {
    await page.goto(listActionsPath);
    await expect(page.getByText('Test action 1', { exact: true })).toBeVisible();
    await expect(page.getByText('Test action 2', { exact: true })).toBeVisible();

    await expect(page.getByRole('textbox', { name: 'Filter actions' })).toBeVisible();
    await page.getByRole('textbox', { name: 'Filter actions' }).fill('Test action 1');
    await expect(page.getByText('Test action 1', { exact: true })).toBeVisible();
    await expect(page.getByText('Test action 2', { exact: true })).toBeHidden();
  });
})

const setActionTerm = async (page: Page, term: string) => {
  await page.goto('/admin/');
  await page.getByRole('button', { name: 'Settings', exact: true }).click();
  await page.getByRole('link', { name: 'Site settings', exact: true }).click();
  await page.locator('#id_action_term').selectOption(term);
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.locator('#main .messages li.success')).toBeVisible();
};

test.describe('Test admin after customizing Action term', () => {
  // Every browser project runs against the same database, and the admin menu names the
  // actions item with the plan's term, so the next project's tests expect the default term.
  test.afterEach(async ({ page }) => {
    await setActionTerm(page, 'action');
  });

  test('List actions', async ({ page }) => {
    await setActionTerm(page, 'strategy');
    // The menu item uses the plan's term; the list's filter box (extensions client) does not yet
    await page.getByRole('link', { name: 'Strategies', exact: true }).click();
    await expect(page.getByLabel('Filter actions')).toBeVisible();
  });
})
