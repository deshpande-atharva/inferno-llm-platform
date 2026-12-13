/**
 * The redirect URI regression (400 "redirect_uri is not registered" when the
 * UI was opened on 127.0.0.1 but only localhost was registered): the URI the
 * UI sends must be EXACTLY the one in config.json, whatever origin the page is
 * on, and the page must move to that origin before signing in. The dev issuer
 * builds its allow-list from these same files (services/dev_issuer tests
 * check that side), and the CDK stack writes config.json and Cognito's
 * callback URLs from one value (cdk/tests/test_web.py).
 */
import { readFileSync } from "node:fs";
import path from "node:path";
import { webcrypto } from "node:crypto";
import { AuthClient, type AuthDeps } from "@/lib/auth";
import { type RuntimeConfig, canonicalOrigin, canonicalRedirect } from "@/lib/config";

const PUBLIC = path.resolve(__dirname, "../public");
const readConfig = (name: string) => JSON.parse(readFileSync(path.join(PUBLIC, name), "utf8")) as RuntimeConfig;

function deps(origin: string): AuthDeps {
  const m = new Map<string, string>();
  return {
    fetch: (async () => new Response("{}")) as unknown as typeof fetch,
    storage: { getItem: (k) => m.get(k) ?? null, setItem: (k, v) => void m.set(k, v), removeItem: (k) => void m.delete(k) },
    now: () => 0,
    randomBytes: (n) => webcrypto.getRandomValues(new Uint8Array(n)),
    sha256: (d) => webcrypto.subtle.digest("SHA-256", d),
    origin,
  };
}

describe.each(["config.json", "config.dev.json"])("%s", (file) => {
  const config = readConfig(file);

  test("registers a callback and a login URI on one origin, trailing slash included", () => {
    expect(config.redirectUri).toMatch(/^https?:\/\/[^/]+\/callback\/$/);
    expect(config.logoutRedirectUri).toBe(canonicalOrigin(config) + "/login/");
  });

  test.each(["http://localhost:8080", "http://127.0.0.1:8080", "http://localhost:3000"])(
    "the generated redirect_uri is exactly config.redirectUri when the page is on %s",
    async (origin) => {
      const auth = new AuthClient(config, deps(origin));
      const url = new URL(await auth.beginLogin("/chat/"));
      expect(url.searchParams.get("redirect_uri")).toBe(config.redirectUri);
    },
  );

  test("sign-out returns to the registered login URI", () => {
    const auth = new AuthClient(config, deps("http://localhost:8080"));
    auth.useApiKey("k");
    expect(auth.signOut()).toBe(config.logoutRedirectUri);
  });
});

test("the alb build registers the origin make up prints", () => {
  expect(canonicalOrigin(readConfig("config.json"))).toBe("http://127.0.0.1:8080");
  expect(canonicalOrigin(readConfig("config.dev.json"))).toBe("http://localhost:3000");
});

test("a page on another origin moves to the canonical one, keeping path, query and hash", () => {
  const config = readConfig("config.json");
  const here = { origin: "http://localhost:8080", pathname: "/chat/", search: "?c=01AB", hash: "#m2" };
  expect(canonicalRedirect(config, here)).toBe("http://127.0.0.1:8080/chat/?c=01AB#m2");
  expect(canonicalRedirect(config, { ...here, origin: "http://127.0.0.1:8080" })).toBeNull();
});
