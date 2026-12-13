"use client";

import { CircleStop, Flame, PlugZap, ScissorsLineDashed, ShieldAlert } from "lucide-react";
import Link from "next/link";
import type { ChatMessage } from "@/lib/useChat";
import { CopyButton, Markdown } from "./Markdown";

const TRUNCATION: Record<string, { label: string; icon: typeof CircleStop; hint: string; settings?: boolean }> = {
  length: {
    label: "Cut at max_tokens",
    icon: ScissorsLineDashed,
    hint: "The answer used its whole token budget. Raise max_tokens in Settings, or ask it to continue.",
    settings: true,
  },
  client_disconnect: { label: "Stopped", icon: CircleStop, hint: "You stopped this answer. What arrived is kept." },
  otpm_cut: {
    label: "Cut: output limit",
    icon: Flame,
    hint: "Your output-tokens-per-minute limit ran out mid-answer. It refills continuously.",
  },
  upstream_error: {
    label: "Interrupted",
    icon: PlugZap,
    hint: "The connection to the model ended early. What arrived is kept.",
  },
};

export function TruncatedBadge({ reason }: { reason: string | null }) {
  const t = reason ? TRUNCATION[reason] : undefined;
  if (!t) return null;
  const Icon = t.icon;
  return (
    <span
      className="group/badge relative inline-flex items-center gap-1.5 rounded-full border border-line-strong bg-card px-2.5 py-0.5 text-xs font-medium text-ink-2"
      data-testid="truncated-badge"
      data-reason={reason}
    >
      <Icon className="h-3.5 w-3.5 text-ember-ink" aria-hidden />
      {t.label}
      <span className="sr-only">: {t.hint}</span>
      <span
        role="tooltip"
        className="pointer-events-none absolute bottom-full left-0 z-20 mb-2 hidden w-64 rounded-lg border border-line bg-card p-2.5 text-xs leading-relaxed font-normal text-ink-2 shadow-card group-hover/badge:block"
      >
        {t.hint}
        {t.settings && (
          <>
            {" "}
            <Link href="/settings/" className="pointer-events-auto font-semibold text-ember-ink underline">
              Settings
            </Link>
          </>
        )}
      </span>
    </span>
  );
}

function Stats({ m }: { m: ChatMessage }) {
  const meta = m.meta;
  if (!meta || meta.outputTokens === undefined) return null;
  const parts = [`${meta.outputTokens} tok`];
  if (meta.tokensPerSecond) parts.push(`${meta.tokensPerSecond.toFixed(1)} tok/s`);
  if (meta.ttftMs != null) parts.push(`first token ${(meta.ttftMs / 1000).toFixed(meta.ttftMs < 10000 ? 2 : 1)} s`);
  return <span className="num text-[11px] text-muted">{parts.join("  /  ")}</span>;
}

export function MessageView({ m, showStats }: { m: ChatMessage; showStats: boolean }) {
  if (m.role === "user") {
    return (
      <div className="flex justify-end animate-rise" data-testid="user-message">
        <div className="max-w-[85%] rounded-2xl rounded-br-md border border-line bg-card px-4 py-2.5 text-[15px] leading-relaxed whitespace-pre-wrap text-ink shadow-card sm:max-w-[75%]">
          {m.content}
        </div>
      </div>
    );
  }

  const waiting = m.streaming && !m.content;
  return (
    <article className="group/msg flex gap-3.5 animate-rise" data-testid="assistant-message" aria-busy={m.streaming || undefined}>
      <span
        className={`mt-[7px] h-2.5 w-2.5 shrink-0 rounded-[3px] ${m.streaming ? "bg-ember animate-ember" : m.blocked ? "bg-danger" : "bg-ash"}`}
        aria-hidden
      />
      <div className="min-w-0 flex-1">
        {m.blocked ? (
          <p className="flex items-center gap-2 text-[15px] text-ink-2">
            <ShieldAlert className="h-4 w-4 text-danger" aria-hidden />
            This answer was withheld by the safety filter.
          </p>
        ) : waiting ? (
          <p className="caret-alone text-[15px] text-muted" aria-label="Waiting for the first token" />
        ) : (
          <Markdown text={m.content} streaming={m.streaming} />
        )}
        {!m.streaming && (
          <div className="mt-2 flex min-h-7 flex-wrap items-center gap-2">
            <TruncatedBadge reason={m.truncated ? m.truncatedReason : null} />
            {!m.blocked && m.content && (
              <CopyButton
                getText={() => m.content}
                className="opacity-60 transition group-hover/msg:opacity-100 focus-visible:opacity-100"
              />
            )}
            {showStats && <Stats m={m} />}
          </div>
        )}
      </div>
    </article>
  );
}
