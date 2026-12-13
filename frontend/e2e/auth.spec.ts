import { expect, test } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";
import { login, PASSWORD } from "./helpers";

// Sign-in regressions on the BUILT site behind the alb (not `next dev`): the UI
// once sent redirect_uri = page origin + "/callback/", which the dev issuer
// refused ("redirect_uri is not registered") when the page was opened on
// 127.0.0.1 instead of localhost. Now config.json names THE redirect URI.
const CONFIG = JSON.parse(fs.readFileSync(path.resolve(__dirname, "../public/config.json"), "utf8")) as {
  redirectUri: string;
};
const CANONICAL = new URL(CONFIG.redirectUri).origin;

test("the target is the static export served by nginx, with the alb config", async ({ request }) => {
  // next dev has no /callback/index.html (pages are compiled on demand) and
  // serves config.dev.json as /config.json.
  const page = await request.get("/callback/index.html");
  expect(page.status(), "point E2E_BASE_URL at the alb (make up), not npm run dev").toBe(200);
  expect(await page.text()).toContain("<html");
  const served = await (await request.get("/config.json")).json();
  expect(served.redirectUri).toBe(CONFIG.redirectUri);
});

test("sign-in sends exactly the registered redirect_uri and lands on chat", async ({ page }) => {
  const authorize = page.waitForRequest((r) => r.url().includes("/idp/authorize"));
  await page.goto(CANONICAL + "/login/");
  await page.getByRole("button", { name: /Continue/ }).first().click();
  const req = await authorize;
  expect(new URL(req.url()).searchParams.get("redirect_uri")).toBe(CONFIG.redirectUri);
  await expect(page.locator("#username")).toBeVisible(); // the issuer's form, not a 400
  await page.locator("#username").fill("demo");
  await page.locator("#password").fill(PASSWORD);
  await page.locator("button[type=submit]").click();
  await page.waitForURL(CANONICAL + "/chat/");
  await expect(page.getByTestId("user-name")).toContainText("Sam Rivera");
});

test("opened on another host for the same machine, the UI moves to the canonical origin first", async ({ page }) => {
  const other = new URL(CANONICAL);
  other.hostname = other.hostname === "127.0.0.1" ? "localhost" : "127.0.0.1";
  await page.goto(other.origin + "/login/?next=%2Fsettings%2F");
  await page.waitForURL(CANONICAL + "/login/?next=%2Fsettings%2F");
  await login(page, "demo", "Sam Rivera"); // ends on /chat/ of the canonical origin
  expect(new URL(page.url()).origin).toBe(CANONICAL);
});
