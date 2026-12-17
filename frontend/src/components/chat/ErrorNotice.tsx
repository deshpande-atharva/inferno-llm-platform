"use client";

/**
 * The designed state for every gateway error (lib/errors.ts ErrorKind).
 * One neutral card: what happened (title), what to do (one sentence), ONE
 * action, and the seconds left when the gateway said how long to wait
 * (Retry-After). The technical code stays small and last, for support.
 */

import { Clock, Hourglass, Pencil, ShieldAlert, SlidersHorizontal, WifiOff, X } from "lucide-react";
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
export function copyFor(e: GatewayError, opts: { fastOffered?: boolean } = {}): NoticeCopy {
  const fastOffered = opts.fastOffered ?? true;
  switch (e.kind) {
    case "overloaded":
      return {
        tone: "wait",
        title: "Inferno is at capacity",
        body: "Every model slot is busy, so your message wasn't queued. Resend when the timer ends.",
      };
    case "rate_limited": {
      const w = LIMIT_WORDS[e.limit ?? ""] ?? { name: "usage limit", unit: "usage" };
      return {
        tone: "wait",
        title: e.midStream ? "Your output limit ran out mid-answer" : `You've reached your ${w.name} limit`,
        body:
          e.limit === "concurrency"
            ? `The ${e.tier ?? "current"} tier allows a few answers at once. Wait for one to finish.`
            : `The ${e.tier ?? "current"} tier refills ${w.unit} continuously. Resend when the timer ends.`,
      };
    }
    case "busy":
      return {
        tone: "wait",
        title: "This conversation is still answering",
        body: "Another tab is still answering here. Resend when it's done.",
      };
    case "unavailable":
      if (e.code === "pool_unavailable")
        return fastOffered
          ? {
              tone: "wait",
              title: "The Smart model isn't available right now",
              body: "Switch to Fast in Settings, or resend when the timer ends.",
              settingsLink: true,
            }
          : {
              tone: "wait",
              title: "The Smart model isn't available right now",
              body: "Resend when the timer ends.",
            };
      return {
        tone: "wait",
        title: "A service Inferno depends on is unavailable",
        body:
          e.code === "store_unavailable"
            ? "The conversation store didn't answer. Nothing was lost. Try again shortly."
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
        body: "The connection dropped. What already arrived is kept.",
      };
    case "upstream":
      return {
        tone: "connection",
        title: e.status === 504 ? "The answer took too long" : "The model didn't respond",
        body:
          e.status === 504
            ? "The connection closed before the first token. Try again."
            : "The model had a problem with this request. Try again.",
      };
    case "unauthorized":
      return { tone: "connection", title: "Your session ended", body: "Sign in again to continue." };
    case "forbidden":
      if (e.code === "model_not_offered")
        return {
          tone: "edit",
          title: "That model isn't offered here",
          body: "Settings shows the models this deployment offers.",
          settingsLink: true,
        };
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
  /** False on a Smart-only deployment: never suggest switching to Fast. */
  fastOffered?: boolean;
  /** The message that did not go through. */
  hasDraft: boolean;
  canRetry: boolean;
  onRetry: () => void;
  onEdit: () => void;
  onDismiss: () => void;
}

const BUTTON =
  "inline-flex h-8 shrink-0 items-center whitespace-nowrap rounded-md px-3 text-base font-medium transition-opacity disabled:cursor-not-allowed";

export function ErrorNotice({ error, fastOffered, hasDraft, canRetry, onRetry, onEdit, onDismiss }: ErrorNoticeProps) {
  const copy = copyFor(error, { fastOffered });
  const left = useCountdown(error);
  const waiting = left !== null && left > 0;
  const Icon = iconFor(error);
  const code = [error.status || null, error.code, error.limit && error.kind === "rate_limited" ? `limit=${error.limit}` : null, error.layer ? `layer=${error.layer}` : null]
    .filter(Boolean)
    .join("  ");
  const seconds = (n: number) => (
    <span className="num" data-testid="countdown" role="timer" aria-live="off">
      {n}
    </span>
  );

  // Exactly one action.
  let action: React.ReactNode = null;
  if (copy.settingsLink) {
    action = (
      <Link href="/settings/" className={`${BUTTON} bg-accent text-accent-fg hover:opacity-90`}>
        Open Settings
      </Link>
    );
  } else if (canRetry && hasDraft) {
    action = (
      <button
        onClick={onRetry}
        disabled={waiting}
        className={`${BUTTON} ${waiting ? "bg-paper-2 text-muted" : "bg-accent text-accent-fg hover:opacity-90"}`}
        data-testid="notice-retry"
      >
        {waiting ? <span>Resend in {seconds(left)}s</span> : "Resend now"}
      </button>
    );
  } else if (hasDraft && copy.editLabel) {
    action = (
      <button onClick={onEdit} className={`${BUTTON} bg-accent text-accent-fg hover:opacity-90`} data-testid="notice-edit">
        {copy.editLabel}
      </button>
    );
  }

  return (
    <div
      role="alert"
      data-testid="notice"
      data-kind={error.kind}
      className="relative max-w-[70ch] animate-fade rounded-xl border border-line bg-card p-4 pr-12"
    >
      <p className="flex items-center gap-2 text-base font-medium text-ink">
        <Icon className="h-4 w-4 shrink-0 text-muted" aria-hidden />
        {copy.title}
      </p>
      <p className="mt-1 pl-6 text-base text-ink-2">
        {copy.body}
        {waiting && !(canRetry && hasDraft) && <> Try again in{" "}{seconds(left)}s.</>}
      </p>
      {(action || code) && (
        <div className="mt-3 flex items-center gap-3 pl-6">
          {action}
          {code && <span className="num ml-auto text-xs text-muted">{code}</span>}
        </div>
      )}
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
