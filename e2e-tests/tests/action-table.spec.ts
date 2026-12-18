import {
  expect,
  test,
  type Locator,
  type Page,
} from '@playwright/test';
import crypto from 'node:crypto';
import { createContactPerson, signedInPage, type TestUser } from './test-users.js';

/**
 * Saving drafts, switching versions, submitting for moderation and publishing in the action table of a
 * moderated plan.
 *
 * The draft layer, the permissions and the moderation steps are covered by the Python tests in
 * `src/actions/tests/test_action_table_flow.py`; this spec drives the table itself. The test plan has
 * no moderation workflow and no contact person roles in the E2E database, so it is given both first
 * and left as it was found, because the specs share one database.
 */

const listActionsPath = '/admin/actions/action/';
const actionTablePath = '/admin/actions/action-grid/';
const authFile = 'playwright-state/user.json';

const suffix = crypto.randomInt(10, 100000);
const liveName = `Table drafts ${suffix}`;
const draftName = `Table drafts ${suffix} edited`;
const moderatedName = `Table moderation ${suffix}`;
const submittedName = `Table moderation ${suffix} submitted`;

// A workflow of the E2E database with a single step, which the action's moderators approve
const moderationWorkflow = 'Moderations-Workflow';

let originalWorkflow = '';
let originalRoles = false;
let moderatedActionId = '';
let editor: TestUser;
let moderator: TestUser;

// Tall enough that the grid renders the new action's row without scrolling
test.use({ viewport: { width: 1600, height: 2400 } });

const openPlanFeatures = async (page: Page) => {
  await page.goto('/admin/');
  await page.getByRole('button', { name: 'Settings', exact: true }).click();
  await page.getByRole('link', { name: 'Plan features', exact: true }).click();
  return {
    workflow: page.getByLabel('Moderation workflow'),
    roles: page.getByLabel('Action contact persons have different roles'),
  };
};

const setPlanFeatures = async (page: Page, workflow: { value: string } | { label: string }, roles: boolean) => {
  const fields = await openPlanFeatures(page);
  await fields.workflow.selectOption(workflow);
  await fields.roles.setChecked(roles);
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.locator('#main .messages li.success')).toBeVisible();
};

