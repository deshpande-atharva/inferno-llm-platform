"use client";

/**
 * The designed state for every gateway error (lib/errors.ts ErrorKind).
 * One card shape: a colored left rule (ember = wait, danger = change
 * something, ink = connection), a plain-language title, one line of what
 * happened and what to do, the technical code in mono, one primary action,
 * and a countdown ring when the gateway said how long to wait (Retry-After).
 */

import { Clock, Hourglass, Pencil, RefreshCw, ShieldAlert, SlidersHorizontal, WifiOff, X } from "lucide-react";
import Link from "next/link";
import { useEffect, useState } from "react";
import type { GatewayError } from "@/lib/errors";

type Tone = "wait" | "edit" | "connection";

export interface NoticeCopy {
  tone: Tone;
  title: string;
  body: string;
  /** Primary action when the error needs an edit rather than a wait. */
  editLabel?: string;
  settingsLink?: boolean;
}

const LIMIT_WORDS: Record<string, { name: string; unit: string }> = {
  rpm: { name: "requests per minute", unit: "messages" },
  itpm: { name: "input tokens per minute", unit: "input tokens" },
  otpm: { name: "output tokens per minute", unit: "output tokens" },
  concurrency: { name: "answers at the same time", unit: "parallel answers" },
};

const LAYER_WORDS: Record<string, string> = {
  normalized_input: "your message matched a protected pattern",
  classifier: "the prompt-injection classifier flagged your message",
  normalized_output: "the answer started to reveal protected information",
  input: "your message matched a protected pattern",
  output: "the answer started to reveal protected information",
};

/** Pure: the words for an error (tested without rendering). */
export function copyFor(e: GatewayError): NoticeCopy {
  switch (e.kind) {
    case "overloaded":
      return {
        tone: "wait",
        title: "Inferno is at capacity",
        body: "Every model slot is busy right now, so your message was not queued. It will go through once a slot frees up.",
      };
    case "rate_limited": {
      const w = LIMIT_WORDS[e.limit ?? ""] ?? { name: "usage limit", unit: "usage" };
      return {
        tone: "wait",
        title: e.midStream ? "Your output limit ran out mid-answer" : `You've reached your ${w.name} limit`,
        body:
          e.limit === "concurrency"
            ? `The ${e.tier ?? "current"} tier allows a limited number of answers at once. Wait for one to finish, or stop it.`
            : `The ${e.tier ?? "current"} tier refills ${w.unit} continuously; this resets on its own.`,
      };
    }
    case "busy":
      return {
        tone: "wait",
        title: "This conversation is still answering",
        body: "Another tab or device is in the middle of a reply here. One answer at a time keeps the history in order.",
      };
    case "unavailable":
      return {
        tone: "wait",
        title: "A service Inferno depends on is unavailable",
        body:
          e.code === "store_unavailable"
            ? "The conversation store didn't answer. Nothing was lost; try again shortly."
            : e.code === "auth_unavailable"
              ? "Sign-in checks are temporarily unavailable. Try again shortly."
              : "Usage limits can't be checked right now, so requests are paused briefly.",
      };
    case "input_too_long":
      return {
        tone: "edit",
        title: "That message is too long",
        body: `This deployment reads up to ${e.numericLimit?.toLocaleString() ?? "a fixed number of"} tokens per message${
          e.requested ? `; yours came to about ${e.requested.toLocaleString()}` : ""
        }. Shorten it or split it into parts.`,
        editLabel: "Edit message",
      };
    case "max_tokens_too_large":
      return {
        tone: "edit",
        title: "Answer length is set too high",
        body: `Answers are capped at ${e.numericLimit ?? "a fixed number of"} tokens here${
          e.requested ? `, and Settings asks for ${e.requested}` : ""
        }. Lower max tokens in Settings, then resend.`,
        editLabel: "Edit message",
        settingsLink: true,
      };
    case "reserved_token":
      return {
        tone: "edit",
        title: "Your message contains a control sequence",
        body: `${e.token ? `"${e.token}" is` : "Part of the text is"} a special marker the model treats as structure, not text. Remove it or write it differently (for example with spaces).`,
        editLabel: "Edit message",
      };
    case "blocked":
      return {
        tone: "edit",
        title: e.midStream ? "The answer was stopped by the safety filter" : "This message was blocked",
        body: `${capitalize(LAYER_WORDS[e.layer ?? ""] ?? "the safety filter flagged this request")}. ${
          e.midStream ? "Nothing past that point was shown or saved." : "Rephrase it and try again."
        }`,
        editLabel: "Rephrase",
      };
    case "client_history_rejected":
      return { tone: "edit", title: "History can't be sent from the client", body: "Use a conversation instead." };
    case "network":
      return {
        tone: "connection",
        title: "Can't reach Inferno",
        body: "The connection dropped or you're offline. What already arrived is kept.",
      };
    case "upstream":
      return {
        tone: "connection",
        title: e.status === 504 ? "The answer took too long" : "The model didn't respond",
        body:
          e.status === 504
            ? "A proxy closed the connection while the model was still working. Long answers stream fine; try again."
            : "Inference had a problem with this request. Trying again usually works.",
      };
    case "unauthorized":
      return { tone: "connection", title: "Your session ended", body: "Sign in again to continue." };
    case "forbidden":
      return { tone: "edit", title: "Not allowed", body: "Your account can't do that." };
    case "not_found":
      return { tone: "edit", title: "Not found", body: "This conversation no longer exists." };
    default:
      return {
        tone: "connection",
        title: "Something went wrong",
        body: `Inferno answered with ${e.status || "an error"}. Trying again may help.`,
      };
  }
}

