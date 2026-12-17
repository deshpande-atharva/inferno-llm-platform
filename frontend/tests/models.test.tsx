// Phase 6: model pools in the UI (settings gating, what is sent, the per-message badge).
import { render, screen } from "@testing-library/react";
import { copyFor } from "@/components/chat/ErrorNotice";
import { MessageView, modelBadgeCopy } from "@/components/chat/MessageView";
import { GatewayError, errorFromResponse } from "@/lib/errors";
import { DEFAULT_SETTINGS, effectiveModel, smartStatus } from "@/lib/settings";
import type { Me } from "@/lib/types";
import type { ChatMessage } from "@/lib/useChat";

type Models = Pick<Me, "models" | "gpu_fallback" | "ui_models">;
const me = (smart: Me["models"][number] | null, gpu_fallback: "cpu" | "none" = "cpu"): Models => ({
  models: [{ id: "fast", available: true, reason: null, slots: 4 }, ...(smart ? [smart] : [])],
  gpu_fallback,
});
const UP = { id: "smart", available: true, reason: null, slots: 2 } as const;
const DOWN = { id: "smart", available: false, reason: "health_503", slots: 2 } as const;
const ABSENT = { id: "smart", available: false, reason: "not_configured", slots: 0 } as const;

test("the model sent: smart only where a smart pool exists", () => {
  const smart = { ...DEFAULT_SETTINGS, model: "smart" as const };
  const fast = { ...DEFAULT_SETTINGS, model: "fast" as const };
  // Default = smart where the pool exists, fast where it does not (the fallback is kept).
  expect(effectiveModel(DEFAULT_SETTINGS, me(UP))).toBe("smart");
  expect(effectiveModel(DEFAULT_SETTINGS, me(ABSENT))).toBe("fast");
  expect(effectiveModel(DEFAULT_SETTINGS, null)).toBe("fast");
  expect(effectiveModel(fast, me(UP))).toBe("fast");
  expect(effectiveModel(smart, me(UP))).toBe("smart");
  // Down right now: still sent; the gateway's gpu_fallback decides and the badge says so.
  expect(effectiveModel(smart, me(DOWN))).toBe("smart");
  expect(effectiveModel(smart, me(ABSENT))).toBe("fast");
  expect(effectiveModel(smart, me(null))).toBe("fast");
  expect(effectiveModel(smart, null)).toBe("fast");
});

test("the Smart card: enabled, unavailable (with or without fallback), or not on this deployment", () => {
  expect(smartStatus(me(UP))).toEqual({ disabled: false });
  expect(smartStatus(me(DOWN))).toEqual({ disabled: false, note: "Unavailable right now; Fast answers meanwhile" });
  expect(smartStatus(me(DOWN, "none"))).toEqual({ disabled: false, note: "Unavailable right now" });
  expect(smartStatus(me(ABSENT))).toEqual({ disabled: true, note: "Not running on this deployment" });
});

test.each([
  ["smart", null, "Smart"],
  ["fast", null, "Fast"],
  ["fast", "full", "Smart busy - answered by Fast"],
  ["fast", "down", "Smart unavailable - answered by Fast"],
  ["fast", "not_configured", "Smart unavailable - answered by Fast"],
  ["fast", "upstream_error", "Smart unavailable - answered by Fast"],
] as const)("badge for model=%s fallback=%s -> %s", (model, reason, label) => {
  expect(modelBadgeCopy(model, reason)?.label).toBe(label);
});

const answer = (over: Partial<ChatMessage> = {}): ChatMessage => ({
  id: "a1",
  role: "assistant",
  content: "An answer.",
  truncated: false,
  truncatedReason: null,
  blocked: false,
  ...over,
});

test("every answer shows the model that wrote it, even with stats hidden", () => {
  render(<MessageView m={answer({ model: "smart" })} showStats={false} />);
  const badge = screen.getByTestId("model-badge");
  expect(badge).toHaveTextContent("Smart");
  expect(badge.dataset.model).toBe("smart");
  expect(badge.dataset.fallback).toBeUndefined();
});

test("a fallback answer says why, for screen readers too", () => {
  render(<MessageView m={answer({ model: "fast", fallbackReason: "full" })} showStats={false} />);
  const badge = screen.getByTestId("model-badge");
  expect(badge).toHaveTextContent("Smart busy - answered by Fast");
  expect(badge.dataset.fallback).toBe("full");
  expect(badge).toHaveTextContent(/every Smart slot was taken/);
});

test("answers saved before Phase 6 (no model) and streaming answers have no badge", () => {
  const { rerender } = render(<MessageView m={answer({ model: null })} showStats={false} />);
  expect(screen.queryByTestId("model-badge")).toBeNull();
  rerender(<MessageView m={answer({ model: "fast", streaming: true })} showStats={false} />);
  expect(screen.queryByTestId("model-badge")).toBeNull();
});

test("503 pool_unavailable (gpu_fallback=none) -> a wait card pointing at Settings", async () => {
  const resp = new Response(JSON.stringify({ error: "pool_unavailable", model: "smart", reason: "down", retry_after_s: 20 }), {
    status: 503,
    headers: { "Retry-After": "20" },
  });
  const e = await errorFromResponse(resp);
  expect([e.kind, e.code, e.retryAfterS, e.retryable]).toEqual(["unavailable", "pool_unavailable", 20, true]);
  const copy = copyFor(e);
  expect(copy.title).toBe("The Smart model isn't available right now");
  expect(copy.settingsLink).toBe(true);
  expect(copyFor(new GatewayError({ kind: "unavailable", status: 503, code: "store_unavailable" })).title).not.toMatch(/Smart/);
});

// Grading profile: ui_models=["smart"], gpu_fallback=none (UI never takes a fast-pool slot).
test("smart-only deployment: always sends smart, whatever was saved", async () => {
  const { offeredModels } = await import("@/lib/settings");
  const only = { ...me(UP, "none"), ui_models: ["smart" as const] };
  const fast = { ...DEFAULT_SETTINGS, model: "fast" as const };
  expect(offeredModels(only)).toEqual(["smart"]);
  expect(offeredModels(me(UP))).toEqual(["fast", "smart"]); // older gateways: both
  expect(effectiveModel(fast, only)).toBe("smart");
  expect(effectiveModel(DEFAULT_SETTINGS, only)).toBe("smart");
  // Smart down on a smart-only deployment: never promise a Fast answer.
  expect(smartStatus({ ...me(DOWN), ui_models: ["smart"] })).toEqual({ disabled: false, note: "Unavailable right now" });
});

test("smart-only: pool_unavailable never suggests switching to Fast; model_not_offered points at Settings", () => {
  const down = new GatewayError({ kind: "unavailable", status: 503, code: "pool_unavailable", retryAfterS: 5 });
  expect(copyFor(down).body).toMatch(/Switch to Fast/);
  const only = copyFor(down, { fastOffered: false });
  expect(only.body).not.toMatch(/Fast/);
  expect(only.settingsLink).toBeFalsy();
  const refused = copyFor(new GatewayError({ kind: "forbidden", status: 403, code: "model_not_offered" }));
  expect(refused.title).toBe("That model isn't offered here");
  expect(refused.settingsLink).toBe(true);
});
