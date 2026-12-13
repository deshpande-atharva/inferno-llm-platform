"use client";

import { ArrowLeft } from "lucide-react";
import Link from "next/link";
import { ThemeToggle } from "./ThemeToggle";
import { Wordmark } from "./Wordmark";

/** Header + centered column for the secondary pages (settings, admin). */
export function PageShell({ title, wide = false, children, right }: {
  title: string;
  kicker?: string;
  wide?: boolean;
  children: React.ReactNode;
  right?: React.ReactNode;
}) {
  return (
    <div className="min-h-dvh">
      <header className="sticky top-0 z-20 border-b border-line bg-paper">
        <div className={`mx-auto flex h-14 items-center gap-2 px-4 sm:px-8 ${wide ? "max-w-6xl" : "max-w-3xl"}`}>
          <Link
            href="/chat/"
            className="flex h-8 items-center gap-1 rounded-md px-2 text-base text-muted transition-colors hover:bg-paper-2 hover:text-ink"
          >
            <ArrowLeft className="h-4 w-4" aria-hidden /> Chat
          </Link>
          <span className="mx-2 h-4 w-px bg-line" aria-hidden />
          <Wordmark size="sm" />
          <span className="flex-1" />
          {right}
          <ThemeToggle />
        </div>
      </header>
      <main className={`mx-auto px-4 pt-12 pb-24 sm:px-8 ${wide ? "max-w-6xl" : "max-w-3xl"}`}>
        <h1 className="text-2xl font-medium">{title}</h1>
        {children}
      </main>
    </div>
  );
}

export function Section({ title, hint, children }: { title: string; hint?: React.ReactNode; children: React.ReactNode }) {
  return (
    <section className="grid gap-4 border-t border-line py-8 sm:grid-cols-[192px_1fr] sm:gap-8">
      <div>
        <h2 className="text-base font-medium">{title}</h2>
        {hint && <p className="mt-1 text-sm text-muted">{hint}</p>}
      </div>
      <div className="min-w-0">{children}</div>
    </section>
  );
}
