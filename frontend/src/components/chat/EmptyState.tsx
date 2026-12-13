"use client";

import { BookOpen, Code2, PenLine } from "lucide-react";

const STARTERS = [
  {
    icon: BookOpen,
    kicker: "Explain",
    title: "How a token bucket rate limiter works",
    prompt: "Explain how a token bucket rate limiter works, with a small worked example.",
  },
  {
    icon: PenLine,
    kicker: "Draft",
    title: "A short status update for my team",
    prompt: "Draft a short, friendly status update for my team: we shipped the login page and are testing streaming.",
  },
  {
    icon: Code2,
    kicker: "Code",
    title: "A Python function with tests",
    prompt: "Write a Python function that merges overlapping intervals, with three pytest tests.",
  },
];

export function EmptyState({ name, onPick }: { name: string; onPick: (prompt: string) => void }) {
  const hour = new Date().getHours();
  const greeting = hour < 5 ? "Working late" : hour < 12 ? "Good morning" : hour < 18 ? "Good afternoon" : "Good evening";
  return (
    <div className="mx-auto flex w-full max-w-3xl flex-1 flex-col justify-center px-5 py-10 sm:px-8" data-testid="empty-state">
      <p className="num text-xs tracking-[0.18em] text-muted uppercase animate-rise">
        {greeting}, {name}
      </p>
      <h1 className="display mt-3 text-[2.4rem] leading-[1.1] font-[460] text-ink animate-rise sm:text-[3rem]">
        What are we working on<span className="text-ember">?</span>
      </h1>
      <div className="mt-10 grid gap-3 sm:grid-cols-3">
        {STARTERS.map(({ icon: Icon, kicker, title, prompt }, i) => (
          <button
            key={kicker}
            onClick={() => onPick(prompt)}
            className="group animate-rise rounded-xl border border-line bg-card p-4 text-left shadow-card transition hover:-translate-y-0.5 hover:border-line-strong"
            style={{ animationDelay: `${60 + i * 50}ms` }}
          >
            <span className="flex items-center gap-2 text-[11px] font-semibold tracking-wider text-muted uppercase">
              <Icon className="h-3.5 w-3.5 text-ember-ink" aria-hidden /> {kicker}
            </span>
            <span className="mt-2 block text-[15px] leading-snug text-ink">{title}</span>
          </button>
        ))}
      </div>
    </div>
  );
}
