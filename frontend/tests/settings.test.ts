import { DEFAULT_SETTINGS, effectiveMaxTokens, loadSettings, saveSettings } from "@/lib/settings";

beforeEach(() => localStorage.clear());

test("defaults: the gateway's max_tokens default (256) and the smart pool", () => {
  expect(loadSettings()).toEqual({ maxTokens: 256, model: "smart", showStats: true });
});

test("an explicit Fast choice is kept; anything else means the default (smart)", () => {
  saveSettings({ ...DEFAULT_SETTINGS, model: "fast" });
  expect(loadSettings().model).toBe("fast");
  localStorage.setItem("inferno.settings", JSON.stringify({ maxTokens: 256 }));
  expect(loadSettings().model).toBe("smart");
});

test("saved values round-trip; garbage falls back to defaults", () => {
  saveSettings({ maxTokens: 384, model: "smart", showStats: false });
  expect(loadSettings()).toEqual({ maxTokens: 384, model: "smart", showStats: false });
  localStorage.setItem("inferno.settings", JSON.stringify({ maxTokens: -5, model: "huge", showStats: "yes" }));
  expect(loadSettings()).toEqual(DEFAULT_SETTINGS);
  localStorage.setItem("inferno.settings", "{not json");
  expect(loadSettings()).toEqual(DEFAULT_SETTINGS);
});

test("max_tokens sent never exceeds the gateway cap (that would be a 400)", () => {
  expect(effectiveMaxTokens({ ...DEFAULT_SETTINGS, maxTokens: 800 }, 512)).toBe(512);
  expect(effectiveMaxTokens({ ...DEFAULT_SETTINGS, maxTokens: 128 }, 512)).toBe(128);
  expect(effectiveMaxTokens({ ...DEFAULT_SETTINGS, maxTokens: 128 }, undefined)).toBe(128);
});
