import type { Me, UsageNumbers } from "./types";

/** One meter: what the limit is and what is left (from x-ratelimit-* headers or GET /v1/me). */
export interface Meter {
  limit: number;
  remaining: number;
}

export interface Usage {
  requests: Meter;
  input_tokens: Meter;
  output_tokens: Meter;
  concurrency: Meter;
  /** Date.now() of the reading: the buckets refill continuously after it. */
  at: number;
  source: "headers" | "me";
}

const NAMES = ["requests", "input_tokens", "output_tokens", "concurrency"] as const;
type Name = (typeof NAMES)[number];

const HEADER = (kind: "limit" | "remaining", name: Name) => `x-ratelimit-${kind}-${name.replace("_", "-")}`;

/** x-ratelimit-{limit,remaining}-{requests,input-tokens,output-tokens,concurrency}.
 *  null when any is missing (limits off, Redis down). Remaining is AFTER this
 *  request's up-front charge; output tokens streamed by it are charged later. */
export function usageFromHeaders(headers: Headers, now = Date.now()): Usage | null {
  const out: Partial<Record<Name, Meter>> = {};
  for (const name of NAMES) {
    const limit = Number(headers.get(HEADER("limit", name)));
    const remaining = Number(headers.get(HEADER("remaining", name)));
    if (!headers.has(HEADER("limit", name)) || !Number.isFinite(limit) || !Number.isFinite(remaining)) return null;
    out[name] = { limit, remaining };
  }
  return { ...(out as Record<Name, Meter>), at: now, source: "headers" };
}

export function usageFromMe(me: Pick<Me, "limits" | "remaining">, now = Date.now()): Usage | null {
  if (!me.remaining) return null;
  const rem: UsageNumbers = me.remaining;
  const meter = (n: Name): Meter => ({ limit: me.limits[n], remaining: rem[n] });
  return {
    requests: meter("requests"),
    input_tokens: meter("input_tokens"),
    output_tokens: meter("output_tokens"),
    concurrency: meter("concurrency"),
    at: now,
    source: "me",
  };
}

/** Buckets refill continuously (capacity per 60 s). Estimate the meter now,
 *  so the UI does not show a stale "0 left" long after it refilled. */
export function refilled(m: Meter, elapsedMs: number): Meter {
  if (elapsedMs <= 0) return m;
  const add = (m.limit * elapsedMs) / 60000;
  return { limit: m.limit, remaining: Math.min(m.limit, Math.floor(m.remaining + add)) };
}

/** 0..1, how full the bucket is (debt shows as 0). */
export function fraction(m: Meter): number {
  if (m.limit <= 0) return 0;
  return Math.max(0, Math.min(1, m.remaining / m.limit));
}

/** Map a 429's limit name to the meter it concerns. */
export function meterForLimit(limit: string | undefined): Name | null {
  switch (limit) {
    case "rpm":
      return "requests";
    case "itpm":
      return "input_tokens";
    case "otpm":
      return "output_tokens";
    case "concurrency":
      return "concurrency";
    default:
      return null;
  }
}
