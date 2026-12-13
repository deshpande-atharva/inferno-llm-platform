"use client";

const STARTERS = [
  {
    title: "Explain how a token bucket rate limiter works",
    prompt: "Explain how a token bucket rate limiter works, with a small worked example.",
  },
  {
    title: "Draft a short status update for my team",
    prompt: "Draft a short, friendly status update for my team: we shipped the login page and are testing streaming.",
  },
  {
    title: "Write a Python function with tests",
    prompt: "Write a Python function that merges overlapping intervals, with three pytest tests.",
  },
];

export function EmptyState({ onPick }: { name?: string; onPick: (prompt: string) => void }) {
  return (
    <div className="mx-auto flex w-full max-w-[70ch] flex-1 flex-col justify-center px-4 py-12 sm:px-8" data-testid="empty-state">
      <h1 className="display text-2xl text-ink">What are we working on?</h1>
      <ul className="mt-8 border-t border-line" aria-label="Suggestions">
        {STARTERS.map(({ title, prompt }) => (
          <li key={title} className="border-b border-line">
            <button
              onClick={() => onPick(prompt)}
              className="w-full py-3 text-left text-base text-ink-2 transition-colors hover:text-ink"
            >
              {title}
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}
