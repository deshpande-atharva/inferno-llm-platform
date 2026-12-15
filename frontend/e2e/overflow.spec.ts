import { expect, test, type Page } from "@playwright/test";
import { idle, login, newChat, send } from "./helpers";

// Smart-pool overflow, deterministic: the message POST is answered by a stub
// (page.route), so the result does not depend on how busy the local CPU is.
// The real overflow (gateway: smart full -> fast, fallback_reason "full") is
// covered by services/gateway/tests/test_pools.py and, on a running stack, by
// scripts/acceptance_4users.py --overflow (6 users, 4 smart slots on AWS).
// Everything else (login, conversation create, /v1/me) is the real stack.

const MESSAGES = "**/v1/conversations/*/messages";

function sse(...events: object[]): string {
  return events.map((e) => `data: ${JSON.stringify(e)}\n\n`).join("");
}

async function stubMessages(page: Page, status: number, body: string, headers: Record<string, string> = {}) {
  await page.route(MESSAGES, (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    return route.fulfill({
      status,
      body,
      headers: { "content-type": status === 200 ? "text/event-stream" : "application/json", ...headers },
    });
  });
}

test.beforeEach(async ({ page }) => {
  await login(page, "bob");
  await newChat(page);
});

test("smart full: the answer comes from Fast and is labeled 'Smart busy - answered by Fast'", async ({ page }) => {
  await stubMessages(
    page,
    200,
    sse(
      { type: "delta", text: "Fast took this one." },
      {
        type: "done",
        output_tokens: 5,
        thinking_tokens: 0,
        ttft_ms: 900,
        total_ms: 1200,
        tokens_per_second: 10,
        model: "fast",
        fallback: true,
        fallback_reason: "full",
      },
    ),
  );
  await send(page, "Overflow check: answer in one sentence.");
  await idle(page, 30_000);
  const answer = page.getByTestId("assistant-message").last();
  await expect(answer).toContainText("Fast took this one.");
  const badge = answer.getByTestId("model-badge");
  await expect(badge).toHaveAttribute("data-model", "fast");
  await expect(badge).toHaveAttribute("data-fallback", "full");
  await expect(badge).toContainText("Smart busy - answered by Fast");
  await expect(page.getByTestId("notice")).toHaveCount(0); // no error card: it was answered
});

test("both pools full (admission 429): the capacity card, not a per-user limit", async ({ page }) => {
  await stubMessages(
    page,
    429,
    JSON.stringify({ error: "overloaded", limit: "overloaded", detail: "the service is at capacity", retry_after_s: 5 }),
    { "Retry-After": "5" },
  );
  await send(page, "Overflow check: both pools full.");
  const notice = page.getByTestId("notice");
  await expect(notice).toHaveAttribute("data-kind", "overloaded");
  await expect(notice).toContainText("Inferno is at capacity");
  await expect(notice).not.toContainText("limit");
});

test("per-user rate limit 429: the normal limit card, no fallback", async ({ page }) => {
  await stubMessages(
    page,
    429,
    JSON.stringify({ error: "rate_limited", limit: "rpm", tier: "pro", retry_after_s: 5 }),
    { "Retry-After": "5" },
  );
  await send(page, "Overflow check: my own limit.");
  const notice = page.getByTestId("notice");
  await expect(notice).toHaveAttribute("data-kind", "rate_limited");
  await expect(notice).toContainText(/You've reached your .* limit/);
  await expect(page.getByTestId("model-badge")).toHaveCount(0);
});
