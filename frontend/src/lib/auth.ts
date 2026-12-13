/**
 * Sign-in for the chat UI. Two kinds of session:
 *
 *  oidc     Authorization code + PKCE (S256) against the configured issuer:
 *           the dev issuer locally, the Cognito Hosted UI on AWS (same code;
 *           only config.json differs). The ACCESS token is sent to the gateway
 *           (auth_mode=jwt). It lives in memory only; the REFRESH token is in
 *           sessionStorage so a reload or a new page keeps the session until
 *           the tab closes. Trade-off (docs/REFERENCE_SPEC.md): script injected
 *           into this origin (XSS) could read it; the production alternative is
 *           an httpOnly cookie set by a small backend-for-frontend.
 *  api_key  An Inferno API key pasted on the login page (graders, admins
 *           with a key). Same storage trade-off.
 *
 * Everything the browser provides is injected (AuthDeps), so tests run
 * without a browser.
 */

import type { RuntimeConfig } from "./config";

export interface AuthDeps {
  fetch: typeof fetch;
  storage: Pick<Storage, "getItem" | "setItem" | "removeItem">;
  now: () => number;
  randomBytes: (n: number) => Uint8Array;
  sha256: (data: Uint8Array) => Promise<ArrayBuffer>;
  origin: string;
}

export function browserDeps(): AuthDeps {
  return {
    fetch: (...a) => fetch(...a),
    storage: window.sessionStorage,
    now: () => Date.now(),
    randomBytes: (n) => crypto.getRandomValues(new Uint8Array(n)),
    sha256: (data) => crypto.subtle.digest("SHA-256", data as BufferSource),
    origin: window.location.origin,
  };
}

const SESSION_KEY = "inferno.session";
const PKCE_KEY = "inferno.pkce";
/** Refresh this long before the access token expires. */
const EARLY_REFRESH_MS = 60_000;

export type Session =
  | { kind: "oidc"; refreshToken: string; name?: string; email?: string; username?: string }
  | { kind: "api_key"; key: string };

interface PkceState {
  verifier: string;
  state: string;
  returnTo: string;
  redirectUri: string;
}

export class AuthError extends Error {
  constructor(
    readonly reason: "state_mismatch" | "no_code" | "provider_error" | "token_exchange" | "no_session",
    message: string,
  ) {
    super(message);
    this.name = "AuthError";
  }
}

