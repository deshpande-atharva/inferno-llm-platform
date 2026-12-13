/**
 * One streamed answer: POST /v1/conversations/{id}/messages with stream=true,
 * read with fetch + ReadableStream (not EventSource: it cannot POST or send
 * an Authorization header), parsed by SseParser.
 *
 * Errors BEFORE the stream starts (HTTP 4xx/5xx) are thrown as GatewayError.
 * Once it has started, the call always resolves with what happened:
 *   done     the gateway's "done" event arrived (truncated / reason in it)
 *   error    an SSE error event (blocked, rate_limited otpm cut, upstream,
 *            input_too_long); the partial text is kept, `done` follows it
 *   aborted  the user pressed Stop (the gateway sees the disconnect, cancels
 *            generation, saves the partial answer as client_disconnect)
 *   dropped  the connection ended without "done" (network, proxy timeout)
 */

import type { ApiClient } from "./api";
import { type GatewayError, errorFromStreamEvent, isAbort, networkError } from "./errors";
import { SseParser } from "./sse";
import type { DoneEvent, ModelId, StreamEvent } from "./types";

export type StreamOutcome =
  | { kind: "done"; text: string; done: DoneEvent }
  | { kind: "error"; text: string; error: GatewayError; done?: DoneEvent }
  | { kind: "aborted"; text: string }
  | { kind: "dropped"; text: string; error: GatewayError };

export interface SendOptions {
  content: string;
  maxTokens: number;
  /** Phase 6 model pool; omitted = the gateway's default (fast). */
  model?: ModelId;
  signal: AbortSignal;
  /** Called with the WHOLE text so far after every delta. */
  onText?: (text: string) => void;
  onOpen?: () => void;
}

export async function streamMessage(api: ApiClient, conversationId: string, opts: SendOptions): Promise<StreamOutcome> {
  const resp = await api.call(`/v1/conversations/${encodeURIComponent(conversationId)}/messages`, {
    method: "POST",
    body: JSON.stringify({ content: opts.content, max_tokens: opts.maxTokens, stream: true, model: opts.model }),
    signal: opts.signal,
    headers: { Accept: "text/event-stream" },
  });
  opts.onOpen?.();
  return readStream(resp, opts.signal, opts.onText);
}

/** Exported for tests: consume an SSE Response body into an outcome. */
export async function readStream(
  resp: Response,
  signal: AbortSignal,
  onText?: (text: string) => void,
): Promise<StreamOutcome> {
  let text = "";
  let error: GatewayError | undefined;
  let done: DoneEvent | undefined;
  const parser = new SseParser<StreamEvent>();
  const handle = (events: StreamEvent[]) => {
    for (const ev of events) {
      if (ev.type === "delta" && typeof ev.text === "string") {
        text += ev.text;
        onText?.(text);
      } else if (ev.type === "error") {
        error = errorFromStreamEvent(ev as unknown as Record<string, unknown>);
      } else if (ev.type === "done") {
        done = ev;
      }
    }
  };
  if (!resp.body) return { kind: "dropped", text, error: networkError(new Error("empty response body")) };
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  // fetch errors the body on abort in browsers; cancelling here as well makes
  // Stop end a pending read at once whatever the transport does.
  const onAbort = () => void reader.cancel().catch(() => {});
  signal.addEventListener("abort", onAbort, { once: true });
  try {
    for (;;) {
      const { value, done: end } = await reader.read();
      if (end) break;
      handle(parser.feed(decoder.decode(value, { stream: true })));
    }
    handle(parser.feed(decoder.decode()));
    handle(parser.flush());
  } catch (e) {
    if (signal.aborted || isAbort(e)) return { kind: "aborted", text };
    return { kind: "dropped", text, error: networkError(e) };
  } finally {
    signal.removeEventListener("abort", onAbort);
    reader.releaseLock?.();
  }
  if (signal.aborted) return { kind: "aborted", text };
  if (error) return { kind: "error", text, error, done };
  if (done) return { kind: "done", text, done };
  return { kind: "dropped", text, error: networkError(new Error("the stream ended before the answer finished")) };
}
