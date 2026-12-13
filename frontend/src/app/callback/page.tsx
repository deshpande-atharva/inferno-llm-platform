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
      <div className="w-full max-w-[360px]">
        <Wordmark />
        <h1 className="mt-8 text-xl font-medium">Sign-in didn&rsquo;t finish</h1>
        <p role="alert" className="mt-2 text-base text-muted">
          {error}
        </p>
        <a
          href="/login/"
          className="mt-6 inline-flex h-8 items-center rounded-md bg-accent px-3 text-base font-medium text-accent-fg hover:opacity-90"
        >
          Sign in again
        </a>
      </div>
    </main>
  );
}
