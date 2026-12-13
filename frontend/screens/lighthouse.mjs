// Lighthouse on the static build (local stack up, UI on :8080): the login
// page, then chat, settings and admin logged in as admin; mobile and desktop.
// Node resolves imports next to the script, so copy it into a scratch dir:
//   mkdir -p /tmp/lh && cp frontend/screens/lighthouse.mjs /tmp/lh && cd /tmp/lh
//   npm init -y && npm i lighthouse@12 puppeteer-core@23
//   docker run --rm --network host --ipc=host -v /tmp/lh:/lh -w /lh \
//     mcr.microsoft.com/playwright:v1.66.0-noble node lighthouse.mjs /lh/out.json
import fs from "node:fs";
import puppeteer from "puppeteer-core";
import lighthouse from "lighthouse";
import desktopConfig from "lighthouse/core/config/desktop-config.js";

const BASE = "http://127.0.0.1:8080"; // canonical origin (public/config.json)
const exe = fs.readdirSync("/ms-playwright").filter((d) => d.startsWith("chromium-")).map((d) => `/ms-playwright/${d}/chrome-linux64/chrome`).find((p) => fs.existsSync(p));
const out = process.argv[2];
const results = [];

async function audit(page, path, label, formFactor) {
  const flags = { output: "json", onlyCategories: ["performance", "accessibility", "best-practices"], disableStorageReset: true, logLevel: "error" };
  const config = formFactor === "desktop" ? desktopConfig : undefined;
  const r = await lighthouse(BASE + path, flags, config, page);
  const c = r.lhr.categories;
  const row = { page: label, formFactor, performance: Math.round(c.performance.score * 100), accessibility: Math.round(c.accessibility.score * 100), bestPractices: Math.round(c["best-practices"].score * 100),
    fcp: r.lhr.audits["first-contentful-paint"].displayValue, lcp: r.lhr.audits["largest-contentful-paint"].displayValue, tbt: r.lhr.audits["total-blocking-time"].displayValue, cls: r.lhr.audits["cumulative-layout-shift"].displayValue,
    failing: Object.values(r.lhr.audits).filter((a) => a.score !== null && a.score < 0.9 && ["binary","numeric"].includes(a.scoreDisplayMode) && (c.accessibility.auditRefs.some(x=>x.id===a.id && x.weight>0) || c.performance.auditRefs.some(x=>x.id===a.id && x.weight>0))).map((a) => a.id) };
  results.push(row);
  console.log(JSON.stringify(row));
}

const browser = await puppeteer.launch({ executablePath: exe, args: ["--no-sandbox", "--disable-dev-shm-usage"] });
for (const ff of ["mobile", "desktop"]) {
  const page = await browser.newPage();
  await audit(page, "/login/", "login", ff);
  // Log in through the dev issuer so the chat, settings and admin pages render for real.
  await page.goto(BASE + "/login/");
  await page.waitForSelector("button");
  const [btn] = await page.$$("xpath/.//button[contains(., 'Continue')]");
  await Promise.all([page.waitForNavigation(), btn.click()]);
  await page.type("#username", "admin");
  await page.type("#password", "inferno-dev");
  await Promise.all([page.waitForFunction(() => location.pathname.startsWith("/chat"), { timeout: 30000 }), page.click("button[type=submit]")]);
  await new Promise((r) => setTimeout(r, 1500));
  for (const [p, l] of [["/chat/", "chat"], ["/settings/", "settings"], ["/admin/", "admin"]]) await audit(page, p, l, ff);
  await page.close();
}
await browser.close();
fs.writeFileSync(out, JSON.stringify(results, null, 2));
