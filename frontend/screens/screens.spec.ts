import { expect, type Page, test } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";
import { idle, login, send } from "../e2e/helpers";

const ROUND = process.env.SHOTS_ROUND ?? "round1";
const DIR = path.resolve(__dirname, "../../results/ui", ROUND);
const LONG_ID = path.resolve(__dirname, "../test-results/long-answer-conversation.txt");
const LONG_PROMPT =
  "Write a short Python function that checks whether a string is a palindrome, ignoring case and spaces. Then explain it in two sentences.";

async function shot(page: Page, name: string, fullPage = false) {
  fs.mkdirSync(DIR, { recursive: true });
  const project = test.info().project.name;
  await page.screenshot({ path: path.join(DIR, `${project}-${name}.png`), animations: "disabled", fullPage });
}

async function openNewChat(page: Page) {
  await page.goto("/chat/");
  await expect(page.getByTestId("empty-state")).toBeVisible();
}

test("chat screens", async ({ page }) => {
  await page.goto("/login/");
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
  await shot(page, "1-login");

  await login(page, "bob");
  await openNewChat(page);
  await shot(page, "2-empty-chat");

  // Streaming: a real answer, captured mid-stream, then stopped.
  await send(page, "Explain in two paragraphs why the sky is blue.");
  const answer = page.getByTestId("assistant-message").last();
  await expect.poll(async () => (await answer.innerText()).length, { timeout: 120_000 }).toBeGreaterThan(90);
  await shot(page, "3-streaming");
  await page.getByTestId("stop").click();
  await idle(page);

  // Long answer with code: generated once, reused by the other projects.
  const known = fs.existsSync(LONG_ID) ? fs.readFileSync(LONG_ID, "utf8").trim() : "";
  if (known) {
    await page.goto(`/chat/?c=${known}`);
  } else {
    await openNewChat(page);
    await send(page, LONG_PROMPT);
    await idle(page, 240_000);
    const id = new URL(page.url()).searchParams.get("c") ?? "";
    fs.mkdirSync(path.dirname(LONG_ID), { recursive: true });
    fs.writeFileSync(LONG_ID, id);
  }
  await expect(page.locator("pre code").first()).toBeVisible();
  await page.waitForTimeout(300);
  await shot(page, "4-long-answer");

  // Error card: the gateway's exact per-user 429 body, served by a route stub so
  // every theme/viewport gets the same card (the real 429 is in e2e/inferno.spec.ts).
  await openNewChat(page);
  await page.route("**/v1/conversations/*/messages", (route) =>
    route.fulfill({
      status: 429,
      contentType: "application/json",
      headers: { "retry-after": "17", "x-ratelimit-limit-requests": "30", "x-ratelimit-remaining-requests": "0" },
      body: JSON.stringify({
        error: "rate_limited", limit: "rpm", detail: "requests per minute", tier: "pro", retry_after_s: 17,
      }),
    }),
  );
  await send(page, "Summarize the plot of a novel you like in three sentences.");
  await expect(page.getByTestId("notice")).toBeVisible();
  await shot(page, "5-error");
  await page.unroute("**/v1/conversations/*/messages");

  await page.goto("/settings/");
  await expect(page.getByTestId("max-tokens-value")).toBeVisible();
  await shot(page, "6-settings", true);
});

test("admin screen", async ({ page }) => {
  await login(page, "admin");
  await page.goto("/admin/");
  await expect(page.getByTestId("user-table")).toBeVisible();
  await page.waitForTimeout(6_000);
  await shot(page, "7-admin", true);
});
