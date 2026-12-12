"use client";

import { ArrowRight, KeyRound, Loader2 } from "lucide-react";
import { useEffect, useState } from "react";
import { Kiln } from "@/components/Kiln";
import { Wordmark } from "@/components/Wordmark";
import { ApiClient } from "@/lib/api";
import { safeReturnTo } from "@/lib/auth";
import { GatewayError } from "@/lib/errors";
import { BootScreen, useInfernoMaybe } from "@/lib/session";

export default function LoginPage() {
  const ctx = useInfernoMaybe();
  const [next, setNext] = useState("/chat/");
  const [reason, setReason] = useState<string | null>(null);
  const [busy, setBusy] = useState<"oidc" | "key" | null>(null);
  const [showKey, setShowKey] = useState(false);
  const [key, setKey] = useState("");
  const [keyError, setKeyError] = useState<string | null>(null);

  useEffect(() => {
    const p = new URLSearchParams(window.location.search);
    setNext(safeReturnTo(p.get("next")));
    setReason(p.get("reason"));
  }, []);

  if (!ctx) return <BootScreen />;

  const signIn = async () => {
    setBusy("oidc");
    window.location.assign(await ctx.auth.beginLogin(next));
  };

  const signInWithKey = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!key.trim()) return;
    setBusy("key");
    setKeyError(null);
    // Check the key before keeping it: a probe client that never refreshes.
    const probe = new ApiClient({ getToken: async () => key.trim(), forceRefresh: async () => null }, ctx.config.apiBase);
    try {
      await probe.me();
      ctx.auth.useApiKey(key);
      window.location.assign(next);
    } catch (err) {
      const g = err instanceof GatewayError ? err : null;
      setKeyError(
        g?.kind === "unauthorized"
          ? "That key was not accepted. Check for a missing character, or ask an operator for a new one."
          : g?.kind === "network"
            ? "Inferno is not reachable right now. Try again in a moment."
            : `The key could not be checked (${g?.status ?? "error"}).`,
      );
      setBusy(null);
    }
  };

  const provider = ctx.config.providerName ?? "your organization's sign-in";

  return (
    <main className="grid min-h-dvh lg:grid-cols-[1.1fr_1fr]">
      {/* Left: the brand panel (hidden on small screens). */}
      <section className="relative hidden overflow-hidden border-r border-line bg-paper-2 lg:flex lg:flex-col lg:justify-between lg:p-12">
        <Wordmark size="md" />
        <div className="max-w-md">
          <Kiln className="mb-12 w-44" />
          <h2 className="display text-[2.6rem] leading-[1.08] font-[480]">
            Answers, fired on hardware <em className="text-ember-ink not-italic">we run.</em>
          </h2>
          <p className="mt-5 max-w-sm text-[15px] leading-relaxed text-ink-2">
            An open-weight model served behind our own gateway: per-user limits, layered safety, and conversations
            that stay in our store.
          </p>
        </div>
        <p className="num text-xs text-muted">Qwen3.5 &middot; llama.cpp &middot; one kiln, four slots</p>
      </section>

      {/* Right: the sign-in card. */}
      <section className="flex flex-col justify-center px-6 py-12 sm:px-12">
        <div className="mx-auto w-full max-w-sm animate-rise">
          <div className="lg:hidden">
            <Wordmark size="md" />
          </div>
          <h1 className="display mt-10 text-[2rem] leading-tight font-[520] lg:mt-0">Sign in</h1>
          <p className="mt-2 text-[15px] text-muted">Pick up where you left off. Your conversations are kept for 30 days.</p>

          {reason === "expired" && (
            <div role="status" className="mt-6 rounded-xl border border-line bg-card px-4 py-3 text-sm text-ink-2">
              <span className="font-semibold text-ink">Your session ended.</span> Sign in again and you will land back
              where you were; your unsent message is kept.
            </div>
          )}

          <button
            onClick={signIn}
            disabled={busy !== null}
            className="group mt-8 flex w-full items-center justify-between rounded-xl bg-ink px-5 py-3.5 text-left text-paper shadow-card transition hover:opacity-95 disabled:opacity-70"
          >
            <span>
              <span className="block text-[15px] font-semibold">Continue</span>
              <span className="block text-xs text-paper/70">with {provider}</span>
            </span>
            {busy === "oidc" ? (
              <Loader2 className="h-5 w-5 animate-spin" aria-label="Redirecting" />
            ) : (
              <ArrowRight className="h-5 w-5 transition group-hover:translate-x-0.5" aria-hidden />
            )}
          </button>

          <div className="my-7 flex items-center gap-3 text-xs text-muted">
            <span className="h-px flex-1 bg-line" /> or <span className="h-px flex-1 bg-line" />
          </div>

          {!showKey ? (
            <button
              onClick={() => setShowKey(true)}
              className="flex items-center gap-2 text-sm font-medium text-ink-2 underline-offset-4 hover:underline"
            >
              <KeyRound className="h-4 w-4" aria-hidden /> Use an API key
            </button>
          ) : (
            <form onSubmit={signInWithKey} className="animate-rise">
              <label htmlFor="api-key" className="text-sm font-medium text-ink-2">
                API key
              </label>
              <input
                id="api-key"
                type="password"
                autoComplete="off"
                autoFocus
                value={key}
                onChange={(e) => setKey(e.target.value)}
                placeholder="inf_..."
                className="num mt-1.5 w-full rounded-lg border border-line-strong bg-card px-3 py-2.5 text-sm outline-none focus:border-ember"
                aria-invalid={keyError ? true : undefined}
                aria-describedby={keyError ? "key-error" : "key-hint"}
              />
              {keyError ? (
                <p id="key-error" role="alert" className="mt-2 text-sm text-danger">
                  {keyError}
                </p>
              ) : (
                <p id="key-hint" className="mt-2 text-xs text-muted">
                  For graders and operators. Kept in this tab only, gone when you close it.
                </p>
              )}
              <button
                type="submit"
                disabled={busy !== null || !key.trim()}
                className="mt-4 w-full rounded-lg border border-line-strong bg-card px-4 py-2.5 text-sm font-semibold hover:border-ink-2 disabled:opacity-50"
              >
                {busy === "key" ? "Checking..." : "Sign in with key"}
              </button>
            </form>
          )}
        </div>
      </section>
    </main>
  );
}
