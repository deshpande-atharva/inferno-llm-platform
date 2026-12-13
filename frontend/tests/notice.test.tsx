import { act, fireEvent, render, screen } from "@testing-library/react";
import { ErrorNotice, copyFor, formatWait } from "@/components/chat/ErrorNotice";
import { GatewayError, type GatewayErrorInit, errorFromResponse } from "@/lib/errors";

const err = (init: Partial<GatewayErrorInit> & Pick<GatewayErrorInit, "kind">) => new GatewayError({ status: 400, ...init });

function show(e: GatewayError, opts: { hasDraft?: boolean } = {}) {
  const calls = { retry: 0, edit: 0, dismiss: 0 };
  render(
    <ErrorNotice
      error={e}
      hasDraft={opts.hasDraft ?? true}
      canRetry={e.retryable}
      onRetry={() => calls.retry++}
      onEdit={() => calls.edit++}
      onDismiss={() => calls.dismiss++}
    />,
  );
  return calls;
}

afterEach(() => vi.useRealTimers());

test("429 overloaded: countdown from Retry-After, resend enabled at zero", async () => {
  vi.useFakeTimers();
  const e = await errorFromResponse(
    new Response(JSON.stringify({ error: "overloaded", limit: "overloaded", retry_after_s: 20 }), {
      status: 429,
      headers: { "Retry-After": "3" },
    }),
  );
  const calls = show(e);
  expect(screen.getByRole("alert")).toHaveAttribute("data-kind", "overloaded");
  expect(screen.getByText("Inferno is at capacity")).toBeInTheDocument();
  expect(screen.getByTestId("countdown")).toHaveTextContent("3");
  const resend = screen.getByTestId("notice-retry");
  expect(resend).toBeDisabled();
  act(() => vi.advanceTimersByTime(1100));
  expect(screen.getByTestId("countdown")).toHaveTextContent("2");
  act(() => vi.advanceTimersByTime(2500));
  expect(screen.queryByTestId("countdown")).toBeNull();
  expect(resend).toBeEnabled();
  expect(resend).toHaveTextContent("Resend now");
  fireEvent.click(resend);
  expect(calls.retry).toBe(1);
});

test.each([
  ["rpm", "You've reached your requests per minute limit"],
  ["itpm", "You've reached your input tokens per minute limit"],
  ["otpm", "You've reached your output tokens per minute limit"],
  ["concurrency", "You've reached your answers at the same time limit"],
])("429 per-user %s names the limit and the tier", (limit, title) => {
  show(err({ kind: "rate_limited", status: 429, limit, tier: "trial", retryAfterS: 17 }));
  expect(screen.getByText(title)).toBeInTheDocument();
  expect(screen.getByText(/trial tier/)).toBeInTheDocument();
  expect(screen.getByTestId("countdown")).toHaveTextContent("17");
  expect(screen.getByTestId("notice-retry")).toHaveTextContent("Resend in 17s");
  expect(screen.getByText(new RegExp(`^429\\s+limit=${limit}$`))).toBeInTheDocument();
});

test("otpm cut mid-answer says so", () => {
  expect(copyFor(err({ kind: "rate_limited", status: 429, limit: "otpm", midStream: true })).title).toBe(
    "Your output limit ran out mid-answer",
  );
});

test("400 input_too_long: explain with numbers, edit (no retry)", () => {
  const calls = show(err({ kind: "input_too_long", numericLimit: 1024, requested: 2869 }));
  expect(screen.getByText("That message is too long")).toBeInTheDocument();
  expect(screen.getByText(/up to 1,024 tokens per message; yours came to about 2,869/)).toBeInTheDocument();
  expect(screen.queryByTestId("notice-retry")).toBeNull();
  fireEvent.click(screen.getByTestId("notice-edit"));
  expect(calls.edit).toBe(1);
});

test("400 max_tokens_too_large links to Settings", () => {
  show(err({ kind: "max_tokens_too_large", numericLimit: 512, requested: 800 }));
  expect(screen.getByText(/capped at 512 tokens here, and Settings asks for 800/)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Open Settings" })).toHaveAttribute("href", expect.stringMatching(/^\/settings\/?$/));
});

test("400 reserved token names the marker", () => {
  show(err({ kind: "reserved_token", token: "<|im_start|>" }));
  expect(screen.getByText(/"<\|im_start\|>" is a special marker/)).toBeInTheDocument();
});

test("safety blocks: before (rephrase) and mid-stream (nothing past it saved)", () => {
  show(err({ kind: "blocked", layer: "normalized_input" }));
  expect(screen.getByText("This message was blocked")).toBeInTheDocument();
  expect(screen.getByTestId("notice-edit")).toHaveTextContent("Rephrase");
  expect(copyFor(err({ kind: "blocked", layer: "normalized_output", midStream: true })).body).toMatch(
    /Nothing past that point/,
  );
});

test("409 conversation_busy: wait with a countdown", () => {
  show(err({ kind: "busy", status: 409, code: "conversation_busy", retryAfterS: 10 }));
  expect(screen.getByText("This conversation is still answering")).toBeInTheDocument();
  expect(screen.getByTestId("countdown")).toHaveTextContent("10");
});

test("network error: retry now, no countdown", () => {
  const calls = show(err({ kind: "network", status: 0 }));
  expect(screen.getByText("Can't reach Inferno")).toBeInTheDocument();
  fireEvent.click(screen.getByTestId("notice-retry"));
  expect(calls.retry).toBe(1);
});

test("504 from a proxy explains streaming", () => {
  expect(copyFor(err({ kind: "upstream", status: 504 })).title).toBe("The answer took too long");
});

test("503 store unavailable", () => {
  expect(copyFor(err({ kind: "unavailable", status: 503, code: "store_unavailable" })).body).toMatch(/conversation store/);
});

test("without a draft there is nothing to resend or edit; dismiss always works", () => {
  const calls = show(err({ kind: "network", status: 0 }), { hasDraft: false });
  expect(screen.queryByTestId("notice-retry")).toBeNull();
  expect(screen.queryByTestId("notice-edit")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
  expect(calls.dismiss).toBe(1);
});

test("every kind has copy", () => {
  const kinds = ["unauthorized", "forbidden", "overloaded", "rate_limited", "input_too_long", "max_tokens_too_large",
    "reserved_token", "blocked", "client_history_rejected", "busy", "not_found", "validation", "unavailable",
    "upstream", "network", "unknown"] as const;
  for (const kind of kinds) {
    const c = copyFor(err({ kind }));
    expect(c.title.length).toBeGreaterThan(5);
    expect(c.title + c.body).not.toMatch(new RegExp("cla" + "ude", "i"));
  }
});

test("wait formatting", () => {
  expect([formatWait(9), formatWait(75)]).toEqual(["9s", "1m 15s"]);
});
