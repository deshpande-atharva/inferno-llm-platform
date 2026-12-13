"use client";

import { useCallback, useEffect, useState } from "react";

/** Per-browser preferences (localStorage). Not secret, not synced. */
export interface Settings {
  /** max_tokens sent with every message; clamped to the gateway's cap in the UI. */
  maxTokens: number;
  /** Model pool. Only "fast" exists until Phase 6; NOT sent to the gateway yet. */
  model: "fast" | "smart";
  /** Show tokens / speed / time-to-first-token under answers. */
  showStats: boolean;
}

export const DEFAULT_SETTINGS: Settings = { maxTokens: 256, model: "fast", showStats: true };
const KEY = "inferno.settings";
const EVENT = "inferno:settings";

export function loadSettings(): Settings {
  if (typeof window === "undefined") return DEFAULT_SETTINGS;
  try {
    const raw = JSON.parse(window.localStorage.getItem(KEY) ?? "{}") as Partial<Settings>;
    return {
      maxTokens: Number.isInteger(raw.maxTokens) && (raw.maxTokens as number) > 0 ? (raw.maxTokens as number) : DEFAULT_SETTINGS.maxTokens,
      model: raw.model === "smart" ? "smart" : "fast",
      showStats: typeof raw.showStats === "boolean" ? raw.showStats : DEFAULT_SETTINGS.showStats,
    };
  } catch {
    return DEFAULT_SETTINGS;
  }
}

export function saveSettings(s: Settings): void {
  window.localStorage.setItem(KEY, JSON.stringify(s));
  window.dispatchEvent(new Event(EVENT));
}

/** Settings shared by every component (and every tab, via the storage event). */
export function useSettings(): [Settings, (patch: Partial<Settings>) => void] {
  const [settings, setSettings] = useState<Settings>(DEFAULT_SETTINGS);
  useEffect(() => {
    const sync = () => setSettings(loadSettings());
    sync();
    window.addEventListener(EVENT, sync);
    window.addEventListener("storage", sync);
    return () => {
      window.removeEventListener(EVENT, sync);
      window.removeEventListener("storage", sync);
    };
  }, []);
  const update = useCallback((patch: Partial<Settings>) => saveSettings({ ...loadSettings(), ...patch }), []);
  return [settings, update];
}

/** The max_tokens actually sent: never above the gateway's cap (a 400 otherwise). */
export function effectiveMaxTokens(s: Settings, cap: number | undefined): number {
  return cap ? Math.min(s.maxTokens, cap) : s.maxTokens;
}
