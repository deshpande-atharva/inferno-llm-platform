import { defineConfig, devices } from "@playwright/test";

// End-to-end on the LOCAL stack (make up): alb on :8080 serves the UI, /v1 and /idp.
// The host must be "localhost": the dev issuer only redirects to registered URIs.
const baseURL = process.env.E2E_BASE_URL ?? "http://localhost:8080";

export default defineConfig({
  testDir: "./e2e",
  timeout: 180_000,
  expect: { timeout: 30_000 },
  fullyParallel: false,
  workers: 1, // one CPU model and shared per-user rate limits: run in order
  retries: 0,
  reporter: [["list"], ["html", { open: "never" }]],
  use: {
    baseURL,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    viewport: { width: 1360, height: 860 },
    colorScheme: "light",
    timezoneId: "America/New_York",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"], viewport: { width: 1360, height: 860 } } }],
});
