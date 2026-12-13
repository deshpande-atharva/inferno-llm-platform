/**
 * Every way a gateway call can fail, as one typed value the UI designs a
 * state for. Sources: HTTP status + JSON body (+ Retry-After), SSE error
 * events in the middle of a stream, and fetch failures (network).
 * Body shapes: services/gateway/app/pipeline.py, routes.py, conversation_routes.py.
 */

export type ErrorKind =
  | "unauthorized" // 401: token expired / invalid -> refresh once, then sign in again
  | "forbidden" // 403: not an admin
  | "overloaded" // 429 limit=overloaded: global admission (the service is full)
  | "rate_limited" // 429 rpm | itpm | otpm | concurrency: this user's limit
  | "input_too_long" // 400: message (with history) over max_input_tokens
  | "max_tokens_too_large" // 400: max_tokens over max_output_tokens
  | "reserved_token" // 400 reserved_token_in_content: model control-token text
  | "blocked" // 400 (or stream error): safety filter
  | "client_history_rejected" // 400 (only /v1/chat)
  | "busy" // 409 conversation_busy: another turn is running
  | "not_found" // 404
  | "validation" // 422
  | "unavailable" // 503 store / auth / rate limiter / model pool (pool_unavailable) unavailable
  | "upstream" // 5xx from inference (or the ALB / CloudFront: 502, 504)
  | "network" // fetch failed: offline, DNS, connection reset
  | "unknown";

export type UserLimit = "rpm" | "itpm" | "otpm" | "concurrency";

export interface GatewayErrorInit {
  kind: ErrorKind;
  status: number; // 0 for network errors
  code?: string; // the body's "error" field
  detail?: string;
  retryAfterS?: number;
  limit?: string; // rate_limited: rpm | itpm | otpm | concurrency; input_too_long: number as string
  tier?: string;
  numericLimit?: number; // input_too_long / max_tokens_too_large
  requested?: number;
  layer?: string; // blocked: which safety layer
  reason?: string;
  token?: string; // reserved_token: which control token
  midStream?: boolean; // arrived as an SSE error event after text started
}

export class GatewayError extends Error {
  readonly kind: ErrorKind;
  readonly status: number;
  readonly code?: string;
  readonly detail?: string;
  readonly retryAfterS?: number;
  readonly limit?: string;
  readonly tier?: string;
  readonly numericLimit?: number;
  readonly requested?: number;
  readonly layer?: string;
  readonly reason?: string;
  readonly token?: string;
  readonly midStream: boolean;
  /** Date.now() when the error was created: countdowns are measured from here. */
  readonly at: number;

  constructor(init: GatewayErrorInit) {
    super(init.detail || init.code || init.kind);
    this.name = "GatewayError";
    this.kind = init.kind;
    this.status = init.status;
    this.code = init.code;
    this.detail = init.detail;
    this.retryAfterS = init.retryAfterS;
    this.limit = init.limit;
    this.tier = init.tier;
    this.numericLimit = init.numericLimit;
    this.requested = init.requested;
    this.layer = init.layer;
    this.reason = init.reason;
    this.token = init.token;
    this.midStream = init.midStream ?? false;
    this.at = Date.now();
  }

  /** True when trying the same request again later can succeed. */
  get retryable(): boolean {
    return ["overloaded", "rate_limited", "busy", "unavailable", "upstream", "network"].includes(this.kind);
  }

  /** True when the user must change the message (not just wait). */
  get needsEdit(): boolean {
    return ["input_too_long", "max_tokens_too_large", "reserved_token", "blocked"].includes(this.kind);
  }
}

type Body = Record<string, unknown>;

function str(v: unknown): string | undefined {
  return typeof v === "string" ? v : typeof v === "number" ? String(v) : undefined;
}

function num(v: unknown): number | undefined {
  const n = typeof v === "string" ? Number(v) : v;
  return typeof n === "number" && Number.isFinite(n) ? n : undefined;
}

/** Retry-After in seconds: delta-seconds or an HTTP date. */
export function parseRetryAfter(value: string | null | undefined, now = Date.now()): number | undefined {
  if (!value) return undefined;
  const trimmed = value.trim();
  if (/^\d+$/.test(trimmed)) return Number(trimmed);
  const date = Date.parse(trimmed);
  if (Number.isNaN(date)) return undefined;
  return Math.max(0, Math.ceil((date - now) / 1000));
}

function kindFor(status: number, code: string | undefined, body: Body): ErrorKind {
  switch (code) {
    case "overloaded":
      return "overloaded";
    case "rate_limited":
      return "rate_limited";
    case "input_too_long":
      return "input_too_long";
    case "max_tokens_too_large":
      return "max_tokens_too_large";
    case "reserved_token_in_content":
      return "reserved_token";
    case "blocked":
      return "blocked";
    case "client_history_rejected":
      return "client_history_rejected";
    case "conversation_busy":
      return "busy";
    case "not_found":
      return "not_found";
    case "store_unavailable":
    case "auth_unavailable":
    case "rate_limiter_unavailable":
    case "pool_unavailable":
      return "unavailable";
    case "unauthorized":
      return "unauthorized";
    case "forbidden":
      return "forbidden";
    case "upstream":
      return "upstream";
  }
  if (status === 401) return "unauthorized";
  if (status === 403) return "forbidden";
  if (status === 404) return "not_found";
  if (status === 409) return "busy";
  if (status === 422) return "validation";
  if (status === 429) return body.limit === "overloaded" ? "overloaded" : "rate_limited";
  if (status === 503 && !code) return "upstream";
  if (status >= 500) return status === 503 ? "unavailable" : "upstream";
  return "unknown";
}

function fromBody(status: number, body: Body, retryAfterS: number | undefined, midStream: boolean): GatewayError {
  const code = str(body.error);
  const kind = kindFor(status, code, body);
  const limit = body.limit;
  return new GatewayError({
    kind,
    status,
    code,
    detail: str(body.detail) ?? (typeof body.detail === "object" ? JSON.stringify(body.detail) : undefined),
    retryAfterS: retryAfterS ?? num(body.retry_after_s),
    limit: str(limit),
    tier: str(body.tier),
    numericLimit: typeof limit === "number" ? limit : undefined,
    requested: num(body.requested) ?? num(body.tokens),
    layer: str(body.layer),
    reason: str(body.reason),
    token: str(body.token),
    midStream,
  });
}

/** A non-2xx HTTP response -> GatewayError. Never throws. */
export async function errorFromResponse(resp: Response): Promise<GatewayError> {
  let body: Body = {};
  try {
    const text = await resp.text();
    if (text) {
      const parsed: unknown = JSON.parse(text);
      if (parsed && typeof parsed === "object") body = parsed as Body;
    }
  } catch {
    // Not JSON (an ALB / CloudFront HTML error page): status decides.
  }
  return fromBody(resp.status, body, parseRetryAfter(resp.headers.get("retry-after")), false);
}

/** An SSE {"type":"error",...} event -> GatewayError (status from the event). */
export function errorFromStreamEvent(event: Body): GatewayError {
  const code = str(event.error);
  const status = num(event.status) ?? (code === "blocked" ? 400 : code === "rate_limited" ? 429 : 502);
  return fromBody(status, event, undefined, true);
}

/** fetch() rejected (not an abort): offline, DNS, reset. */
export function networkError(cause?: unknown): GatewayError {
  return new GatewayError({
    kind: "network",
    status: 0,
    detail: cause instanceof Error ? cause.message : undefined,
  });
}

export function isAbort(e: unknown): boolean {
  return e instanceof DOMException ? e.name === "AbortError" : (e as { name?: string })?.name === "AbortError";
}
