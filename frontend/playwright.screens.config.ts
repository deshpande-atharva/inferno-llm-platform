import { defineConfig } from "@playwright/test";

// Design review screenshots (not a test suite): 10 screens x desktop/mobile x light/dark,
// on the seeded demo account. `make shots` (SHOTS_ROUND=round3 by default) seeds,
// shoots and re-seeds -> results/ui/<round>/<project>-<screen>.png. Needs make up.
const baseURL = process.env.E2E_BASE_URL ?? "http://localhost:8080";
const desktop = { viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 };
const mobile = { viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, isMobile: true, hasTouch: true };

export default defineConfig({
  testDir: "./screens",
  timeout: 300_000,
  expect: { timeout: 60_000 },
  workers: 1,
  reporter: "list",
  use: { baseURL, timezoneId: "America/New_York", browserName: "chromium" },
  projects: [
    { name: "desktop-light", use: { ...desktop, colorScheme: "light" } },
    { name: "desktop-dark", use: { ...desktop, colorScheme: "dark" } },
    { name: "mobile-light", use: { ...mobile, colorScheme: "light" } },
    { name: "mobile-dark", use: { ...mobile, colorScheme: "dark" } },
  ],
});
