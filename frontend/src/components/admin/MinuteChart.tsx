"use client";

import { useEffect, useRef, useState } from "react";
import type { AdminMinute } from "@/lib/types";

export const LIMIT_ORDER = ["rpm", "itpm", "otpm", "concurrency", "overloaded"] as const;
export const LIMIT_LABEL: Record<string, string> = {
  rpm: "requests / min",
  itpm: "input tokens / min",
  otpm: "output tokens / min",
  concurrency: "concurrency",
  overloaded: "overloaded (global)",
};

function rejectedOf(m: AdminMinute): number {
  return Object.values(m.rejected).reduce((a, b) => a + b, 0);
}

function niceMax(v: number): number {
  if (v <= 4) return 4;
  const p = 10 ** Math.floor(Math.log10(v));
  return [1, 2, 2.5, 5, 10].map((k) => k * p).find((c) => c >= v) ?? v;
}

/** Axis text is drawn at 1 SVG unit = 1 CSS px, so this is its real size. */
export const AXIS_FONT_PX = 11;
/** Room per time label ("12:45 PM" at 11 px is about 56 px, plus a gap). */
const LABEL_SLOT_PX = 96;

/** Which minutes get a time label: the latest always, then every `step`
 *  minutes back, with step from a fixed ladder so the spacing reads as
 *  clock time and never needs more than width / LABEL_SLOT_PX labels. */
export function labelIndexes(n: number, plotWidth: number): number[] {
  if (n <= 0) return [];
  const room = Math.max(1, Math.floor(plotWidth / LABEL_SLOT_PX));
  const step = [1, 5, 10, 15, 30, 60].find((k) => Math.ceil(n / k) <= room) ?? n;
  const out: number[] = [];
  for (let i = n - 1; i >= 0; i -= step) out.unshift(i);
  return out;
}

