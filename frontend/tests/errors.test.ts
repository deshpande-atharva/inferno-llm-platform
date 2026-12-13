import { GatewayError, errorFromResponse, errorFromStreamEvent, parseRetryAfter } from "@/lib/errors";

const res = (status: number, body: unknown, headers: Record<string, string> = {}) =>
  new Response(typeof body === "string" ? body : JSON.stringify(body), { status, headers });

test.each([
  [401, { error: "unauthorized", reason: "jwt_expired" }, "unauthorized"],
  [403, { error: "forbidden", reason: "forbidden" }, "forbidden"],
  [429, { error: "overloaded", limit: "overloaded", retry_after_s: 20 }, "overloaded"],
  [429, { error: "rate_limited", limit: "rpm", tier: "trial", retry_after_s: 17 }, "rate_limited"],
  [400, { error: "input_too_long", limit: 1024, tokens: 2869 }, "input_too_long"],
  [400, { error: "max_tokens_too_large", limit: 512, requested: 800 }, "max_tokens_too_large"],
  [400, { error: "reserved_token_in_content", token: "<|im_start|>" }, "reserved_token"],
  [400, { error: "blocked", reason: "secret", layer: "normalized_input" }, "blocked"],
  [400, { error: "client_history_rejected" }, "client_history_rejected"],
  [409, { error: "conversation_busy" }, "busy"],
  [404, { error: "not_found" }, "not_found"],
  [422, { detail: [{ msg: "field required" }] }, "validation"],
  [503, { error: "store_unavailable" }, "unavailable"],
  [503, { error: "auth_unavailable" }, "unavailable"],
  [503, { error: "rate_limiter_unavailable", limit: "unavailable" }, "unavailable"],
  [502, "<html>Bad Gateway</html>", "upstream"],
  [504, "<html>Gateway Time-out</html>", "upstream"],
  [503, "", "upstream"],
  [418, {}, "unknown"],
])("HTTP %i %j -> %s", async (status, body, kind) => {
  const e = await errorFromResponse(res(status, body));
  expect(e).toBeInstanceOf(GatewayError);
  expect(e.kind).toBe(kind);
  expect(e.status).toBe(status);
});

test("rate limit details: which limit, tier, Retry-After header wins over the body", async () => {
  const e = await errorFromResponse(
    res(429, { error: "rate_limited", limit: "itpm", tier: "free", retry_after_s: 9 }, { "Retry-After": "12" }),
  );
  expect([e.limit, e.tier, e.retryAfterS, e.retryable, e.needsEdit]).toEqual(["itpm", "free", 12, true, false]);
});

test("input_too_long keeps the numbers; needs an edit, not a retry", async () => {
  const e = await errorFromResponse(res(400, { error: "input_too_long", limit: 1024, tokens: 2869 }));
  expect([e.numericLimit, e.requested, e.needsEdit, e.retryable]).toEqual([1024, 2869, true, false]);
});

test("blocked carries the layer; reserved token carries the token", async () => {
  const b = await errorFromResponse(res(400, { error: "blocked", reason: "secret", layer: "normalized_output" }));
  expect(b.layer).toBe("normalized_output");
  const r = await errorFromResponse(res(400, { error: "reserved_token_in_content", token: "<|im_end|>" }));
  expect(r.token).toBe("<|im_end|>");
});

test("stream error events", () => {
  const cut = errorFromStreamEvent({ type: "error", error: "rate_limited", limit: "otpm", status: 429, retry_after_s: 30 });
  expect([cut.kind, cut.limit, cut.retryAfterS, cut.midStream]).toEqual(["rate_limited", "otpm", 30, true]);
  expect(errorFromStreamEvent({ type: "error", error: "blocked", reason: "secret", layer: "x" }).kind).toBe("blocked");
  expect(errorFromStreamEvent({ type: "error", error: "upstream", status: 504 }).kind).toBe("upstream");
  expect(errorFromStreamEvent({ type: "error", error: "input_too_long", status: 400, limit: 1024 }).numericLimit).toBe(1024);
});

test("Retry-After: seconds or HTTP date", () => {
  expect(parseRetryAfter("20")).toBe(20);
  expect(parseRetryAfter(new Date(1_000_000 + 15_000).toUTCString(), 1_000_000)).toBe(15);
  expect(parseRetryAfter("soon")).toBeUndefined();
  expect(parseRetryAfter(null)).toBeUndefined();
});