function capitalize(s: string): string {
  return s.charAt(0).toUpperCase() + s.slice(1);
}

/** Seconds left from an error's Retry-After, ticking once per second. */
export function useCountdown(e: GatewayError): number | null {
  const total = e.retryAfterS;
  const [left, setLeft] = useState<number | null>(() =>
    total === undefined ? null : Math.max(0, Math.ceil(total - (Date.now() - e.at) / 1000)),
  );
  useEffect(() => {
    if (total === undefined) return;
    const tick = () => setLeft(Math.max(0, Math.ceil(total - (Date.now() - e.at) / 1000)));
    tick();
    const t = setInterval(tick, 250);
    return () => clearInterval(t);
  }, [e, total]);
  return left;
}

export function CountdownRing({ left, total }: { left: number; total: number }) {
  const r = 15;
  const c = 2 * Math.PI * r;
  const frac = total > 0 ? left / total : 0;
  return (
    <span className="relative grid h-11 w-11 shrink-0 place-items-center" role="timer" aria-live="off" aria-label={`${left} seconds`}>
      <svg viewBox="0 0 36 36" className="absolute inset-0 -rotate-90" aria-hidden>
        <circle cx="18" cy="18" r={r} fill="none" stroke="var(--line)" strokeWidth="2.5" />
        <circle
          cx="18"
          cy="18"
          r={r}
          fill="none"
          stroke="var(--ember)"
          strokeWidth="2.5"
          strokeLinecap="round"
          strokeDasharray={c}
          strokeDashoffset={c * (1 - frac)}
          style={{ transition: "stroke-dashoffset 250ms linear" }}
        />
      </svg>
      <span className="num text-[13px] font-semibold" data-testid="countdown">
        {left}
      </span>
    </span>
  );
}

const TONE_RULE: Record<Tone, string> = { wait: "bg-ember", edit: "bg-danger", connection: "bg-ink-2" };

