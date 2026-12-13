"use client";

import { useEffect, useRef, useState } from "react";
import { METERS, type MeterKey, Bar, UsageDetails, useLiveUsage } from "@/components/UsageMeter";
import { fraction } from "@/lib/usage";
import { useInferno } from "@/lib/session";

/** Compact meter in the chat header; the popover explains each limit. */
export function HeaderUsage({ highlight = null }: { highlight?: MeterKey | null }) {
  const { usage, me } = useInferno();
  const live = useLiveUsage(usage);
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent | KeyboardEvent) => {
      if (e instanceof KeyboardEvent ? e.key === "Escape" : !box.current?.contains(e.target as Node)) setOpen(false);
    };
    window.addEventListener("mousedown", close);
    window.addEventListener("keydown", close);
    return () => {
      window.removeEventListener("mousedown", close);
      window.removeEventListener("keydown", close);
    };
  }, [open]);

  if (!live || !me) return null;
  const tightest = METERS.map(({ key }) => live[key]).reduce((a, b) => (fraction(b) < fraction(a) ? b : a));
  return (
    <div ref={box} className="relative">
      <button
        onClick={() => setOpen((o) => !o)}
        className="flex h-8 items-center gap-2 rounded-md px-2 transition-colors hover:bg-paper-2"
        aria-expanded={open}
        aria-label="Usage this minute"
        data-testid="usage-meter"
      >
        <span className="text-sm text-muted">Usage</span>
        {/* One bar: the limit with the least left. The popover lists them all. */}
        <span className="block w-10">
          <Bar m={tightest} />
        </span>
      </button>
      {open && (
        <div className="absolute right-0 z-30 mt-2 w-72 animate-fade rounded-xl border border-line bg-card p-4 shadow-card">
          <p className="mb-4 text-base font-medium">Usage this minute</p>
          <UsageDetails usage={live} tier={me.tier} highlight={highlight} />
        </div>
      )}
    </div>
  );
}
