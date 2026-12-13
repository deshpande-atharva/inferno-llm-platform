"use client";

import { ArrowUp, Square } from "lucide-react";
import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from "react";
import { type Phase, saveDraft, takeDraft } from "@/lib/useChat";

export interface ComposerHandle {
  focus: () => void;
  set: (text: string) => void;
}

interface Props {
  phase: Phase;
  disabled?: boolean;
  disabledReason?: string;
  maxInputTokens?: number;
  incoming: { text: string; seq: number } | null;
  onSend: (text: string) => void;
  onStop: () => void;
  /** Up arrow in an empty composer: edit the last thing you sent. */
  lastUserMessage?: string;
}

/** Rough token estimate (chars / 4), the same rule as the gateway's estimate. */
function estimateTokens(text: string): number {
  return Math.ceil(text.length / 4);
}

export const Composer = forwardRef<ComposerHandle, Props>(function Composer(
  { phase, disabled, disabledReason, maxInputTokens, incoming, onSend, onStop, lastUserMessage },
  ref,
) {
  const [text, setText] = useState("");
  const area = useRef<HTMLTextAreaElement>(null);
  const busy = phase !== "idle";

  useImperativeHandle(ref, () => ({
    focus: () => area.current?.focus(),
    set: (t: string) => {
      setText(t);
      requestAnimationFrame(() => {
        area.current?.focus();
        area.current?.setSelectionRange(t.length, t.length);
      });
    },
  }));

  // A draft saved before a forced sign-in comes back here.
  useEffect(() => {
    const d = takeDraft();
    if (d) setText(d);
  }, []);

  useEffect(() => {
    if (!incoming) return;
    setText(incoming.text);
    requestAnimationFrame(() => {
      area.current?.focus();
      area.current?.setSelectionRange(incoming.text.length, incoming.text.length);
    });
  }, [incoming]);

  // Keep the draft across a reload or a session expiry in this tab.
  useEffect(() => {
    const t = setTimeout(() => saveDraft(text), 300);
    return () => clearTimeout(t);
  }, [text]);

  // Grow with the text, up to 40% of the viewport.
  useEffect(() => {
    const el = area.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, window.innerHeight * 0.4)}px`;
  }, [text]);

  const submit = () => {
    if (busy || disabled || !text.trim()) return;
    onSend(text);
    setText("");
    saveDraft("");
  };

  const tokens = estimateTokens(text);
  const near = maxInputTokens ? tokens > maxInputTokens * 0.8 : false;
  const over = maxInputTokens ? tokens > maxInputTokens : false;

  return (
    <div className="mx-auto w-full max-w-3xl px-3 pb-[max(env(safe-area-inset-bottom),12px)] sm:px-6">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          submit();
        }}
        className={`flex items-end gap-2 rounded-2xl border bg-card p-2 pl-4 shadow-card transition focus-within:border-line-strong ${over ? "border-danger" : "border-line"}`}
      >
        <label htmlFor="composer" className="sr-only">
          Message Inferno
        </label>
        <textarea
          id="composer"
          ref={area}
          rows={1}
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              submit();
            } else if (e.key === "Escape" && busy) {
              e.preventDefault();
              onStop();
            } else if (e.key === "ArrowUp" && !text && lastUserMessage) {
              e.preventDefault();
              setText(lastUserMessage);
            }
          }}
          placeholder="Ask anything"
          className="quiet-scroll max-h-[40vh] min-h-[28px] flex-1 resize-none bg-transparent py-2 text-[15px] leading-relaxed text-ink outline-none placeholder:text-muted disabled:cursor-not-allowed"
          aria-describedby="composer-hint"
        />
        {busy ? (
          <button
            type="button"
            onClick={onStop}
            className="grid h-10 w-10 shrink-0 place-items-center rounded-xl bg-ink text-paper transition hover:opacity-90"
            aria-label="Stop the answer (Esc)"
            title="Stop (Esc)"
            data-testid="stop"
          >
            <Square className="h-3.5 w-3.5 fill-current" aria-hidden />
          </button>
        ) : (
          <button
            type="submit"
            disabled={disabled || !text.trim()}
            className="grid h-10 w-10 shrink-0 place-items-center rounded-xl bg-ember text-white transition hover:brightness-105 disabled:bg-line-strong disabled:text-paper"
            aria-label="Send (Enter)"
            title="Send (Enter)"
            data-testid="send"
          >
            <ArrowUp className="h-[18px] w-[18px]" aria-hidden />
          </button>
        )}
      </form>
      <div id="composer-hint" className="mt-1.5 flex justify-between px-2 text-[11px] text-muted">
        {disabled && disabledReason ? (
          <span className="text-ember-ink" data-testid="composer-paused">{disabledReason}</span>
        ) : (
        <span className="hidden sm:inline">
          <kbd className="num">Enter</kbd> to send, <kbd className="num">Shift+Enter</kbd> for a new line
          {busy && (
            <>
              , <kbd className="num">Esc</kbd> to stop
            </>
          )}
        </span>
        )}
        {text.length > 400 && (
          <span className={`num ${over ? "text-danger" : near ? "text-amber" : ""}`}>
            ~{tokens.toLocaleString()} {maxInputTokens ? `/ ${maxInputTokens.toLocaleString()} ` : ""}tokens
          </span>
        )}
      </div>
    </div>
  );
});
