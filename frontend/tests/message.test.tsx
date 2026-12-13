import { render, screen } from "@testing-library/react";
import { MessageView } from "@/components/chat/MessageView";
import type { ChatMessage } from "@/lib/useChat";

const answer = (over: Partial<ChatMessage> = {}): ChatMessage => ({
  id: "a1",
  role: "assistant",
  content: "Hello **world**\n\n```python\nprint(1)\n```",
  truncated: false,
  truncatedReason: null,
  blocked: false,
  ...over,
});

test("markdown and a highlighted code block with a copy button", async () => {
  render(<MessageView m={answer()} showStats={false} />);
  // The renderer is a lazy chunk; plain text shows until it arrives.
  expect((await screen.findByText("world", undefined, { timeout: 5000 })).tagName).toBe("STRONG");
  expect(screen.getByText("python")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Copy code" })).toBeInTheDocument();
});

test.each([
  ["length", "Cut at max_tokens"],
  ["client_disconnect", "Stopped"],
  ["otpm_cut", "Cut: output limit"],
  ["upstream_error", "Interrupted"],
] as const)("truncated %s -> badge %s", (reason, label) => {
  render(<MessageView m={answer({ truncated: true, truncatedReason: reason })} showStats={false} />);
  const badge = screen.getByTestId("truncated-badge");
  expect(badge).toHaveTextContent(label);
  expect(badge.dataset.reason).toBe(reason);
});

test("no badge when complete; stats when enabled", () => {
  render(<MessageView m={answer({ meta: { outputTokens: 42, tokensPerSecond: 17.94, ttftMs: 412 } })} showStats />);
  expect(screen.queryByTestId("truncated-badge")).toBeNull();
  expect(screen.getByText(/42 tok . 17\.9 tok\/s . first token 0\.41 s/)).toBeInTheDocument();
});

test("blocked answers never show their text", () => {
  render(<MessageView m={answer({ blocked: true, content: "[blocked]" })} showStats={false} />);
  expect(screen.getByText(/withheld by the safety filter/)).toBeInTheDocument();
  expect(screen.queryByText("[blocked]")).toBeNull();
});

test("streaming: caret, busy, no actions yet", () => {
  render(<MessageView m={answer({ streaming: true, content: "par" })} showStats />);
  expect(screen.getByTestId("assistant-message")).toHaveAttribute("aria-busy", "true");
  expect(document.querySelector(".is-streaming")).not.toBeNull();
  expect(screen.queryByRole("button", { name: "Copy" })).toBeNull();
});

test("raw HTML from the model is not rendered", () => {
  render(<MessageView m={answer({ content: 'hi <img src=x onerror="alert(1)"> [x](javascript:alert(1))' })} showStats={false} />);
  expect(document.querySelector("img")).toBeNull();
  expect(document.querySelector('a[href^="javascript"]')).toBeNull();
});
