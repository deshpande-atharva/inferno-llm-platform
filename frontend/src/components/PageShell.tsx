"use client";

import { ArrowLeft } from "lucide-react";
import Link from "next/link";
import { ThemeToggle } from "./ThemeToggle";
import { Wordmark } from "./Wordmark";

/** Header + centered column for the secondary pages (settings, admin). */
export function PageShell({ title, kicker, wide = false, children, right }: {
  title: string;
  kicker: string;
  wide?: boolean;
  children: React.ReactNode;
  right?: React.ReactNode;
}) {
  return (
    <div className="min-h-dvh">
      <header className="sticky top-0 z-20 border-b border-line bg-paper/85 backdrop-blur">
        <div className={`mx-auto flex h-14 items-center gap-3 px-4 sm:px-6 ${wide ? "max-w-6xl" : "max-w-3xl"}`}>
          <Link
            href="/chat/"
            className="flex items-center gap-1.5 rounded-lg px-2 py-1 text-sm text-muted transition hover:bg-paper-2 hover:text-ink"
          >
            <ArrowLeft className="h-4 w-4" aria-hidden /> Chat
          </Link>
          <span className="mx-1 h-5 w-px bg-line" aria-hidden />
          <Wordmark size="sm" />
          <span className="flex-1" />
          {right}
          <ThemeToggle />
        </div>
      </header>
      <main className={`mx-auto px-4 pt-10 pb-20 sm:px-6 ${wide ? "max-w-6xl" : "max-w-3xl"}`}>
        <p className="num text-xs tracking-[0.18em] text-muted uppercase">{kicker}</p>
        <h1 className="display mt-2 text-[2.2rem] leading-tight font-[480]">{title}</h1>
        {children}
      </main>
    </div>
  );
}

export function Section({ title, hint, children }: { title: string; hint?: React.ReactNode; children: React.ReactNode }) {
  return (
    <section className="grid gap-4 border-t border-line py-8 sm:grid-cols-[200px_1fr] sm:gap-8">
      <div>
        <h2 className="text-[15px] font-semibold">{title}</h2>
        {hint && <p className="mt-1 text-[13px] leading-relaxed text-muted">{hint}</p>}
      </div>
      <div className="min-w-0">{children}</div>
    </section>
  );
}
