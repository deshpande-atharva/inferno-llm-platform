import { expect, test, type Page } from "@playwright/test";
import { login, newChat, send } from "./helpers";

// Grading profile (ui_models=smart, gpu_fallback=none): classmates use the UI while a TA
// runs Artillery on /v1/chat (the fast pool). The UI must offer Smart only, always send
// model=smart, and on smart overload show the at-capacity countdown (never a Fast answer).
// /v1/me is the real stack's answer with ui_models/gpu_fallback patched in; the message
// POST is a stub, so the result does not depend on the local CPU. The gateway side (fast
// refused with 403, smart full -> 429 without touching fast) is in
// services/gateway/tests/test_ui_models.py.

async function smartOnly(page: Page) {
  await page.route("**/v1/me", async (route) => {
    const resp = await route.fetch();
    const me = await resp.json();
    me.ui_models = ["smart"];
    me.gpu_fallback = "none";
    me.models = [
      { id: "fast", available: true, reason: null, slots: 4 },
      { id: "smart", available: true, reason: null, slots: 4 },
    ];
    await route.fulfill({ response: resp, json: me });
  });
}

test.afterEach(async ({ page }) => {
  await page.evaluate(() => localStorage.removeItem("inferno.settings")).catch(() => {});
});

test("settings offers Smart only", async ({ page }) => {
  await smartOnly(page);
  await login(page, "bob");
  await page.goto("/settings/");
  await expect(page.getByTestId("model-smart")).toBeVisible();
  await expect(page.getByTestId("model-smart")).toHaveAttribute("aria-checked", "true");
  await expect(page.getByTestId("model-fast")).toHaveCount(0);
  await expect(page.getByText("runs on the Smart model only")).toBeVisible();
});

test("a saved Fast choice still sends smart; smart overload shows the capacity countdown", async ({ page }) => {
  await smartOnly(page);
  await login(page, "bob");
  // A browser that picked Fast before the grading deploy.
  await page.evaluate(() => localStorage.setItem("inferno.settings", JSON.stringify({ model: "fast" })));
  await page.goto("/chat/");
  await newChat(page);

  const sent: string[] = [];
  await page.route("**/v1/conversations/*/messages", (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    sent.push(route.request().postDataJSON().model);
    return route.fulfill({
      status: 429,
      headers: { "content-type": "application/json", "Retry-After": "6" },
      body: JSON.stringify({ error: "overloaded", limit: "overloaded", detail: "the service is at capacity", retry_after_s: 6 }),
    });
  });
  await send(page, "Smart-only check.");
  const notice = page.getByTestId("notice");
  await expect(notice).toHaveAttribute("data-kind", "overloaded");
  await expect(notice).toContainText("Inferno is at capacity");
  await expect(notice).not.toContainText("Fast");
  await expect(page.getByTestId("countdown")).toBeVisible();
  await expect(page.getByTestId("notice-retry")).toBeDisabled();
  await expect(page.getByTestId("notice-retry")).toContainText("Resend in");
  expect(sent).toEqual(["smart"]);
  // The timer ends -> resend is offered.
  await expect(page.getByTestId("notice-retry")).toBeEnabled({ timeout: 10_000 });
  await expect(page.getByTestId("notice-retry")).toHaveText("Resend now");
});
