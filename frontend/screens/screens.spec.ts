import { expect, type Page, test } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";
import { idle, login, send } from "../e2e/helpers";

// Design review screenshots on the seeded demo account (make demo-seed first;
// `make shots` does both). Every screen x desktop/mobile x light/dark.
const ROUND = process.env.SHOTS_ROUND ?? "round4";
const DIR = path.resolve(__dirname, "../../results/ui", ROUND);
// Not test-results/: Playwright empties that folder when a run starts.
const IDS_FILE = path.resolve(__dirname, "../.cache/demo-conversations.json");

type DemoIds = Record<"code" | "cap" | "long" | "email" | "truncated" | "table" | "models", string>;

function demoIds(): DemoIds {
  if (!fs.existsSync(IDS_FILE)) throw new Error(`${IDS_FILE} missing: run make demo-seed first`);
  return JSON.parse(fs.readFileSync(IDS_FILE, "utf8")) as DemoIds;
}

async function shot(page: Page, name: string, fullPage = false) {
  fs.mkdirSync(DIR, { recursive: true });
  const project = test.info().project.name;
  // Nothing focused: a focus ring in a still image reads as a highlight.
  await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
  await page.screenshot({ path: path.join(DIR, `${project}-${name}.png`), animations: "disabled", fullPage });
}

async function openNewChat(page: Page) {
  await page.goto("/chat/");
  await expect(page.getByTestId("empty-state")).toBeVisible();
}

async function openConversation(page: Page, id: string) {
  await page.goto(`/chat/?c=${id}`);
  await expect(page.getByTestId("assistant-message").first()).toBeVisible();
  await page.waitForTimeout(400); // the lazy markdown chunk and highlighting
}

/** The bearer token the UI sends, so the spec can delete what it created. */
function captureToken(page: Page): () => string {
  let token = "";
  page.on("request", (req) => {
    const h = req.headers()["authorization"];
    if (h && req.url().includes("/v1/")) token = h;
  });
  return () => token;
}

test("chat screens", async ({ page }) => {
  const ids = demoIds();
  const token = captureToken(page);
  const created: string[] = [];
  const currentId = () => new URL(page.url()).searchParams.get("c") ?? "";

  await page.goto("/login/");
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
  await shot(page, "01-login");

  await login(page, "demo", "Sam Rivera");
  await openNewChat(page);
  await shot(page, "02-empty-chat");

  // Streaming: a real answer from the model, captured mid-stream, then stopped.
  // The sidebar shows the auto-title as soon as the stream opens.
  await send(page, "Explain in two paragraphs why the sky is blue at noon but red at sunset.");
  const answer = page.getByTestId("assistant-message").last();
  await expect.poll(async () => (await answer.innerText()).length, { timeout: 120_000 }).toBeGreaterThan(90);
  await shot(page, "03-streaming");
  created.push(currentId());
  await page.getByTestId("stop").click();
  await idle(page);

  await openConversation(page, ids.code);
  await shot(page, "04-code-answer");

  await openConversation(page, ids.long);
  await page.getByTestId("assistant-message").last().evaluate((el) => el.scrollIntoView({ block: "start" }));
  await page.waitForTimeout(200);
  await shot(page, "05-long-answer");

  await openConversation(page, ids.truncated);
  await shot(page, "06-truncated");

  await openConversation(page, ids.table);
  await shot(page, "07-table");

  // Phase 6: one answer per model badge state (seeded): Fast, Smart, Fast (Smart was busy).
  await openConversation(page, ids.models);
  await expect(page.getByTestId("model-badge")).toHaveCount(3);
  await expect(page.locator('[data-testid="model-badge"][data-fallback="full"]')).toBeVisible();
  await shot(page, "11-model-badges");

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
  await shot(page, "08-error");
  created.push(currentId());
  await page.unroute("**/v1/conversations/*/messages");

  await page.goto("/settings/");
  await expect(page.getByTestId("max-tokens-value")).toBeVisible();
  await shot(page, "09-settings", true);

  // Leave the demo account as seeded for the next project.
  for (const id of created.filter(Boolean)) {
    const resp = await page.request.delete(`/v1/conversations/${id}`, { headers: { authorization: token() } });
    expect([204, 404]).toContain(resp.status());
  }
});

test("admin screen", async ({ page, browser }) => {
  // Real traffic for the window: the trial tier allows 3 requests a minute, so
  // four short /v1/chat calls give admitted requests and one 429 by limit.
  const trial = await browser.newPage();
  const trialToken = captureToken(trial);
  await login(trial, "trial");
  for (let i = 0; i < 4; i++) {
    const resp = await trial.request.post("/v1/chat", {
      headers: { authorization: trialToken() },
      data: { messages: [{ role: "user", content: "Reply with one word: hello." }], max_tokens: 8 },
    });
    expect([200, 429]).toContain(resp.status());
  }
  await trial.close();

  await login(page, "admin");
  await page.goto("/admin/");
  await expect(page.getByTestId("user-table")).toBeVisible();
  await page.waitForTimeout(6_000);
  await shot(page, "10-admin", true);
});
