import { expect, type Page } from "@playwright/test";
import path from "node:path";

export const PASSWORD = "inferno-dev";
export const SHOTS = path.resolve(__dirname, "../../results/ui");

/** Log in through the real OIDC redirect: UI -> dev issuer -> /callback/ -> /chat/. */
export async function login(page: Page, user: string, displayName: string = user) {
  await page.goto("/login/");
  await page.getByRole("button", { name: /Continue/ }).first().click();
  await page.waitForURL(/\/idp\/authorize/);
  await page.locator("#username").fill(user);
  await page.locator("#password").fill(PASSWORD);
  await page.locator("button[type=submit]").click();
  await page.waitForURL(/\/chat\//);
  await expect(page.getByTestId("user-name")).toContainText(displayName, { ignoreCase: true });
}

export async function newChat(page: Page) {
  await page.getByTestId("new-chat").click();
  await expect(page.getByTestId("empty-state")).toBeVisible();
}

export async function send(page: Page, text: string) {
  const box = page.getByPlaceholder("Ask anything");
  await box.fill(text);
  await box.press("Enter");
}

/** Wait until no answer is streaming (Send is back). */
export async function idle(page: Page, timeout = 150_000) {
  await expect(page.getByTestId("stop")).toHaveCount(0, { timeout });
}

export async function shot(page: Page, name: string, fullPage = false) {
  // Entrance animations finish first, so nothing is caught mid-fade.
  await page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled", fullPage });
}
