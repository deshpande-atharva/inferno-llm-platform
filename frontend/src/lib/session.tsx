"use client";

/**
 * App-wide state: runtime config, the auth and API clients, who the user is
 * (GET /v1/me) and the latest usage reading. Pages that need a signed-in user
 * wrap themselves in <RequireAuth>.
 */

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { ApiClient } from "./api";
import { AuthClient, browserDeps } from "./auth";
import { type RuntimeConfig, canonicalRedirect, loadConfig } from "./config";
import { GatewayError } from "./errors";
import type { Me } from "./types";
import { type Usage, usageFromMe } from "./usage";

interface InfernoState {
  config: RuntimeConfig;
  auth: AuthClient;
  api: ApiClient;
  me: Me | null;
  meError: GatewayError | null;
  usage: Usage | null;
  refreshMe: () => Promise<Me | null>;
  signOut: () => void;
  /** Send the user to the login page, coming back here afterwards. */
  goLogin: (reason?: "expired") => void;
}

const Ctx = createContext<InfernoState | null>(null);

export function useInferno(): InfernoState {
  const v = useContext(Ctx);
  if (!v) throw new Error("useInferno outside <InfernoProvider>");
  return v;
}

/** Same as useInferno, but null while config is loading (login page, root). */
export function useInfernoMaybe(): InfernoState | null {
  return useContext(Ctx);
}

export function currentPath(): string {
  return window.location.pathname + window.location.search;
}

export function InfernoProvider({ children }: { children: React.ReactNode }) {
  const [config, setConfig] = useState<RuntimeConfig | null>(null);
  const [configError, setConfigError] = useState<string | null>(null);
  const [me, setMe] = useState<Me | null>(null);
  const [meError, setMeError] = useState<GatewayError | null>(null);
  const [usage, setUsage] = useState<Usage | null>(null);
  const clients = useRef<{ auth: AuthClient; api: ApiClient } | null>(null);

  useEffect(() => {
    loadConfig()
      .then((c) => {
        // Opened on another origin (localhost vs 127.0.0.1): move to the
        // registered one first, or sign-in would come back to a different origin.
        const target = canonicalRedirect(c, window.location);
        if (target) window.location.replace(target);
        else setConfig(c);
      })
      .catch((e: Error) => setConfigError(e.message));
  }, []);

  if (config && !clients.current) {
    const auth = new AuthClient(config, browserDeps());
    const api = new ApiClient(auth, config.apiBase);
    api.onUsage = setUsage;
    clients.current = { auth, api };
  }

  const goLogin = useCallback((reason?: "expired") => {
    const params = new URLSearchParams({ next: currentPath() });
    if (reason) params.set("reason", reason);
    window.location.assign(`/login/?${params}`);
  }, []);

  const refreshMe = useCallback(async () => {
    const c = clients.current;
    if (!c) return null;
    try {
      const m = await c.api.me();
      setMe(m);
      setMeError(null);
      const u = usageFromMe(m);
      if (u) setUsage(u);
      return m;
    } catch (e) {
      if (e instanceof GatewayError) setMeError(e);
      return null;
    }
  }, []);

  const signOut = useCallback(() => {
    const c = clients.current;
    if (!c) return;
    window.location.assign(c.auth.signOut());
  }, []);

  const value = useMemo<InfernoState | null>(() => {
    if (!config || !clients.current) return null;
    return { config, ...clients.current, me, meError, usage, refreshMe, signOut, goLogin };
  }, [config, me, meError, usage, refreshMe, signOut, goLogin]);

  if (configError) {
    return (
      <div className="grid min-h-dvh place-items-center p-6 text-center">
        <div>
          <p className="text-xl font-medium">Inferno could not start</p>
          <p className="mt-2 text-base text-muted">The configuration didn&rsquo;t load ({configError}). Reload the page.</p>
        </div>
      </div>
    );
  }
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

/** Renders children once the user is signed in and /v1/me answered. */
export function RequireAuth({ children, admin = false }: { children: React.ReactNode; admin?: boolean }) {
  const ctx = useInfernoMaybe();
  const asked = useRef(false);

  useEffect(() => {
    if (!ctx || asked.current) return;
    asked.current = true;
    if (!ctx.auth.isSignedIn()) {
      ctx.goLogin();
      return;
    }
    void ctx.refreshMe();
  }, [ctx]);

  useEffect(() => {
    if (ctx?.meError?.kind === "unauthorized") ctx.goLogin("expired");
  }, [ctx]);

  if (!ctx || (!ctx.me && !ctx.meError)) return <BootScreen />;
  if (ctx.meError && ctx.meError.kind !== "unauthorized") {
    return <BootError error={ctx.meError} onRetry={() => void ctx.refreshMe()} />;
  }
  if (!ctx.me) return <BootScreen />;
  if (admin && ctx.me.role !== "admin") return <NotAdmin />;
  return <>{children}</>;
}

export function BootScreen({ label = "Warming up" }: { label?: string }) {
  return (
    // No spinner: a quiet label that only fades in if loading takes > 400 ms.
    <div className="grid min-h-dvh place-items-center" role="status" aria-live="polite">
      <span className="animate-fade text-sm text-muted [animation-delay:400ms]">{label}&hellip;</span>
    </div>
  );
}

function BootError({ error, onRetry }: { error: GatewayError; onRetry: () => void }) {
  const offline = error.kind === "network";
  return (
    <div className="grid min-h-dvh place-items-center p-6">
      <div className="max-w-sm text-center">
        <p className="text-xl font-medium">{offline ? "Can't reach Inferno" : "Inferno is having trouble"}</p>
        <p className="mt-2 text-base text-muted">
          {offline
            ? "Check your connection; nothing was lost."
            : `The service answered ${error.status || "nothing"}${error.code ? ` (${error.code})` : ""}.`}
        </p>
        <button
          onClick={onRetry}
          className="mt-6 h-8 rounded-md bg-accent px-3 text-base font-medium text-accent-fg hover:opacity-90"
        >
          Try again
        </button>
      </div>
    </div>
  );
}

function NotAdmin() {
  return (
    <div className="grid min-h-dvh place-items-center p-6 text-center">
      <div className="max-w-sm">
        <p className="text-xl font-medium">This room is for operators</p>
        <p className="mt-2 text-base text-muted">The admin page needs an account in the admin group.</p>
        <a href="/chat/" className="mt-6 inline-flex h-8 items-center rounded-md bg-accent px-3 text-base font-medium text-accent-fg hover:opacity-90">
          Back to chat
        </a>
      </div>
    </div>
  );
}
