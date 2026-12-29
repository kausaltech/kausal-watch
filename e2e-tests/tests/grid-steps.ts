import { expect, test, type Locator, type Page } from '@playwright/test';

/**
 * Steps in the AG Grid tables that check their outcome and redo themselves once or twice.
 *
 * Right after a change the grid can drop a double click, close an editor it has just opened or ignore
 * a click on Save. A person does not act that fast, but a test does. Each retry is reported as a
 * warning annotation, so that flakiness stays visible in the test report.
 */

const ATTEMPTS = 3;

const retrying = async (what: string, step: () => Promise<void>) => {
  for (let attempt = 1; ; attempt++) {
    try {
      await step();
      return;
    } catch (error) {
      if (attempt >= ATTEMPTS) {
        throw error;
      }
      const description = `${what} did not take on attempt ${attempt}; retrying`;
      test.info().annotations.push({ type: 'warning', description });
      console.warn(description);
    }
  }
};

export const cellEditor = (page: Page) =>
  page.locator('.ag-cell-inline-editing, .ag-popup-editor').locator('input, textarea').first();

export const startEditing = async (page: Page, cell: Locator) =>
  retrying('Double click to edit a cell', async () => {
    await cell.dblclick();
    await expect(cellEditor(page)).toBeFocused({ timeout: 2000 });
  });

export const typeInto = async (page: Page, cell: Locator, text: string) =>
  retrying('Typing into a cell', async () => {
    await startEditing(page, cell);
    await cellEditor(page).fill(text, { timeout: 2000 });
    await cellEditor(page).press('Enter', { timeout: 2000 });
    await expect(cellEditor(page)).toHaveCount(0, { timeout: 2000 });
  });

const isMutation = (postData: string | null) => /"query":"\s*mutation\b/.test(postData ?? '');

// Clicks the save button until the save request goes out; a click that sent one is never repeated
export const clickSave = async (page: Page, name: string) =>
  retrying(`Clicking ${name}`, async () => {
    const sent = page.waitForRequest((request) => isMutation(request.postData()), { timeout: 3000 });
    sent.catch(() => undefined);
    await page.getByRole('button', { name }).click();
    await sent;
  });