function iconFor(e: GatewayError) {
  switch (e.kind) {
    case "overloaded":
    case "busy":
      return Hourglass;
    case "rate_limited":
    case "unavailable":
      return Clock;
    case "blocked":
    case "reserved_token":
      return ShieldAlert;
    case "max_tokens_too_large":
      return SlidersHorizontal;
    case "network":
    case "upstream":
      return WifiOff;
    default:
      return Pencil;
  }
}

export interface ErrorNoticeProps {
  error: GatewayError;
  /** The message that did not go through. */
  hasDraft: boolean;
  canRetry: boolean;
  onRetry: () => void;
  onEdit: () => void;
  onDismiss: () => void;
}

export function ErrorNotice({ error, hasDraft, canRetry, onRetry, onEdit, onDismiss }: ErrorNoticeProps) {
  const copy = copyFor(error);
  const left = useCountdown(error);
  const waiting = left !== null && left > 0;
  const Icon = iconFor(error);
  const code = [error.status || null, error.code, error.limit && error.kind === "rate_limited" ? `limit=${error.limit}` : null, error.layer ? `layer=${error.layer}` : null]
    .filter(Boolean)
    .join("  ");

  return (
    <div
      role="alert"
      data-testid="notice"
      data-kind={error.kind}
      className="relative flex animate-rise overflow-hidden rounded-2xl border border-line bg-card shadow-card"
    >
      <span className={`w-1 shrink-0 ${TONE_RULE[copy.tone]}`} aria-hidden />
      <div className="flex flex-1 gap-3.5 p-4 pr-10 sm:p-5 sm:pr-12">
        {waiting && error.retryAfterS ? (
          <CountdownRing left={left} total={error.retryAfterS} />
        ) : (
          <span className="grid h-11 w-11 shrink-0 place-items-center rounded-full bg-paper-2 text-ink-2">
            <Icon className="h-5 w-5" aria-hidden />
          </span>
        )}
        <div className="min-w-0 flex-1">
          <p className="font-semibold text-ink">{copy.title}</p>
          <p className="mt-1 text-sm leading-relaxed text-ink-2">{copy.body}</p>
          {waiting && (
            <p className="mt-1 text-sm text-ink-2">
              {canRetry && hasDraft ? "Ready to resend in " : "Try again in "}
              <span className="num font-semibold text-ink">{formatWait(left)}</span>.
            </p>
          )}
          <div className="mt-3 flex flex-wrap items-center gap-2">
            {canRetry && hasDraft && (
              <button
                onClick={onRetry}
                disabled={waiting}
                className="inline-flex items-center gap-1.5 rounded-lg bg-ink px-3.5 py-1.5 text-sm font-semibold text-paper transition hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-40"
                data-testid="notice-retry"
              >
                <RefreshCw className="h-3.5 w-3.5" aria-hidden />
                {waiting ? "Resend" : "Resend now"}
              </button>
            )}
            {hasDraft && (copy.editLabel || canRetry) && (
              <button
                onClick={onEdit}
                className="inline-flex items-center gap-1.5 rounded-lg border border-line-strong px-3.5 py-1.5 text-sm font-medium text-ink transition hover:border-ink-2"
                data-testid="notice-edit"
              >
                <Pencil className="h-3.5 w-3.5" aria-hidden /> {copy.editLabel ?? "Edit message"}
              </button>
            )}
            {copy.settingsLink && (
              <Link href="/settings/" className="text-sm font-semibold text-ember-ink underline underline-offset-4">
                Open Settings
              </Link>
            )}
            {code && <span className="num ml-auto text-[11px] text-muted">{code}</span>}
          </div>
        </div>
      </div>
      <button
        onClick={onDismiss}
        className="absolute top-3 right-3 grid h-7 w-7 place-items-center rounded-md text-muted hover:bg-paper-2 hover:text-ink"
        aria-label="Dismiss"
      >
        <X className="h-4 w-4" aria-hidden />
      </button>
    </div>
  );
}

export function formatWait(s: number): string {
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  return `${m}m ${String(s % 60).padStart(2, "0")}s`;
}
