"use client";

import { useEffect, useRef, useState } from "react";
import { Wordmark } from "@/components/Wordmark";
import { BootScreen, useInfernoMaybe } from "@/lib/session";

/** The issuer sends the browser here with ?code&state; swap them for tokens. */
export default function CallbackPage() {
  const ctx = useInfernoMaybe();
  const [error, setError] = useState<string | null>(null);
  const started = useRef(false);

  useEffect(() => {
    if (!ctx || started.current) return;
    started.current = true;
    ctx.auth
      .completeLogin(window.location.href)
      .then((next) => window.location.replace(next))
      .catch((e: Error) => setError(e.message));
  }, [ctx]);

  if (!error) return <BootScreen label="Signing you in" />;
  return (
    <main className="grid min-h-dvh place-items-center p-6">
      <div className="w-full max-w-sm animate-rise">
        <Wordmark />
        <h1 className="display mt-8 text-2xl">Sign-in didn&rsquo;t finish</h1>
        <p role="alert" className="mt-2 text-sm text-muted">
          {error}
        </p>
        <a
          href="/login/"
          className="mt-6 inline-block rounded-lg bg-ink px-4 py-2 text-sm font-semibold text-paper hover:opacity-90"
        >
          Sign in again
        </a>
      </div>
    </main>
  );
}
