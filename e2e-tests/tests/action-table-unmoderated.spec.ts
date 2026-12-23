import { expect, test, type Locator, type Page } from '@playwright/test';
import crypto from 'node:crypto';

/**
 * The action table of a plan without moderation, which saves straight to the published actions.
 *
 * The drafts, the version switch and the status column belong to moderated plans only
 * (`action-table.spec.ts`); here the table should work as it did before they were added. The test plan
 * has no moderation workflow in the E2E database.
 */

const listActionsPath = '/admin/actions/action/';
const actionTablePath = '/admin/actions/action-grid/';

const suffix = crypto.randomInt(10, 100000);
const actionName = `Table live ${suffix}`;
const editedName = `Table live ${suffix} edited`;
const taskName = `Table live task ${suffix}`;
const editedTaskName = `Table live task ${suffix} edited`;
const addedIdentifier = `TA${suffix}`;
const addedName = `Table added ${suffix}`;
const deletedName = `Table deleted ${suffix}`;
const movedName = `Table moved ${suffix}`;
const pastedName = `Table pasted ${suffix}`;
const duplicateIdentifier = `TL${suffix}`;
const addedTaskName = `Table added task ${suffix}`;

// Tall enough that the grid renders the new action's row without scrolling
test.use({ viewport: { width: 1600, height: 2400 } });

const openTable = async (page: Page) => {
  await page.goto(actionTablePath);
  await expect(page.getByRole('grid').first()).toBeVisible();
};

// A row is split over the pinned and the scrolling part of the grid; the row id joins them.
// The grid renders only the rows in view, so scroll it down until the row shows
const revealRow = async (page: Page, name: string) => {
  const nameCell = page.getByRole('gridcell', { name, exact: true });
  const viewport = page.locator('.ag-body-viewport').first();
  await viewport.evaluate((el) => el.scrollTo(el.scrollLeft, 0));
  await expect(async () => {
    if ((await nameCell.count()) === 0) {
      await viewport.evaluate((el) => el.scrollBy(0, 400));
    }
    await expect(nameCell).toBeVisible({ timeout: 500 });
  }).toPass();
  return nameCell;
};

const rowCell = async (page: Page, name: string, colId: string): Promise<Locator> => {
  const nameCell = await revealRow(page, name);
  const rowId = await nameCell.locator('xpath=ancestor::*[@row-id][1]').getAttribute('row-id');
  return page.locator(`.ag-row[row-id="${rowId}"] [col-id="${colId}"]`);
};

// The grid renders only the columns in view, so scroll it sideways until the column shows
const revealColumn = async (page: Page, colId: string) => {
  const viewport = page.locator('.ag-body-horizontal-scroll-viewport').first();
  await expect(async () => {
    if ((await page.locator(`.ag-header-cell[col-id="${colId}"]`).count()) === 0) {
      await viewport.evaluate((el) => el.scrollBy(400, 0));
    }
    await expect(page.locator(`.ag-header-cell[col-id="${colId}"]`)).toBeVisible({ timeout: 500 });
  }).toPass();
};

// Every column of the grid, scrolling it sideways to have each rendered in turn
const allColumnIds = async (page: Page): Promise<string[]> =>
  page.locator('.ag-body-horizontal-scroll-viewport').first().evaluate(async (viewport) => {
    const ids = new Set<string>();
    for (let left = 0; left <= viewport.scrollWidth; left += 300) {
      viewport.scrollLeft = left;
      await new Promise((resolve) => setTimeout(resolve, 100));
      document.querySelectorAll('.ag-header-cell[col-id]').forEach((h) => ids.add(h.getAttribute('col-id')!));
    }
    viewport.scrollLeft = 0;
    return [...ids];
  });

const contextMenu = async (page: Page, cell: Locator, item: string) => {
  await cell.click();
  await cell.click({ button: 'right' });
  await page.locator('.ag-menu-option').filter({ hasText: item }).click();
};

const save = async (page: Page) => {
  await page.getByRole('button', { name: 'Save changes' }).click();
  await expect(page.getByText('Changes saved successfully')).toBeVisible();
};

