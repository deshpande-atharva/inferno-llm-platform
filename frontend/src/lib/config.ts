/** Runtime config (public/config.json): the SAME build runs locally (dev
 *  issuer through the alb) and on CloudFront (Cognito Hosted UI); only this
 *  file differs, written by the CDK stack at deploy time. */
export interface RuntimeConfig {
  authorizeUrl: string;
  tokenUrl: string;
  logoutUrl: string;
  clientId: string;
  /** THE registered redirect URI (exact match at the issuer / Cognito). The
   *  UI never builds it from window.location: a different host (127.0.0.1 vs
   *  localhost) or a missing trailing slash would not be registered. */
  redirectUri: string;
  /** THE registered sign-out return URI (the login page). */
  logoutRedirectUri: string;
  scope: string;
  /** "" = same origin (the alb / CloudFront route /v1/* to the gateway). */
  apiBase: string;
  providerName?: string;
}

let cached: Promise<RuntimeConfig> | null = null;

export function loadConfig(fetchImpl: typeof fetch = fetch): Promise<RuntimeConfig> {
  if (!cached) {
    cached = fetchImpl("/config.json", { cache: "no-store" })
      .then((r) => {
        if (!r.ok) throw new Error(`config.json: HTTP ${r.status}`);
        return r.json() as Promise<RuntimeConfig>;
      })
      .catch((e) => {
        cached = null; // let the next call retry
        throw e;
      });
  }
  return cached;
}

/** Tests only. */
export function resetConfigCache(): void {
  cached = null;
}

/** Absolute URL for a config value that may be a path ("/idp/token"). */
export function absolute(url: string, origin = typeof window !== "undefined" ? window.location.origin : ""): string {
  return /^https?:\/\//.test(url) ? url : origin + url;
}

/** The origin the UI must run on: the redirect URI's. */
export function canonicalOrigin(config: Pick<RuntimeConfig, "redirectUri">): string {
  return new URL(config.redirectUri).origin;
}

/** Where to go when the page was opened on another origin (e.g. localhost
 *  instead of 127.0.0.1), so sign-in starts and ends on the SAME origin (the
 *  PKCE verifier lives in that origin's sessionStorage). null = already there. */
export function canonicalRedirect(
  config: Pick<RuntimeConfig, "redirectUri">,
  location: Pick<Location, "origin" | "pathname" | "search" | "hash">,
): string | null {
  const origin = canonicalOrigin(config);
  if (location.origin === origin) return null;
  return origin + location.pathname + location.search + location.hash;
}
