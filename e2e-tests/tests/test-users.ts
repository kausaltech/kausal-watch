import { expect, type Browser, type Page } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import playwrightConfig from '../playwright.config.js';

const CREATE_TEST_USER = `
  mutation CreateTestUser($input: TestUserInput!) {
    testMode {
      createTestUser(input: $input) {
        ... on User { id }
        ... on OperationInfo { messages { message } }
      }
    }
  }
`;

export type ContactRole = 'EDITOR' | 'MODERATOR';

export type TestUser = { email: string; password: string };

/** Create a user who is a contact person of the given action, in the given role. */
export const createContactPerson = async (actionId: string, contactRole: ContactRole): Promise<TestUser> => {
  const email = `${randomUUID()}@example.com`;
  const password = randomUUID();
  const response = await fetch(`${playwrightConfig.use?.baseURL}/v1/graphql/`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      query: CREATE_TEST_USER,
      variables: {
        input: {
          email,
          password,
          roles: [{ kind: 'ACTION_CONTACT', targetId: actionId, contactRole }],
        },
      },
    }),
  });
  const body = await response.json();
  if (body.errors) {
    throw new Error(JSON.stringify(body.errors));
  }
  const result = body.data.testMode.createTestUser;
  if (result.messages) {
    throw new Error(JSON.stringify(result.messages));
  }
  return { email, password };
};

/** Open a page in a browser context of its own, signed in as the user. */
export const signedInPage = async (browser: Browser, user: TestUser): Promise<Page> => {
  const context = await browser.newContext({
    baseURL: playwrightConfig.use?.baseURL,
    viewport: { width: 1600, height: 2400 },
    storageState: { cookies: [], origins: [] },
  });
  const page = await context.newPage();
  await page.goto('/admin/login/');
  await page.getByLabel('Email address').fill(user.email);
  await page.getByRole('button', { name: 'Sign in' }).click();
  const passwordField = page.getByLabel('Password');
  await expect(passwordField).toBeVisible();
  await passwordField.fill(user.password);
  await page.getByRole('button', { name: 'Sign in' }).click();
  await page.waitForURL('/admin/');
  return page;
};