const typeInto = async (page: Page, cell: Locator, text: string) => {
  await cell.dblclick();
  await page.keyboard.press('ControlOrMeta+a');
  await page.keyboard.type(text);
  await page.keyboard.press('Enter');
};

const expectInActionList = async (page: Page, name: string, count = 1) => {
  await page.goto(listActionsPath);
  await expect(page.getByRole('link', { name, exact: true })).toHaveCount(count);
};

const createAction = async (page: Page, identifier: string, name: string) => {
  await page.goto(listActionsPath);
  await page.getByRole('link', { name: 'Add action' }).click();
  await page.getByRole('textbox', { name: 'Identifier' }).fill(identifier);
  await page.getByRole('textbox', { name: 'Name' }).fill(name);
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await page.waitForURL(listActionsPath);
};

test.describe('The action table without moderation', () => {
  test.describe.configure({ mode: 'serial', timeout: 60000 });

  test.beforeAll(async ({ browser }) => {
    const page = await browser.newPage({ storageState: 'playwright-state/user.json' });
    await page.goto('/admin/');
    await page.getByRole('button', { name: 'Settings', exact: true }).click();
    await page.getByRole('link', { name: 'Plan features', exact: true }).click();
    await expect(page.getByLabel('Moderation workflow'), 'the test plan should not be moderated').toHaveValue('');

    await page.goto(listActionsPath);
    await page.getByRole('link', { name: 'Add action' }).click();
    await page.getByRole('textbox', { name: 'Identifier' }).fill(`TL${suffix}`);
    await page.getByRole('textbox', { name: 'Name' }).fill(actionName);
    await page.getByRole('tab', { name: 'Tasks' }).click();
    await page.locator('#id_tasks-ADD').click();
    await page.locator('#id_tasks-0-name').fill(taskName);
    const dueAt = page.locator('#id_tasks-0-due_at');
    await dueAt.fill('2027-01-01');
    // The date picker opens shortly after the field takes focus and covers the fields below it
    const openDatePicker = page.locator('.xdsoft_datetimepicker:visible');
    await expect(openDatePicker).toHaveCount(1);
    await dueAt.blur();
    await expect(openDatePicker).toHaveCount(0);
    await page.getByRole('button', { name: 'Save', exact: true }).click();
    await page.waitForURL(listActionsPath);
    await createAction(page, `TX${suffix}`, deletedName);
    await createAction(page, `TM${suffix}`, movedName);
    await page.close();
  });

  test('The table has none of the moderation controls', async ({ page }) => {
    await openTable(page);

    await expect(page.getByText('Version:')).toHaveCount(0);
    await expect(page.getByRole('group', { name: /Status/ })).toHaveCount(0);
    const columns = await allColumnIds(page);
    expect(columns).not.toContain('draft_status');
    expect(columns).not.toContain('last_edited');
    expect(columns).toContain('tasks');

    await expect(page.getByRole('button', { name: 'Save changes' })).toBeDisabled();
    await expect(page.getByRole('button', { name: 'More save options' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Add action' })).toBeVisible();
    await expect(page.locator('.w-header').getByRole('button', { name: 'Export' })).toBeVisible();
  });

  test('The export keeps the default file name', async ({ page }) => {
    await openTable(page);
    await page.locator('.w-header').getByRole('button', { name: 'Export' }).click();
    const download = page.waitForEvent('download');
    await page.getByText('CSV Export', { exact: true }).click();
    expect((await download).suggestedFilename()).toBe('export.csv');
  });

  test('A saved edit is published right away', async ({ page }) => {
    await openTable(page);
    const name = await rowCell(page, actionName, 'name');
    await typeInto(page, name, editedName);
    await expect(name).toHaveClass(/cell-highlighted-changed/);

    await page.getByRole('button', { name: 'Save changes' }).click();
    await expect(page.getByText('Changes saved successfully')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Save changes' })).toBeDisabled();

    await expectInActionList(page, editedName);
    await openTable(page);
    await revealRow(page, editedName);
  });

  test('A task edited in the table is saved', async ({ page }) => {
    await openTable(page);
    await revealColumn(page, 'tasks');
    const tasks = await rowCell(page, editedName, 'tasks');
    await expect(tasks).toContainText('1 task');
    await tasks.getByRole('button', { name: 'Edit' }).click();

    const task = page.getByRole('gridcell', { name: taskName, exact: true });
    await typeInto(page, task, editedTaskName);
    await page.getByRole('button', { name: 'Save changes' }).click();
    await expect(page.getByText('Changes saved successfully')).toBeVisible();

    await page.goto(listActionsPath);
    await page.getByRole('link', { name: editedName, exact: true }).click();
    await page.getByRole('tab', { name: 'Tasks' }).click();
    await expect(page.locator('#id_tasks-0-name')).toHaveValue(editedTaskName);
  });

  test('An action added in the table is saved', async ({ page }) => {
    await openTable(page);
    await page.getByRole('button', { name: 'Add action' }).click();
    // The new row is the last one, the only one without a name
    await page.locator('.ag-body-viewport').first().evaluate((el) => el.scrollTo(0, el.scrollHeight));
    const newName = page
      .locator('.ag-pinned-left-cols-container .ag-row-last [col-id="name"]')
      .filter({ hasNotText: /\S/ });
    await expect(newName).toHaveCount(1);
    const rowId = await newName.locator('xpath=ancestor::*[@row-id][1]').getAttribute('row-id');
    const row = (colId: string) => page.locator(`.ag-row[row-id="${rowId}"] [col-id="${colId}"]`);
    await typeInto(page, row('identifier'), addedIdentifier);
    await typeInto(page, row('name'), addedName);
    await page.getByRole('button', { name: 'Save changes' }).click();
    await expect(page.getByText('Changes saved successfully')).toBeVisible();

    await expectInActionList(page, addedName);
  });

  test('A task added in the table is saved, and a deleted one is removed', async ({ page }) => {
    await openTable(page);
    await revealColumn(page, 'tasks');
    await (await rowCell(page, editedName, 'tasks')).getByRole('button', { name: 'Edit' }).click();
    await page.getByRole('button', { name: 'Add task' }).click();
    // The task grid sits in a full-width row of the action grid
    const taskGrid = page.locator('.ag-full-width-container .ag-root-wrapper');
    const newName = taskGrid.locator('.ag-pinned-left-cols-container [col-id="name"]').filter({ hasNotText: /\S/ });
    const rowId = await newName.locator('xpath=ancestor::*[@row-id][1]').getAttribute('row-id');
    await typeInto(page, newName, addedTaskName);
    await taskGrid.locator(`.ag-row[row-id="${rowId}"] [col-id="is_continuous"] input[type="checkbox"]`).check();
    await save(page);

    await openTable(page);
    await revealColumn(page, 'tasks');
    const tasks = await rowCell(page, editedName, 'tasks');
    await expect(tasks).toContainText('2 tasks');
    await tasks.getByRole('button', { name: 'Edit' }).click();
    await contextMenu(page, page.getByRole('gridcell', { name: addedTaskName, exact: true }), 'Delete');
    await expect(page.getByRole('gridcell', { name: addedTaskName, exact: true })).toHaveCount(0);
    await save(page);

    await openTable(page);
    await revealColumn(page, 'tasks');
    await expect(await rowCell(page, editedName, 'tasks')).toContainText('1 task');
  });

  test('An action deleted in the table is removed', async ({ page }) => {
    await openTable(page);
    await contextMenu(page, await revealRow(page, deletedName), 'Delete');
    await expect(page.getByRole('gridcell', { name: deletedName, exact: true })).toHaveCount(0);
    await save(page);

    await expectInActionList(page, deletedName, 0);
  });

  test('An action dragged above its neighbour keeps its place', async ({ page }) => {
    const pinnedName = (index: number) =>
      page.locator(`.ag-pinned-left-cols-container .ag-row[row-index="${index}"] [col-id="name"]`);
    const rowIndex = async (name: string) =>
      Number(await (await revealRow(page, name)).locator('xpath=ancestor::*[@row-index][1]').getAttribute('row-index'));

    await openTable(page);
    const index = await rowIndex(movedName);
    expect(index).toBeGreaterThan(0);
    const neighbour = await pinnedName(index - 1).innerText();
    const handle = (await rowCell(page, movedName, 'identifier')).locator('.ag-row-drag');
    await handle.scrollIntoViewIfNeeded();
    const start = await handle.boundingBox();
    const target = await pinnedName(index - 1).boundingBox();
    await page.mouse.move(start!.x + start!.width / 2, start!.y + start!.height / 2);
    await page.mouse.down();
    // A short first move starts the drag; the row then takes the place of the row it is over
    await page.mouse.move(start!.x + start!.width / 2, start!.y - 5, { steps: 5 });
    await page.mouse.move(start!.x + start!.width / 2, target!.y + target!.height / 2, { steps: 20 });
    await page.mouse.up();
    await expect(pinnedName(index - 1)).toHaveText(movedName);
    await save(page);

    await openTable(page);
    const after = await rowIndex(movedName);
    await expect(pinnedName(after + 1)).toHaveText(neighbour);
  });

  test('Text pasted into a cell is saved', async ({ page, context }) => {
    await context.grantPermissions(['clipboard-read', 'clipboard-write']);
    await openTable(page);
    await page.evaluate((text) => navigator.clipboard.writeText(text), pastedName);
    await (await rowCell(page, addedName, 'name')).click();
    await page.keyboard.press('ControlOrMeta+v');
    await expect(await rowCell(page, pastedName, 'name')).toBeVisible();
    await save(page);

    await expectInActionList(page, pastedName);
  });

  test('A value picked from a list is saved', async ({ page }) => {
    await openTable(page);
    await revealColumn(page, 'implementation_phase');
    const phase = await rowCell(page, editedName, 'implementation_phase');
    await phase.dblclick();
    await page.locator('.ag-popup-editor').getByRole('combobox').press('ArrowDown');
    const option = page.getByRole('option').last();
    const picked = (await option.innerText()).trim();
    await option.click();
    await page.keyboard.press('Enter');
    await expect(phase).toHaveText(picked);
    await save(page);

    await openTable(page);
    await revealColumn(page, 'implementation_phase');
    await expect(await rowCell(page, editedName, 'implementation_phase')).toHaveText(picked);
  });

  test('A column filter hides the rows that do not match', async ({ page }) => {
    await openTable(page);
    await revealRow(page, movedName);
    await page.locator('.ag-header-cell[col-id="name"] .ag-header-cell-filter-button').click();
    await page.locator('.ag-filter input[type="text"]').first().fill(editedName);
    await expect(page.getByRole('gridcell', { name: movedName, exact: true })).toHaveCount(0);
    await revealRow(page, editedName);
  });

  test('Saving over a newer change warns and asks to reload', async ({ browser, page }) => {
    await openTable(page);
    const other = await browser.newPage({ storageState: 'playwright-state/user.json' });
    await openTable(other);
    await typeInto(other, await rowCell(other, editedName, 'lead_paragraph'), `${editedName} elsewhere`);
    await save(other);
    await other.close();

    await typeInto(page, await rowCell(page, editedName, 'lead_paragraph'), `${editedName} here`);
    await page.getByRole('button', { name: 'Save changes' }).click();
    await expect(page.getByText(/changed by someone else since you opened them/)).toBeVisible();
    await expect(page.getByRole('button', { name: 'Reload' })).toBeVisible();
  });

  test('A refused save keeps the rows and the edit, and marks the cell', async ({ page }) => {
    await openTable(page);
    const identifier = await rowCell(page, movedName, 'identifier');
    await typeInto(page, identifier, duplicateIdentifier);
    await page.getByRole('button', { name: 'Save changes' }).click();
    await expect(page.getByRole('alert').filter({ hasText: /\S/ }).first()).toBeVisible();
    await expect(page.getByText('Changes saved successfully')).toHaveCount(0);
    await revealRow(page, movedName);
    await revealRow(page, editedName);
    await expect(identifier).toHaveText(duplicateIdentifier);
    await expect(identifier).toHaveClass(/cell-highlighted-error/);
  });
});
