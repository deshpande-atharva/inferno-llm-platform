"use client";

import { ArrowRight } from "lucide-react";
import { useEffect, useState } from "react";
import { Wordmark } from "@/components/Wordmark";
import { ApiClient } from "@/lib/api";
import { safeReturnTo } from "@/lib/auth";
import { GatewayError } from "@/lib/errors";
import { useInfernoMaybe } from "@/lib/session";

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

  // No wait for the config: the page is static HTML, so it paints at once.
  // Only the button label and the actions need the config.
  const signIn = async () => {
    if (!ctx) return;
    setBusy("oidc");
    window.location.assign(await ctx.auth.beginLogin(next));
  };

  const signInWithKey = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!ctx || !key.trim()) return;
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
          ? "That key was not accepted. Check it and try again."
          : g?.kind === "network"
            ? "Inferno is not reachable. Try again in a moment."
            : `The key could not be checked (${g?.status ?? "error"}).`,
      );
      setBusy(null);
    }
  };

  const provider = ctx ? (ctx.config.providerName ?? "your organization's sign-in") : null;

  return (
    <main className="flex min-h-dvh flex-col px-6 py-8 sm:px-8">
      <Wordmark />
      <div className="mx-auto flex w-full max-w-[360px] flex-1 flex-col justify-center py-16">
        <h1 className="text-xl font-medium">Sign in</h1>
        <p className="mt-2 text-base text-muted">Your conversations are kept for 30 days.</p>

        {reason === "expired" && (
          <p role="status" className="mt-6 rounded-xl border border-line bg-card px-4 py-3 text-base text-ink-2">
            Your session ended. Sign in again to continue where you were.
          </p>
        )}

        <button
          onClick={signIn}
          disabled={busy !== null || !ctx}
          aria-busy={busy === "oidc" || undefined}
          className="mt-8 flex h-10 w-full items-center justify-center gap-2 rounded-md bg-accent px-4 text-base font-medium text-accent-fg transition-opacity hover:opacity-90 aria-busy:opacity-60"
        >
          {busy === "oidc" ? "Redirecting..." : provider ? `Continue with ${provider}` : "Continue"}
          {busy !== "oidc" && <ArrowRight className="h-4 w-4" aria-hidden />}
        </button>

        {!showKey ? (
          <button
            onClick={() => setShowKey(true)}
            className="mt-4 self-center text-sm text-muted underline-offset-4 hover:text-ink hover:underline"
          >
            Use an API key instead
          </button>
        ) : (
          <form onSubmit={signInWithKey} className="mt-8 border-t border-line pt-8">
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
              className="num mt-2 h-10 w-full rounded-md border border-field bg-card px-3 text-base outline-none placeholder:text-muted focus-visible:outline-2 focus-visible:outline-accent"
              aria-invalid={keyError ? true : undefined}
              aria-describedby={keyError ? "key-error" : "key-hint"}
            />
            {keyError ? (
              <p id="key-error" role="alert" className="mt-2 text-sm text-danger">
                {keyError}
              </p>
            ) : (
              <p id="key-hint" className="mt-2 text-sm text-muted">
                Kept in this tab only.
              </p>
            )}
            <button
              type="submit"
              disabled={busy !== null || !key.trim()}
              className="mt-4 h-10 w-full rounded-md border border-field bg-card px-4 text-base font-medium hover:bg-paper-2 disabled:opacity-50"
            >
              {busy === "key" ? "Checking..." : "Sign in with key"}
            </button>
          </form>
        )}
      </div>
    </main>
  );
}
