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

/** Bar color: ember while plenty is left, amber when low, danger when empty. */
export function heat(m: Meter): "ok" | "low" | "empty" {
  const f = fraction(m);
  return f <= 0 ? "empty" : f < 0.25 ? "low" : "ok";
}

const FILL = { ok: "bg-ember", low: "bg-amber", empty: "bg-danger" };

export function Bar({ m, highlight = false, thin = false }: { m: Meter; highlight?: boolean; thin?: boolean }) {
  const f = fraction(m);
  return (
    <span
      className={`relative block overflow-hidden rounded-full bg-line ${thin ? "h-1" : "h-1.5"} ${highlight ? "ring-2 ring-ember/50" : ""}`}
      aria-hidden
    >
      <span
        className={`absolute inset-y-0 left-0 rounded-full ${FILL[heat(m)]} transition-[width] duration-700 ease-out`}
        style={{ width: `${Math.max(f > 0 ? 3 : 0, f * 100)}%` }}
      />
    </span>
  );
}

export function UsageDetails({ usage, tier, highlight }: { usage: Usage; tier: string; highlight?: MeterKey | null }) {
  return (
    <div className="space-y-3.5" data-testid="usage-details">
      {METERS.map(({ key, label }) => {
        const m = usage[key];
        const low = heat(m) !== "ok";
        return (
          <div key={key}>
            <div className="mb-1 flex items-baseline justify-between text-xs">
              <span className={`font-medium ${highlight === key ? "text-ember-ink" : "text-ink-2"}`}>{label}</span>
              <span className={`num ${low ? "text-amber" : "text-muted"}`} data-testid={`usage-${key}`}>
                {Math.max(0, m.remaining).toLocaleString()} / {m.limit.toLocaleString()}
                {m.remaining < 0 && <span className="text-danger"> ({m.remaining.toLocaleString()} owed)</span>}
              </span>
            </div>
            <Bar m={m} highlight={highlight === key} />
          </div>
        );
      })}
      <div className="flex items-baseline justify-between text-xs">
        <span className={`font-medium ${highlight === "concurrency" ? "text-ember-ink" : "text-ink-2"}`}>Answers at once</span>
        <span className="num text-muted">
          {usage.concurrency.limit - usage.concurrency.remaining} of {usage.concurrency.limit} in use
        </span>
      </div>
      <p className="border-t border-line pt-3 text-[11px] leading-relaxed text-muted">
        <span className="font-semibold text-ink-2">{tier}</span> tier. Limits are per minute and refill continuously, so
        there is no reset hour. Output is charged while it streams.
      </p>
    </div>
  );
}
