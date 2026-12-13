import { expect, test } from "@playwright/test";
import { idle, login, newChat, send, shot } from "./helpers";

// Each test uses its own dev user so per-user rate limits do not interfere:
// alice (free) chats, bob (pro) stops a stream, trial (rpm 3) hits a 429, admin
// opens the control room.

test("log in, empty chat, streamed answer, refresh keeps history", async ({ page }) => {
  await page.goto("/login/");
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
  await shot(page, "01-login");

  await login(page, "alice");
  await newChat(page);
  await shot(page, "02-empty-chat");

  await send(page, "In three short paragraphs, explain how a pottery kiln reaches its temperature.");
  await expect(page.getByTestId("user-message").last()).toContainText("pottery kiln");
  const answer = page.getByTestId("assistant-message").last();

  // Streaming: the Stop button is up and text arrives in pieces before the end.
  await expect(page.getByTestId("stop")).toBeVisible();
  await expect.poll(async () => (await answer.innerText()).length, { timeout: 90_000 }).toBeGreaterThan(60);
  await expect(page.getByTestId("stop")).toBeVisible(); // still streaming after the first text
  await shot(page, "03-streaming");
  await idle(page);
  const finalText = (await answer.innerText()).trim();
  expect(finalText.length).toBeGreaterThan(60);

  // The conversation is server-side: a reload (new JS state, same session) shows it.
  await expect(page).toHaveURL(/[?&]c=/);
  await page.reload();
  await expect(page.getByTestId("user-message").last()).toContainText("pottery kiln");
  await expect(page.getByTestId("assistant-message").last()).toContainText(finalText.slice(0, 30));
});

test("stop aborts the stream and keeps what arrived", async ({ page }) => {
  await login(page, "bob");
  await newChat(page);
  await send(page, "Write a long, detailed essay about the history of ceramics, at least ten paragraphs.");
  const answer = page.getByTestId("assistant-message").last();
  await expect.poll(async () => (await answer.innerText()).length, { timeout: 90_000 }).toBeGreaterThan(20);
  await page.getByTestId("stop").click();
  await expect(page.getByTestId("truncated-badge").last()).toContainText("Stopped");
  await expect(page.getByTestId("send")).toBeVisible();
  const kept = (await answer.innerText()).length;
  expect(kept).toBeGreaterThan(20);
});

test("per-user 429 shows which limit and a live countdown", async ({ page }) => {
  await login(page, "trial"); // trial tier: 3 requests per minute
  await newChat(page);
  const notice = page.getByTestId("notice");
  for (let i = 0; i < 6 && (await notice.count()) === 0; i++) {
    await send(page, `Reply with just the number ${i + 1}.`);
    await expect(page.getByTestId("stop").or(notice)).toHaveCount(1, { timeout: 30_000 }).catch(() => {});
    await idle(page);
  }
  await expect(notice).toHaveAttribute("data-kind", "rate_limited");
  await expect(notice).toContainText(/request/i);
  const countdown = page.getByTestId("countdown");
  await expect(countdown).toBeVisible();
  const first = Number((await countdown.innerText()).replace(/\D/g, ""));
  await page.waitForTimeout(2_200);
  const later = Number((await countdown.innerText()).replace(/\D/g, ""));
  expect(first).toBeGreaterThan(0);
  expect(later).toBeLessThan(first);
  await shot(page, "04-error-rate-limited");
});

test("admin control room shows live gauges and per-user usage", async ({ page }) => {
  await login(page, "admin");
  await page.getByRole("link", { name: "Admin" }).click();
  await expect(page.getByRole("heading", { name: "Control room" })).toBeVisible();
  await expect(page.getByTestId("tile-slots")).toBeVisible();
  await expect(page.getByTestId("user-table")).toBeVisible();
  await page.waitForTimeout(6_000); // a few polls for the sparklines
  await shot(page, "05-admin", true);
});

test("a non-admin is refused the admin page", async ({ page }) => {
  await login(page, "alice");
  await page.goto("/admin/");
  await expect(page.getByText("This room is for operators")).toBeVisible();
  await expect(page.getByTestId("tile-slots")).toHaveCount(0);
});