export function b64url(bytes: Uint8Array): string {
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/** Claims of a JWT, NOT verified (display only: name, email, exp). */
export function decodeJwt(token: string): Record<string, unknown> | null {
  const part = token.split(".")[1];
  if (!part) return null;
  try {
    const json = atob(part.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (part.length % 4)) % 4));
    const parsed: unknown = JSON.parse(json);
    return parsed && typeof parsed === "object" ? (parsed as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

/** Only same-origin paths may be returned to after sign-in (no open redirect). */
export function safeReturnTo(path: string | null | undefined): string {
  if (!path || !path.startsWith("/") || path.startsWith("//") || path.startsWith("/\\")) return "/chat/";
  if (path.startsWith("/login") || path.startsWith("/callback")) return "/chat/";
  return path;
}

export class AuthClient {
  private accessToken: string | null = null;
  private accessExpiresAt = 0;
  private refreshing: Promise<string | null> | null = null;

  constructor(
    private readonly config: RuntimeConfig,
    private readonly deps: AuthDeps,
  ) {}

  /** Exactly the registered URI from config.json, never derived from the page's origin. */
  get redirectUri(): string {
    return this.config.redirectUri;
  }

  session(): Session | null {
    const raw = this.deps.storage.getItem(SESSION_KEY);
    if (!raw) return null;
    try {
      const s = JSON.parse(raw) as Session;
      return s.kind === "oidc" || s.kind === "api_key" ? s : null;
    } catch {
      return null;
    }
  }

  isSignedIn(): boolean {
    return this.session() !== null;
  }

  private save(s: Session): void {
    this.deps.storage.setItem(SESSION_KEY, JSON.stringify(s));
  }

  /** Step 1: the URL to send the browser to (the issuer's sign-in page). */
  async beginLogin(returnTo: string): Promise<string> {
    const verifier = b64url(this.deps.randomBytes(32)); // 43 chars, RFC 7636 minimum
    const challenge = b64url(new Uint8Array(await this.deps.sha256(new TextEncoder().encode(verifier))));
    const state = b64url(this.deps.randomBytes(16));
    const pkce: PkceState = { verifier, state, returnTo: safeReturnTo(returnTo), redirectUri: this.redirectUri };
    this.deps.storage.setItem(PKCE_KEY, JSON.stringify(pkce));
    const params = new URLSearchParams({
      response_type: "code",
      client_id: this.config.clientId,
      redirect_uri: this.redirectUri,
      scope: this.config.scope,
      state,
      code_challenge: challenge,
      code_challenge_method: "S256",
    });
    return `${absoluteUrl(this.config.authorizeUrl, this.deps.origin)}?${params}`;
  }

  /** Step 2 (/callback): swap the code for tokens. Returns where to go next. */
  async completeLogin(callbackUrl: string): Promise<string> {
    const url = new URL(callbackUrl);
    const raw = this.deps.storage.getItem(PKCE_KEY);
    this.deps.storage.removeItem(PKCE_KEY); // single use, whatever happens next
    const providerError = url.searchParams.get("error");
    if (providerError) {
      throw new AuthError("provider_error", url.searchParams.get("error_description") || providerError);
    }
    const code = url.searchParams.get("code");
    if (!code) throw new AuthError("no_code", "The sign-in response had no code.");
    const pkce = raw ? (JSON.parse(raw) as PkceState) : null;
    if (!pkce || pkce.state !== url.searchParams.get("state")) {
      throw new AuthError("state_mismatch", "This sign-in link is stale or was not started here. Sign in again.");
    }
    const tokens = await this.tokenRequest({
      grant_type: "authorization_code",
      code,
      redirect_uri: pkce.redirectUri,
      code_verifier: pkce.verifier,
    });
    if (!tokens.refresh_token) throw new AuthError("token_exchange", "The issuer returned no refresh token.");
    const id = tokens.id_token ? decodeJwt(tokens.id_token) : null;
    this.save({
      kind: "oidc",
      refreshToken: tokens.refresh_token,
      name: typeof id?.name === "string" ? id.name : undefined,
      email: typeof id?.email === "string" ? id.email : undefined,
      username: typeof id?.["cognito:username"] === "string" ? (id["cognito:username"] as string) : undefined,
    });
    this.setAccess(tokens.access_token, tokens.expires_in);
    return pkce.returnTo;
  }

  useApiKey(key: string): void {
    this.accessToken = null;
    this.save({ kind: "api_key", key: key.trim() });
  }

  /** The bearer value for the gateway, refreshed when (nearly) expired.
   *  null = no session (or the refresh failed: sign in again). */
  async getToken(): Promise<string | null> {
    const s = this.session();
    if (!s) return null;
    if (s.kind === "api_key") return s.key;
    if (this.accessToken && this.deps.now() < this.accessExpiresAt - EARLY_REFRESH_MS) return this.accessToken;
    return this.refresh();
  }

  /** After a 401: the token was refused although it looked valid (issuer
   *  restarted, revoked). One refresh; null means sign in again. */
  async forceRefresh(): Promise<string | null> {
    const s = this.session();
    if (!s || s.kind === "api_key") return null;
    this.accessToken = null;
    return this.refresh();
  }

  private refresh(): Promise<string | null> {
    // Concurrent callers share one refresh request.
    if (!this.refreshing) {
      this.refreshing = this.doRefresh().finally(() => {
        this.refreshing = null;
      });
    }
    return this.refreshing;
  }

  private async doRefresh(): Promise<string | null> {
    const s = this.session();
    if (!s || s.kind !== "oidc") return null;
    try {
      const tokens = await this.tokenRequest({ grant_type: "refresh_token", refresh_token: s.refreshToken });
      if (tokens.refresh_token && tokens.refresh_token !== s.refreshToken) {
        this.save({ ...s, refreshToken: tokens.refresh_token }); // rotation, if the issuer does it
      }
      this.setAccess(tokens.access_token, tokens.expires_in);
      return this.accessToken;
    } catch {
      this.clear();
      return null;
    }
  }

  private setAccess(token: string, expiresIn: number | undefined): void {
    this.accessToken = token;
    const exp = decodeJwt(token)?.exp;
    this.accessExpiresAt =
      typeof exp === "number" ? exp * 1000 : this.deps.now() + (expiresIn ?? 300) * 1000;
  }

  private async tokenRequest(fields: Record<string, string>): Promise<TokenResponse> {
    let resp: Response;
    try {
      resp = await this.deps.fetch(absoluteUrl(this.config.tokenUrl, this.deps.origin), {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({ client_id: this.config.clientId, ...fields }).toString(),
      });
    } catch (e) {
      throw new AuthError("token_exchange", `Could not reach the sign-in service (${(e as Error).message}).`);
    }
    const body = (await resp.json().catch(() => ({}))) as Partial<TokenResponse> & {
      error?: string;
      error_description?: string;
    };
    if (!resp.ok || !body.access_token) {
      throw new AuthError("token_exchange", body.error_description || body.error || `HTTP ${resp.status}`);
    }
    return body as TokenResponse;
  }

  clear(): void {
    this.accessToken = null;
    this.accessExpiresAt = 0;
    this.deps.storage.removeItem(SESSION_KEY);
  }

  /** Forget the session; returns the URL to visit next (the issuer's logout
   *  for oidc, so its own session ends too; the login page for api keys). */
  signOut(): string {
    const s = this.session();
    this.clear();
    const loginPage = this.config.logoutRedirectUri;
    if (s?.kind !== "oidc" || !this.config.logoutUrl) return loginPage;
    const params = new URLSearchParams({ client_id: this.config.clientId, logout_uri: loginPage });
    return `${absoluteUrl(this.config.logoutUrl, this.deps.origin)}?${params}`;
  }
}

interface TokenResponse {
  access_token: string;
  id_token?: string;
  refresh_token?: string;
  expires_in?: number;
  token_type?: string;
}

function absoluteUrl(url: string, origin: string): string {
  return /^https?:\/\//.test(url) ? url : origin + url;
}
