import { ApiClient } from "@/lib/api";
import { GatewayError } from "@/lib/errors";
import { readStream, streamMessage } from "@/lib/stream";

const enc = new TextEncoder();
const sse = (...events: object[]) => events.map((e) => `data: ${JSON.stringify(e)}\n\n`).join("");

function body(chunks: string[], opts: { hang?: boolean; fail?: boolean } = {}): ReadableStream<Uint8Array> {
  return new ReadableStream({
    async pull(controller) {
      const next = chunks.shift();
      if (next !== undefined) return controller.enqueue(enc.encode(next));
      if (opts.fail) return controller.error(new TypeError("network error"));
      if (opts.hang) return new Promise(() => {});
      controller.close();
    },
  });
}

const DONE = { type: "done", output_tokens: 3, thinking_tokens: 0, ttft_ms: 10, total_ms: 50, tokens_per_second: 60,
  truncated: false, truncated_reason: null, message_id: "M1" };

test("deltas accumulate across awkward chunk boundaries; done ends it", async () => {
  const raw = sse({ type: "delta", text: "Hel" }, { type: "delta", text: "lo \u00e9" }, DONE);
  const bytes = enc.encode(raw);
  // Split inside the 2-byte UTF-8 character too.
  const parts = [bytes.slice(0, 7), bytes.slice(7, 40), bytes.slice(40, 67), bytes.slice(67)];
  const stream = new ReadableStream<Uint8Array>({
    start(c) {
      for (const p of parts) c.enqueue(p);
      c.close();
    },
  });
  const seen: string[] = [];
  const out = await readStream(new Response(stream), new AbortController().signal, (t) => seen.push(t));
  expect(out).toEqual({ kind: "done", text: "Hello \u00e9", done: DONE });
  expect(seen).toEqual(["Hel", "Hello \u00e9"]);
});

test("truncated answer is reported by done", async () => {
  const done = { ...DONE, truncated: true, truncated_reason: "length" };
  const out = await readStream(new Response(body([sse({ type: "delta", text: "a" }, done)])), new AbortController().signal);
  expect(out.kind === "done" && out.done.truncated_reason).toBe("length");
});

test("mid-stream error keeps the partial text and the done that follows", async () => {
  const out = await readStream(
    new Response(body([sse({ type: "delta", text: "par" }, { type: "error", error: "blocked", reason: "secret", layer: "normalized_output" }, DONE)])),
    new AbortController().signal,
  );
  expect(out.kind).toBe("error");
  if (out.kind !== "error") return;
  expect([out.text, out.error.kind, out.error.layer, out.done?.message_id]).toEqual(["par", "blocked", "normalized_output", "M1"]);
});

test("stop: abort mid-stream resolves as aborted with the partial text", async () => {
  const ctrl = new AbortController();
  const stream = body([sse({ type: "delta", text: "partial" })], { hang: true });
  const p = readStream(new Response(stream), ctrl.signal, () => queueMicrotask(() => ctrl.abort()));
  const out = await Promise.race([p, new Promise((r) => setTimeout(() => r("timeout"), 500))]);
  expect(out).toEqual({ kind: "aborted", text: "partial" });
});

test("connection dropped before done", async () => {
  const failed = await readStream(new Response(body([sse({ type: "delta", text: "x" })], { fail: true })), new AbortController().signal);
  expect(failed.kind).toBe("dropped");
  const ended = await readStream(new Response(body([sse({ type: "delta", text: "x" })])), new AbortController().signal);
  expect(ended).toMatchObject({ kind: "dropped", text: "x" });
});

function api(responses: Response[], tokens: (string | null)[] = ["t1"]) {
  const sent: { url: string; init: RequestInit }[] = [];
  let refreshes = 0;
  const auth = {
    getToken: async () => tokens[0] ?? null,
    forceRefresh: async () => {
      refreshes++;
      return tokens[1] ?? null;
    },
  };
  const client = new ApiClient(auth, "", (async (url: string, init: RequestInit) => {
    sent.push({ url, init });
    return responses.shift()!;
  }) as typeof fetch);
  return { client, sent, refreshes: () => refreshes };
}

test("streamMessage posts content + max_tokens and reads usage headers", async () => {
  const headers: Record<string, string> = {};
  for (const [k, v] of [["requests", "3"], ["input-tokens", "2000"], ["output-tokens", "400"], ["concurrency", "1"]]) {
    headers[`x-ratelimit-limit-${k}`] = v!;
    headers[`x-ratelimit-remaining-${k}`] = "0";
  }
  const a = api([new Response(body([sse({ type: "delta", text: "hi" }, DONE)]), { headers })]);
  let usage: unknown = null;
  a.client.onUsage = (u) => (usage = u);
  const out = await streamMessage(a.client, "01CONV", { content: "q", maxTokens: 256, signal: new AbortController().signal });
  expect(out.kind).toBe("done");
  expect(a.sent[0]!.url).toBe("/v1/conversations/01CONV/messages");
  expect(JSON.parse(String(a.sent[0]!.init.body))).toEqual({ content: "q", max_tokens: 256, stream: true });
  expect(new Headers(a.sent[0]!.init.headers).get("Authorization")).toBe("Bearer t1");
  expect(usage).toMatchObject({ requests: { limit: 3, remaining: 0 } });
});

test("429 before the stream: thrown with Retry-After", async () => {
  const a = api([new Response(JSON.stringify({ error: "overloaded", limit: "overloaded" }), { status: 429, headers: { "Retry-After": "20" } })]);
  const err = await streamMessage(a.client, "C", { content: "q", maxTokens: 8, signal: new AbortController().signal }).catch((e) => e);
  expect(err).toBeInstanceOf(GatewayError);
  expect([err.kind, err.retryAfterS]).toEqual(["overloaded", 20]);
});

test("401 refreshes once and retries", async () => {
  const a = api([new Response("{}", { status: 401 }), new Response(JSON.stringify({ conversations: [] }))], ["old", "new"]);
  expect(await a.client.listConversations()).toEqual([]);
  expect(a.refreshes()).toBe(1);
  expect(new Headers(a.sent[1]!.init.headers).get("Authorization")).toBe("Bearer new");
});

test("401 with a failed refresh -> unauthorized", async () => {
  const a = api([new Response(JSON.stringify({ error: "unauthorized", reason: "jwt_expired" }), { status: 401 })], ["old", null]);
  const err = await a.client.me().catch((e) => e);
  expect([err.kind, err.status]).toEqual(["unauthorized", 401]);
});

test("no session -> unauthorized without calling the gateway", async () => {
  const a = api([], [null]);
  expect((await a.client.me().catch((e) => e)).kind).toBe("unauthorized");
  expect(a.sent).toHaveLength(0);
});

test("fetch failure -> network error", async () => {
  const client = new ApiClient({ getToken: async () => "t", forceRefresh: async () => null }, "", (async () => {
    throw new TypeError("Failed to fetch");
  }) as typeof fetch);
  expect((await client.me().catch((e) => e)).kind).toBe("network");
});

test("streamMessage sends the model pool when one is chosen", async () => {
  const a = api([new Response(body([sse({ type: "delta", text: "hi" }, DONE)]))]);
  await streamMessage(a.client, "C", { content: "q", maxTokens: 64, model: "smart", signal: new AbortController().signal });
  expect(JSON.parse(String(a.sent[0]!.init.body))).toEqual({ content: "q", max_tokens: 64, stream: true, model: "smart" });
});
