import { webcrypto } from "node:crypto";
import { AuthClient, type AuthDeps, b64url, decodeJwt, safeReturnTo } from "@/lib/auth";
import type { RuntimeConfig } from "@/lib/config";

const config: RuntimeConfig = {
  authorizeUrl: "/idp/authorize",
  tokenUrl: "/idp/token",
  logoutUrl: "/idp/logout",
  clientId: "inferno-web",
  redirectUri: "http://127.0.0.1:8080/callback/",
  logoutRedirectUri: "http://127.0.0.1:8080/login/",
  scope: "openid email",
  apiBase: "",
};

function fakeJwt(claims: object): string {
  const enc = (o: object) => b64url(new TextEncoder().encode(JSON.stringify(o)));
  return `${enc({ alg: "RS256", kid: "k" })}.${enc(claims)}.sig`;
}

function memoryStorage() {
  const m = new Map<string, string>();
  return {
    getItem: (k: string) => m.get(k) ?? null,
    setItem: (k: string, v: string) => void m.set(k, v),
    removeItem: (k: string) => void m.delete(k),
    map: m,
  };
}

function setup(fetchImpl: (url: string, init: RequestInit) => Promise<Response>) {
  let now = 1_800_000_000_000;
  const storage = memoryStorage();
  const calls: { url: string; body: URLSearchParams }[] = [];
  const deps: AuthDeps = {
    fetch: (async (url: string, init: RequestInit) => {
      calls.push({ url, body: new URLSearchParams(String(init.body)) });
      return fetchImpl(url, init);
    }) as typeof fetch,
    storage,
    now: () => now,
    randomBytes: (n) => webcrypto.getRandomValues(new Uint8Array(n)),
    sha256: (d) => webcrypto.subtle.digest("SHA-256", d),
    origin: "http://127.0.0.1:8080",
  };
  return { auth: new AuthClient(config, deps), storage, calls, tick: (ms: number) => (now += ms), nowMs: () => now };
}

const tokenResponse = (expSec: number, refresh = "r1") =>
  new Response(
    JSON.stringify({
      access_token: fakeJwt({ sub: "dev-alice", exp: expSec }),
      id_token: fakeJwt({ name: "Alice (free)", email: "alice@inferno.local", "cognito:username": "alice" }),
      refresh_token: refresh,
      expires_in: 900,
    }),
    { status: 200 },
  );

async function signIn(t: ReturnType<typeof setup>) {
  const url = new URL(await t.auth.beginLogin("/chat/?c=01ABC"));
  const state = url.searchParams.get("state")!;
  return t.auth.completeLogin(`http://127.0.0.1:8080/callback/?code=abc&state=${state}`);
}

test("authorize URL: PKCE S256, state, exact redirect_uri", async () => {
  const t = setup(async () => tokenResponse(0));
  const url = new URL(await t.auth.beginLogin("/chat/"));
  expect(url.origin + url.pathname).toBe("http://127.0.0.1:8080/idp/authorize");
  const p = url.searchParams;
  expect(p.get("response_type")).toBe("code");
  expect(p.get("code_challenge_method")).toBe("S256");
  expect(p.get("redirect_uri")).toBe("http://127.0.0.1:8080/callback/");
  expect(p.get("code_challenge")).toMatch(/^[A-Za-z0-9_-]{43}$/);
  const saved = JSON.parse(t.storage.map.get("inferno.pkce")!);
  const digest = await webcrypto.subtle.digest("SHA-256", new TextEncoder().encode(saved.verifier));
  expect(b64url(new Uint8Array(digest))).toBe(p.get("code_challenge"));
});

test("callback exchanges the code with the verifier and returns to the page", async () => {
  const t = setup(async () => tokenResponse(1_800_000_900));
  expect(await signIn(t)).toBe("/chat/?c=01ABC");
  const body = t.calls[0]!.body;
  expect(body.get("grant_type")).toBe("authorization_code");
  expect(body.get("code_verifier")).toMatch(/^[A-Za-z0-9_-]{43}$/);
  expect(body.get("redirect_uri")).toBe("http://127.0.0.1:8080/callback/");
  expect(t.auth.session()).toMatchObject({ kind: "oidc", refreshToken: "r1", name: "Alice (free)" });
  expect(t.storage.map.has("inferno.pkce")).toBe(false);
  expect(await t.auth.getToken()).toContain(".");
  expect(t.calls).toHaveLength(1); // fresh token: no refresh
});

test("state mismatch and provider errors are refused", async () => {
  const t = setup(async () => tokenResponse(0));
  await t.auth.beginLogin("/chat/");
  await expect(t.auth.completeLogin("http://127.0.0.1:8080/callback/?code=x&state=forged")).rejects.toMatchObject({
    reason: "state_mismatch",
  });
  await expect(t.auth.completeLogin("http://127.0.0.1:8080/callback/?error=access_denied")).rejects.toMatchObject({
    reason: "provider_error",
  });
  expect(t.calls).toHaveLength(0);
});

test("refresh near expiry; concurrent callers share one refresh", async () => {
  let n = 0;
  const t = setup(async () => tokenResponse(1_800_000_900 + 900 * n++));
  await signIn(t);
  t.tick(850_000); // 50 s before expiry: inside the early-refresh window
  const [a, b] = await Promise.all([t.auth.getToken(), t.auth.getToken()]);
  expect(a).toBe(b);
  expect(t.calls.map((c) => c.body.get("grant_type"))).toEqual(["authorization_code", "refresh_token"]);
});

test("failed refresh clears the session (sign in again)", async () => {
  let first = true;
  const t = setup(async () => {
    if (first) {
      first = false;
      return tokenResponse(1_800_000_900);
    }
    return new Response(JSON.stringify({ error: "invalid_grant" }), { status: 400 });
  });
  await signIn(t);
  expect(await t.auth.forceRefresh()).toBeNull();
  expect(t.auth.isSignedIn()).toBe(false);
});

test("api key session; sign-out URLs", async () => {
  const t = setup(async () => tokenResponse(1_800_000_900));
  t.auth.useApiKey("  inf_abc  ");
  expect(await t.auth.getToken()).toBe("inf_abc");
  expect(t.auth.signOut()).toBe("http://127.0.0.1:8080/login/");
  await signIn(t);
  const out = new URL(t.auth.signOut());
  expect(out.pathname).toBe("/idp/logout");
  expect(out.searchParams.get("logout_uri")).toBe("http://127.0.0.1:8080/login/");
  expect(t.auth.isSignedIn()).toBe(false);
});

test("return paths are same-origin only", () => {
  expect(safeReturnTo("/settings/")).toBe("/settings/");
  for (const bad of ["https://evil.test", "//evil.test", "/\\evil.test", "/login/", null, ""]) {
    expect(safeReturnTo(bad)).toBe("/chat/");
  }
});

test("decodeJwt is display-only and tolerant", () => {
  expect(decodeJwt(fakeJwt({ a: 1 }))).toEqual({ a: 1 });
  expect(decodeJwt("nope")).toBeNull();
});
