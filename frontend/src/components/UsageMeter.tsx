"use client";

import { useEffect, useState } from "react";
import { type Meter, type Usage, fraction, refilled } from "@/lib/usage";

export const METERS = [
  { key: "requests", label: "Requests", short: "Req" },
  { key: "input_tokens", label: "Input tokens", short: "In" },
  { key: "output_tokens", label: "Output tokens", short: "Out" },
] as const;

export type MeterKey = (typeof METERS)[number]["key"] | "concurrency";

/** The reading, refilled to now (buckets refill continuously over 60 s). */
export function useLiveUsage(usage: Usage | null): Usage | null {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, []);
  if (!usage) return null;
  const dt = now - usage.at;
  return {
    ...usage,
    requests: refilled(usage.requests, dt),
    input_tokens: refilled(usage.input_tokens, dt),
    output_tokens: refilled(usage.output_tokens, dt),
  };
}

/** How full a bucket is, for the text (the bar itself never changes color). */
export function heat(m: Meter): "ok" | "low" | "empty" {
  const f = fraction(m);
  return f <= 0 ? "empty" : f < 0.25 ? "low" : "ok";
}

/** A neutral bar: what is left of one limit. Same color at every level. */
export function Bar({ m, thin = false }: { m: Meter; highlight?: boolean; thin?: boolean }) {
  const f = fraction(m);
  return (
    <span className={`relative block overflow-hidden rounded-full bg-line ${thin ? "h-0.5" : "h-1"}`} aria-hidden>
      <span
        className="absolute inset-y-0 left-0 rounded-full bg-ink-2 transition-[width] duration-200 ease-out"
        style={{ width: `${Math.max(0, f * 100)}%` }}
      />
    </span>
  );
}

export function UsageDetails({ usage, tier, highlight }: { usage: Usage; tier: string; highlight?: MeterKey | null }) {
  return (
    <div className="space-y-4" data-testid="usage-details">
      {METERS.map(({ key, label }) => {
        const m = usage[key];
        const low = heat(m) !== "ok";
        return (
          <div key={key}>
            <div className="mb-2 flex items-baseline justify-between text-sm">
              <span className={highlight === key ? "font-medium text-ink" : "text-ink-2"}>{label}</span>
              <span className={`num text-xs ${low ? "text-ink" : "text-muted"}`} data-testid={`usage-${key}`}>
                {Math.max(0, m.remaining).toLocaleString()} / {m.limit.toLocaleString()}
                {m.remaining < 0 && <span> ({m.remaining.toLocaleString()} owed)</span>}
              </span>
            </div>
            <Bar m={m} />
          </div>
        );
      })}
      <div className="flex items-baseline justify-between text-sm">
        <span className={highlight === "concurrency" ? "font-medium text-ink" : "text-ink-2"}>Answers at once</span>
        <span className="num text-xs text-muted">
          {usage.concurrency.limit - usage.concurrency.remaining} of {usage.concurrency.limit} in use
        </span>
      </div>
      <p className="border-t border-line pt-3 text-xs text-muted">
        {tier[0]?.toUpperCase() + tier.slice(1)} tier. Limits refill continuously over a minute.
      </p>
    </div>
  );
}