/** The element's content width, following resizes (640 until measured). */
function useWidth<T extends HTMLElement>(fallback: number) {
  const ref = useRef<T>(null);
  const [width, setWidth] = useState(fallback);
  useEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(([e]) => {
      const w = Math.round(e?.contentRect.width ?? 0);
      if (w > 0) setWidth(w);
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, width] as const;
}

function clock(t: number): string {
  return new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

/** Stacked bars per minute: admitted (neutral, bottom) + 429s (danger, top).
 *  Two series only; the 429 breakdown by limit is in the tooltip, the
 *  LimitBars list and the table view. */
export function MinuteChart({ minutes }: { minutes: AdminMinute[] }) {
  const [hover, setHover] = useState<number | null>(null);
  const [asTable, setAsTable] = useState(false);
  // The viewBox is the measured width, so text is never scaled below 11 px.
  const [box, W] = useWidth<HTMLDivElement>(640);
  const H = 180;
  const PAD = { l: 28, r: 4, t: 8, b: 22 };
  const totals = minutes.map((m) => m.admitted + rejectedOf(m));
  const max = niceMax(Math.max(0, ...totals));
  const n = Math.max(1, minutes.length);
  const slot = (W - PAD.l - PAD.r) / n;
  const bw = Math.max(4, Math.min(28, slot * 0.62));
  const y = (v: number) => PAD.t + (H - PAD.t - PAD.b) * (1 - v / max);
  const ticks = [0, max / 2, max];
  const hm = hover !== null ? minutes[hover] : undefined;
  const labelled = new Set(labelIndexes(minutes.length, W - PAD.l - PAD.r));

  return (
    <div>
      <div className="mb-3 flex flex-wrap items-center gap-x-5 gap-y-1 text-xs text-ink-2">
        <span className="flex items-center gap-1.5"><span className="h-2.5 w-2.5 rounded-sm bg-admitted" aria-hidden />Admitted</span>
        <span className="flex items-center gap-1.5"><span className="h-2.5 w-2.5 rounded-sm bg-rejected" aria-hidden />Rejected (429)</span>
        <button onClick={() => setAsTable((t) => !t)} className="ml-auto text-xs text-muted underline underline-offset-4 hover:text-ink">
          {asTable ? "Show chart" : "Show as table"}
        </button>
      </div>
      {asTable ? (
        <div className="quiet-scroll max-h-56 overflow-auto">
          <table className="num w-full text-xs">
            <thead className="text-left text-muted">
              <tr><th className="py-1 font-medium">Minute</th><th className="font-medium">Admitted</th>{LIMIT_ORDER.map((l) => <th key={l} className="font-medium">429 {l}</th>)}</tr>
            </thead>
            <tbody>
              {minutes.map((m) => (
                <tr key={m.t} className="border-t border-line">
                  <td className="py-1">{clock(m.t)}</td><td>{m.admitted}</td>
                  {LIMIT_ORDER.map((l) => <td key={l}>{m.rejected[l] ?? 0}</td>)}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="relative" ref={box}>
          <svg viewBox={`0 0 ${W} ${H}`} width={W} height={H} className="block w-full" role="img" aria-label={`Requests per minute, last ${minutes.length} minutes: admitted and rejected`} onMouseLeave={() => setHover(null)}>
            {ticks.map((t) => (
              <g key={t}>
                <line x1={PAD.l} x2={W - PAD.r} y1={y(t)} y2={y(t)} stroke="var(--line)" strokeWidth="1" />
                <text x={PAD.l - 6} y={y(t) + 3.5} textAnchor="end" className="num" fontSize={AXIS_FONT_PX} fill="var(--muted)">{Math.round(t)}</text>
              </g>
            ))}
            {minutes.map((m, i) => {
              const cx = PAD.l + slot * i + slot / 2;
              const rej = rejectedOf(m);
              const top = m.admitted + rej;
              const yA = y(m.admitted);
              const yT = y(top);
              const gap = m.admitted > 0 && rej > 0 ? 2 : 0;
              return (
                <g key={m.t}>
                  {/* Hit target: the whole column, wider than the bar. */}
                  <rect x={PAD.l + slot * i} y={PAD.t} width={slot} height={H - PAD.t - PAD.b} fill={hover === i ? "var(--paper-2)" : "transparent"} onMouseEnter={() => setHover(i)} />
                  {m.admitted > 0 && <Bar x={cx - bw / 2} y={yA} w={bw} h={y(0) - yA} fill="var(--series-admitted)" roundTop={rej === 0} />}
                  {rej > 0 && <Bar x={cx - bw / 2} y={yT} w={bw} h={yA - yT - gap} fill="var(--series-rejected)" roundTop />}
                  {labelled.has(i) && (
                    <text x={i === minutes.length - 1 ? W - PAD.r : cx} y={H - 6} textAnchor={i === minutes.length - 1 ? "end" : "middle"} className="num" fontSize={AXIS_FONT_PX} fill="var(--muted)">{clock(m.t)}</text>
                  )}
                </g>
              );
            })}
          </svg>
          {hm && hover !== null && (
            <div className="num pointer-events-none absolute top-0 z-10 min-w-40 rounded-md border border-line bg-card p-2 text-xs shadow-card"
              style={{ left: `${((PAD.l + slot * hover + slot / 2) / W) * 100}%`, transform: `translateX(${hover > n / 2 ? "-105%" : "5%"})` }}>
              <p className="mb-1 font-medium text-ink">{clock(hm.t)}</p>
              <p className="flex justify-between gap-4 text-ink-2"><span>Admitted</span><span>{hm.admitted}</span></p>
              <p className="flex justify-between gap-4 text-ink-2"><span>Rejected</span><span>{rejectedOf(hm)}</span></p>
              {LIMIT_ORDER.filter((l) => hm.rejected[l]).map((l) => (
                <p key={l} className="flex justify-between gap-4 pl-2 text-muted"><span>{l}</span><span>{hm.rejected[l]}</span></p>
              ))}
              <p className="mt-1 flex justify-between gap-4 border-t border-line pt-1 text-muted"><span>tokens in / out</span><span>{hm.input_tokens} / {hm.output_tokens}</span></p>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function Bar({ x, y, w, h, fill, roundTop }: { x: number; y: number; w: number; h: number; fill: string; roundTop: boolean }) {
  if (h <= 0) return null;
  const r = Math.min(4, w / 2, h);
  if (!roundTop) return <rect x={x} y={y} width={w} height={h} fill={fill} />;
  return <path d={`M${x},${y + h} V${y + r} Q${x},${y} ${x + r},${y} H${x + w - r} Q${x + w},${y} ${x + w},${y + r} V${y + h} Z`} fill={fill} />;
}

/** 429s by limit over the window: one hue (magnitude), every limit listed. */
export function LimitBars({ rejected }: { rejected: Record<string, number> }) {
  const max = Math.max(1, ...LIMIT_ORDER.map((l) => rejected[l] ?? 0));
  return (
    <ul className="space-y-3" aria-label="Rejections by limit">
      {LIMIT_ORDER.map((l) => {
        const v = rejected[l] ?? 0;
        return (
          <li key={l} data-testid={`limit-${l}`}>
            <div className="mb-1 flex justify-between text-xs">
              <span className="text-ink-2">{LIMIT_LABEL[l]}</span>
              <span className={`num ${v ? "text-ink" : "text-muted"}`}>{v}</span>
            </div>
            <span className="block h-1 overflow-hidden rounded-full bg-line">
              <span className="block h-full rounded-full bg-rejected transition-[width] duration-200" style={{ width: `${(v / max) * 100}%` }} />
            </span>
          </li>
        );
      })}
    </ul>
  );
}
