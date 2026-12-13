"use client";

import { useState } from "react";

export interface Point {
  t: number; // ms
  v: number | null;
}

/** A 2px line of the last N polls, with a crosshair + value on hover.
 *  y from 0 to max(ceiling, data) so "0 busy" sits on the baseline. */
export function Sparkline({ points, ceiling, label, unit = "" }: { points: Point[]; ceiling?: number; label: string; unit?: string }) {
  const [hover, setHover] = useState<number | null>(null);
  const W = 200;
  const H = 40;
  const vals = points.map((p) => p.v ?? 0);
  const max = Math.max(1, ceiling ?? 0, ...vals);
  const n = points.length;
  if (n < 2) return <div className="h-10" aria-hidden />;
  const x = (i: number) => (i / (n - 1)) * W;
  const y = (v: number) => H - 2 - (v / max) * (H - 4);
  const d = points.map((p, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(p.v ?? 0).toFixed(1)}`).join(" ");
  const area = `${d} L${W},${H} L0,${H} Z`;
  const h = hover !== null ? points[hover] : null;
  return (
    <div className="relative">
      <svg
        viewBox={`0 0 ${W} ${H}`}
        preserveAspectRatio="none"
        className="h-10 w-full overflow-visible"
        role="img"
        aria-label={`${label}, last ${Math.round((points[n - 1]!.t - points[0]!.t) / 1000)} seconds`}
        onMouseMove={(e) => {
          const r = e.currentTarget.getBoundingClientRect();
          setHover(Math.max(0, Math.min(n - 1, Math.round(((e.clientX - r.left) / r.width) * (n - 1)))));
        }}
        onMouseLeave={() => setHover(null)}
      >
        {ceiling !== undefined && (
          <line x1="0" x2={W} y1={y(ceiling)} y2={y(ceiling)} stroke="var(--line-strong)" strokeDasharray="3 3" strokeWidth="1" vectorEffect="non-scaling-stroke" />
        )}
        <path d={area} fill="var(--ember)" opacity="0.08" />
        <path d={d} fill="none" stroke="var(--ember)" strokeWidth="2" strokeLinejoin="round" strokeLinecap="round" vectorEffect="non-scaling-stroke" />
        {hover !== null && (
          <>
            <line x1={x(hover)} x2={x(hover)} y1="0" y2={H} stroke="var(--ink-2)" strokeWidth="1" vectorEffect="non-scaling-stroke" />
            <circle cx={x(hover)} cy={y(vals[hover]!)} r="3.5" fill="var(--ember)" stroke="var(--card)" strokeWidth="2" vectorEffect="non-scaling-stroke" />
          </>
        )}
      </svg>
      {h && (
        <div className="num pointer-events-none absolute -top-8 rounded-md border border-line bg-card px-2 py-0.5 text-[11px] whitespace-nowrap shadow-card"
          style={{ left: `${(hover! / (n - 1)) * 100}%`, transform: "translateX(-50%)" }}>
          {h.v ?? "n/a"}{unit} <span className="text-muted">{Math.round((Date.now() - h.t) / 1000)}s ago</span>
        </div>
      )}
    </div>
  );
}
