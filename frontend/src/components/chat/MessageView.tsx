"use client";

import { CircleStop, Flame, PlugZap, ScissorsLineDashed, ShieldAlert } from "lucide-react";
import Link from "next/link";
import type { ChatMessage } from "@/lib/useChat";
import { lazy, Suspense } from "react";
import { CopyButton } from "./CopyButton";

const Markdown = lazy(() => import("./Markdown").then((m) => ({ default: m.Markdown })));

/** Until the renderer chunk arrives: the same text, same type, no markup. */
function PlainText({ text, streaming }: { text: string; streaming?: boolean }) {
  return (
    <div className={`prose-inferno ${streaming ? "is-streaming" : ""}`}>
      <p className="whitespace-pre-wrap">{text}</p>
    </div>
  );
}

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
      className="group/badge relative inline-flex h-6 items-center gap-1 rounded-md border border-line px-2 text-xs text-muted"
      data-testid="truncated-badge"
      data-reason={reason}
    >
      <Icon className="h-3 w-3" aria-hidden />
      {t.label}
      <span className="sr-only">: {t.hint}</span>
      <span
        role="tooltip"
        className="pointer-events-none absolute bottom-full left-0 z-20 mb-2 hidden w-64 rounded-xl border border-line bg-card p-3 text-sm text-ink-2 shadow-card group-hover/badge:block"
      >
        {t.hint}
        {t.settings && (
          <>
            {" "}
            <Link href="/settings/" className="pointer-events-auto underline underline-offset-2">
              Settings
            </Link>
          </>
        )}
      </span>
    </span>
  );
}

const MODEL_NAMES: Record<string, string> = { fast: "Fast", smart: "Smart" };

/** Pure: the badge words for the pool that answered (tested without rendering). */
export function modelBadgeCopy(
  model: string | null | undefined,
  fallbackReason: string | null | undefined,
): { label: string; hint: string } | null {
  if (!model) return null; // answers saved before Phase 6
  const name = MODEL_NAMES[model] ?? model;
  if (!fallbackReason) {
    return {
      label: name,
      hint: model === "smart" ? "Answered by the larger Smart model." : "Answered by the Fast model.",
    };
  }
  const busy = fallbackReason === "full";
  return {
    // Overflow (smart full) is the common case on presentation day: say so first, then who answered.
    label: `Smart ${busy ? "busy" : "unavailable"} - answered by ${name}`,
    hint: busy
      ? "You asked for Smart, but every Smart slot was taken, so Fast answered instead of making you wait."
      : "You asked for Smart, but it isn't running right now, so Fast answered.",
  };
}

export function ModelBadge({ model, fallbackReason }: { model?: string | null; fallbackReason?: string | null }) {
  const copy = modelBadgeCopy(model, fallbackReason);
  if (!copy) return null;
  return (
    <span
      className="group/model relative inline-flex h-6 items-center rounded-md border border-line px-2 text-xs text-muted"
      data-testid="model-badge"
      data-model={model ?? undefined}
      data-fallback={fallbackReason ?? undefined}
    >
      {copy.label}
      <span className="sr-only">: {copy.hint}</span>
      <span
        role="tooltip"
        className="pointer-events-none absolute bottom-full left-0 z-20 mb-2 hidden w-64 rounded-xl border border-line bg-card p-3 text-sm text-ink-2 shadow-card group-hover/model:block"
      >
        {copy.hint}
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
  return <span className="num text-xs text-muted">{parts.join(" \u00b7 ")}</span>;
}

export function MessageView({ m, showStats }: { m: ChatMessage; showStats: boolean }) {
  if (m.role === "user") {
    return (
      <div className="flex justify-end" data-testid="user-message">
        <div className="max-w-[85%] rounded-xl bg-paper-2 px-4 py-2 text-lg whitespace-pre-wrap text-ink sm:max-w-[60ch]">
          {m.content}
        </div>
      </div>
    );
  }

  const waiting = m.streaming && !m.content;
  return (
    <article className="group/msg max-w-[70ch]" data-testid="assistant-message" aria-busy={m.streaming || undefined}>
      {m.blocked ? (
        <p className="flex items-center gap-2 text-lg text-ink-2">
          <ShieldAlert className="h-4 w-4 text-danger" aria-hidden />
          This answer was withheld by the safety filter.
        </p>
      ) : waiting ? (
        <p className="caret-alone h-[25.6px] text-lg" aria-label="Waiting for the first token" />
      ) : (
        <Suspense fallback={<PlainText text={m.content} streaming={m.streaming} />}>
          <Markdown text={m.content} streaming={m.streaming} />
        </Suspense>
      )}
      {/* Fixed-height action row, present while streaming too: no jump at the end. */}
      <div className="mt-2 flex h-8 items-center gap-3">
        {!m.streaming && (
          <>
            <ModelBadge model={m.model} fallbackReason={m.fallbackReason} />
            <TruncatedBadge reason={m.truncated ? m.truncatedReason : null} />
            {showStats && <Stats m={m} />}
            {!m.blocked && m.content && (
              <CopyButton
                getText={() => m.content}
                className="ml-auto opacity-0 transition-opacity group-hover/msg:opacity-100 focus-visible:opacity-100 [@media(hover:none)]:opacity-100"
              />
            )}
          </>
        )}
      </div>
    </article>
  );
}
