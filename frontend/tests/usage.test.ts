import { fraction, meterForLimit, refilled, usageFromHeaders, usageFromMe } from "@/lib/usage";

const headers = new Headers({
  "x-ratelimit-limit-requests": "10",
  "x-ratelimit-remaining-requests": "7",
  "x-ratelimit-limit-input-tokens": "2000",
  "x-ratelimit-remaining-input-tokens": "1800",
  "x-ratelimit-limit-output-tokens": "400",
  "x-ratelimit-remaining-output-tokens": "-40",
  "x-ratelimit-limit-concurrency": "2",
  "x-ratelimit-remaining-concurrency": "1",
});

test("headers -> usage", () => {
  const u = usageFromHeaders(headers, 5)!;
  expect(u.requests).toEqual({ limit: 10, remaining: 7 });
  expect(u.output_tokens).toEqual({ limit: 400, remaining: -40 });
  expect(u.at).toBe(5);
});

test("no headers (limits off, Redis down) -> null", () => {
  expect(usageFromHeaders(new Headers())).toBeNull();
});

test("from /v1/me", () => {
  const limits = { requests: 3, input_tokens: 2000, output_tokens: 400, concurrency: 1 };
  expect(usageFromMe({ limits, remaining: limits })!.requests).toEqual({ limit: 3, remaining: 3 });
  expect(usageFromMe({ limits, remaining: null })).toBeNull();
});

test("continuous refill, capped; debt shows as empty", () => {
  expect(refilled({ limit: 10, remaining: 0 }, 6000)).toEqual({ limit: 10, remaining: 1 });
  expect(refilled({ limit: 10, remaining: 9 }, 600000)).toEqual({ limit: 10, remaining: 10 });
  expect(fraction({ limit: 400, remaining: -40 })).toBe(0);
  expect(fraction({ limit: 400, remaining: 100 })).toBe(0.25);
});

test("429 limit names map to meters", () => {
  expect(["rpm", "itpm", "otpm", "concurrency", "overloaded"].map(meterForLimit)).toEqual([
    "requests", "input_tokens", "output_tokens", "concurrency", null,
  ]);
});
