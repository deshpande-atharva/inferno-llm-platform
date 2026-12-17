import { expect, test } from "@playwright/test";
import { idle, login, newChat, send } from "./helpers";

// Phase 6: needs the smart pool (make up SMART=1). bob (pro tier) picks Smart in
// Settings, the answer carries the Smart badge, and the badge survives a reload
// (the gateway stores the model with the message).
test("pick Smart in Settings, answer is labeled Smart, label survives reload", async ({ page }) => {
  await login(page, "bob");
  await page.goto("/settings/");
  const smart = page.getByTestId("model-smart");
  await expect(smart).toBeVisible();
  test.skip(await smart.isDisabled(), "no smart pool on this stack: make up SMART=1");
  await smart.click();
  await expect(smart).toHaveAttribute("aria-checked", "true");

  try {
    await page.goto("/chat/");
    await newChat(page);
    await send(page, "Name two prime numbers greater than 10. One short sentence.");
    await idle(page);
    const badge = page.getByTestId("assistant-message").last().getByTestId("model-badge");
    await expect(badge).toHaveAttribute("data-model", /smart|fast/);
    // On a busy local CPU the smart pool may be full: then the badge must say so.
    const model = await badge.getAttribute("data-model");
    if (model === "fast") await expect(badge).toHaveAttribute("data-fallback", /.+/);
    else await expect(badge).toHaveText(/^Smart:/); // visible label, then the screen-reader hint

    await page.reload();
    await expect(page.getByTestId("assistant-message").last().getByTestId("model-badge")).toHaveAttribute(
      "data-model",
      model!,
    );
  } finally {
    // Leave bob on the default (no saved model) for the other specs.
    await page.evaluate(() => localStorage.removeItem("inferno.settings"));
  }
});

// The UI default: Smart where this deployment runs a smart pool, Fast otherwise
// (the fallback). API requests without a model field still go to fast.
test("default model: Smart when the smart pool exists, Fast otherwise", async ({ page }) => {
  await login(page, "alice");
  await page.evaluate(() => localStorage.removeItem("inferno.settings"));
  await page.goto("/settings/");
  const smart = page.getByTestId("model-smart");
  const fast = page.getByTestId("model-fast");
  await expect(smart).toBeVisible();
  if ((await fast.count()) === 0) {
    // Smart-only deployment (ui_models=smart, the grading profile): no Fast card at all.
    await expect(smart).toHaveAttribute("aria-checked", "true");
  } else if (await smart.isDisabled()) {
    await expect(fast).toHaveAttribute("aria-checked", "true");
    await expect(smart).toHaveAttribute("aria-checked", "false");
  } else {
    await expect(smart).toHaveAttribute("aria-checked", "true");
    await expect(fast).toHaveAttribute("aria-checked", "false");
  }
});
