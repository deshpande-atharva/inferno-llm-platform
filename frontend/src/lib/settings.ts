"use client";

import { useCallback, useEffect, useState } from "react";
import type { Me, ModelId } from "./types";

/** Per-browser preferences (localStorage). Not secret, not synced. */
export interface Settings {
  /** max_tokens sent with every message; clamped to the gateway's cap in the UI. */
  maxTokens: number;
  /** Model pool, sent as "model" with every message (Phase 6). Default smart:
   * effectiveModel sends fast where this deployment has no smart pool. API
   * requests without a model field (the professor's scripts) still go to fast. */
  model: ModelId;
  /** Show tokens / speed / time-to-first-token under answers. */
  showStats: boolean;
}

export const DEFAULT_SETTINGS: Settings = { maxTokens: 256, model: "smart", showStats: true };
const KEY = "inferno.settings";
const EVENT = "inferno:settings";

export function loadSettings(): Settings {
  if (typeof window === "undefined") return DEFAULT_SETTINGS;
  try {
    const raw = JSON.parse(window.localStorage.getItem(KEY) ?? "{}") as Partial<Settings>;
    return {
      maxTokens: Number.isInteger(raw.maxTokens) && (raw.maxTokens as number) > 0 ? (raw.maxTokens as number) : DEFAULT_SETTINGS.maxTokens,
      model: raw.model === "fast" ? "fast" : DEFAULT_SETTINGS.model,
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

/** The model actually sent: a saved "smart" falls back to "fast" on a deployment
 * that has no smart pool at all (a transient outage still sends "smart": the
 * gateway's gpu_fallback decides, and the answer's badge says what happened). */
export function effectiveModel(s: Settings, me: Pick<Me, "models" | "ui_models"> | null | undefined): ModelId {
  const offered = offeredModels(me);
  if (offered.length === 1 && offered[0]) return offered[0]; // e.g. grading: Smart only, never a fast-pool slot
  if (s.model !== "smart") return "fast";
  const smart = me?.models.find((m) => m.id === "smart");
  return smart && smart.reason !== "not_configured" ? "smart" : "fast";
}

/** The models the chat may use on this deployment (SPEC ui_models; older gateways: both). */
export function offeredModels(me: Pick<Me, "ui_models"> | null | undefined): ModelId[] {
  const list = (me?.ui_models ?? []).filter((m): m is ModelId => m === "fast" || m === "smart");
  return list.length ? list : ["fast", "smart"];
}

/** What the Settings card says about the Smart pool (null = nothing to say). */
export function smartStatus(me: Pick<Me, "models" | "gpu_fallback" | "ui_models">): { disabled: boolean; note?: string } {
  const smart = me.models.find((m) => m.id === "smart");
  if (!smart || smart.reason === "not_configured") return { disabled: true, note: "Not running on this deployment" };
  if (smart.available) return { disabled: false };
  return {
    disabled: false,
    note:
      me.gpu_fallback === "none" || !offeredModels(me).includes("fast")
        ? "Unavailable right now"
        : "Unavailable right now; Fast answers meanwhile",
  };
}

/** The max_tokens actually sent: never above the gateway's cap (a 400 otherwise). */
export function effectiveMaxTokens(s: Settings, cap: number | undefined): number {
  return cap ? Math.min(s.maxTokens, cap) : s.maxTokens;
}
