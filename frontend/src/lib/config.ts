/** Runtime config (public/config.json): the SAME build runs locally (dev
 *  issuer through the alb) and on CloudFront (Cognito Hosted UI); only this
 *  file differs, written by the CDK stack at deploy time. */
export interface RuntimeConfig {
  authorizeUrl: string;
  tokenUrl: string;
  logoutUrl: string;
  clientId: string;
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