const createAction = async (page: Page, identifier: string, name: string): Promise<string> => {
  await page.goto(listActionsPath);
  await page.getByRole('link', { name: 'Add action' }).click();
  await page.getByRole('textbox', { name: 'Identifier' }).fill(identifier);
  await page.getByRole('textbox', { name: 'Name' }).fill(name);
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await page.waitForURL(listActionsPath);
  const href = await page.getByRole('link', { name, exact: true }).getAttribute('href');
  const id = href?.match(/\/edit\/(\d+)\//)?.[1];
  expect(id, `the edit link of ${name}`).toBeTruthy();
  return id!;
};

const openTable = async (page: Page) => {
  await page.goto(actionTablePath);
  await expect(page.getByRole('grid').first()).toBeVisible();
};

const version = (page: Page, name: 'Draft' | 'Published') =>
  page.getByRole('group', { name: /Version/ }).getByRole('button', { name, exact: true });

// Let the table settle first: in CI the menu has closed again right after opening
const openSaveMenu = async (page: Page) => {
  await page.waitForTimeout(1000);
  await page.getByRole('button', { name: 'More save options' }).click();
};

// A row is split over the pinned and the scrolling part of the grid; the row id joins them.
const rowCell = async (page: Page, name: string, colId: string): Promise<Locator> => {
  const nameCell = page.getByRole('gridcell', { name, exact: true });
  // The grid renders only the rows in view, so scroll it down until the row shows
  const viewport = page.locator('.ag-body-viewport').first();
  await expect(async () => {
    if ((await nameCell.count()) === 0) {
      await viewport.evaluate((el) => el.scrollBy(0, 400));
    }
    await expect(nameCell).toBeVisible({ timeout: 500 });
  }).toPass();
  const rowId = await nameCell.locator('xpath=ancestor::*[@row-id][1]').getAttribute('row-id');
  return page.locator(`.ag-row[row-id="${rowId}"] [col-id="${colId}"]`);
};

test.describe('Drafts in the action table', () => {
  test.describe.configure({ mode: 'serial', timeout: 60000 });

  test.beforeAll(async ({ browser }) => {
    const page = await browser.newPage({ storageState: authFile });
    const fields = await openPlanFeatures(page);
    originalWorkflow = await fields.workflow.inputValue();
    originalRoles = await fields.roles.isChecked();
    expect(originalWorkflow, 'the test plan should not be moderated to begin with').toBe('');

    // Created before moderation is on, so that the actions start out published
    await createAction(page, `TD${suffix}`, liveName);
    moderatedActionId = await createAction(page, `TM${suffix}`, moderatedName);
    editor = await createContactPerson(moderatedActionId, 'EDITOR');
    moderator = await createContactPerson(moderatedActionId, 'MODERATOR');

    await setPlanFeatures(page, { label: moderationWorkflow }, true);
    await page.close();
  });

  test.afterAll(async ({ browser }) => {
    const page = await browser.newPage({ storageState: authFile });
    await setPlanFeatures(page, { value: originalWorkflow }, originalRoles);
    await page.close();
  });

  test('The toolbar has the version switch and the status filter', async ({ page }) => {
    await openTable(page);

    await expect(page.locator('.w-header').getByText('Version:')).toBeVisible();
    await expect(version(page, 'Draft')).toHaveAttribute('aria-pressed', 'true');
    await expect(page.getByRole('group', { name: /Status/ })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Save drafts' })).toBeDisabled();
  });

  test('An edit shows as unsaved and survives a look at the published version', async ({ page }) => {
    await openTable(page);
    await (await rowCell(page, liveName, 'name')).dblclick();
    await page.keyboard.press('ControlOrMeta+A');
    await page.keyboard.type(draftName);
    await page.keyboard.press('Enter');

    await expect(await rowCell(page, draftName, 'draft_status')).toHaveText('Unsaved changes');

    await version(page, 'Published').click();
    await expect(page.getByText('Published version, read-only')).toBeVisible();
    await rowCell(page, liveName, 'name');

    await version(page, 'Draft').click();
    await expect(await rowCell(page, draftName, 'draft_status')).toHaveText('Unsaved changes');

    await page.getByRole('button', { name: 'Save drafts' }).click();
    await expect(await rowCell(page, draftName, 'draft_status')).toHaveText('Draft');
  });

  test('The saved draft stays apart from the published version', async ({ page }) => {
    await openTable(page);
    await expect(await rowCell(page, draftName, 'draft_status')).toHaveText('Draft');

    await version(page, 'Published').click();
    await rowCell(page, liveName, 'name');
    await expect(page.getByRole('gridcell', { name: draftName, exact: true })).toHaveCount(0);
  });

  test('Publishing the draft makes it the published version', async ({ page }) => {
    await openTable(page);
    await expect(page.getByText(/not yet published/)).toBeVisible();
    await openSaveMenu(page);
    await page.getByRole('button', { name: /^Publish \(\d+\)…$/ }).click();

    const dialog = page.getByRole('dialog');
    await expect(dialog).toContainText(draftName);
    await dialog.getByRole('button', { name: /^Publish \d+$/ }).click();
    await expect(dialog).toBeHidden();

    await expect(await rowCell(page, draftName, 'draft_status')).toHaveText('');
    await version(page, 'Published').click();
    await rowCell(page, draftName, 'name');
  });
  test('An editor submits their draft for moderation from the table', async ({ browser }) => {
    const page = await signedInPage(browser, editor);
    await openTable(page);

    const scope = page.getByRole('group', { name: 'Actions shown' });
    await expect(scope.getByRole('button', { name: /^My actions/ })).toHaveAttribute('aria-pressed', 'true');
    await expect(page.getByRole('gridcell', { name: draftName, exact: true })).toHaveCount(0);
    await scope.getByRole('button', { name: /^All actions/ }).click();
    await expect((await rowCell(page, draftName, 'tasks')).getByRole('button', { name: 'Show' })).toBeVisible();
    await scope.getByRole('button', { name: /^My actions/ }).click();

    await (await rowCell(page, moderatedName, 'name')).dblclick();
    await page.keyboard.press('ControlOrMeta+A');
    await page.keyboard.type(submittedName);
    await page.keyboard.press('Enter');
    await page.getByRole('button', { name: 'Save drafts' }).click();
    await expect(await rowCell(page, submittedName, 'draft_status')).toHaveText('Draft');

    await openSaveMenu(page);
    await page.getByRole('button', { name: /^Submit for moderation \(\d+\)…$/ }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toContainText(submittedName);
    await dialog.getByRole('button', { name: /^Submit \d+ for moderation$/ }).click();
    await expect(dialog).toBeHidden();

    const status = await rowCell(page, submittedName, 'draft_status');
    await expect(status).toHaveText('Submitted for moderation');
    await status.getByText('Submitted for moderation').hover();
    await expect(page.locator('.MuiTooltip-popper')).toContainText('Open to cancel moderation');
    await page.context().close();
  });

  test('The moderator reviews and approves the submitted draft', async ({ browser }) => {
    const page = await signedInPage(browser, moderator);
    await openTable(page);
    const status = await rowCell(page, submittedName, 'draft_status');
    await status.getByText('Submitted for moderation').hover();
    await expect(page.locator('.MuiTooltip-popper')).toContainText('Review changes');

    await page.goto(`${listActionsPath}edit/${moderatedActionId}/`);
    const approve = page.getByRole('button', { name: /^Approve( and Publish)?$/ });
    if (!(await approve.isVisible())) {
      await page.locator('footer .w-dropdown__toggle').first().click();
    }
    await approve.click();
    await expect(page.locator('#main .messages li.success')).toBeVisible();
    await page.context().close();
  });

  test('The approved draft is the published version', async ({ browser }) => {
    const page = await signedInPage(browser, editor);
    await openTable(page);
    await expect(await rowCell(page, submittedName, 'draft_status')).toHaveText('');
    await version(page, 'Published').click();
    await rowCell(page, submittedName, 'name');
    await page.context().close();
  });
});
