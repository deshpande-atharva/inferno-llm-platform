import { render, screen } from "@testing-library/react";
import { UsageDetails, heat } from "@/components/UsageMeter";
import type { Usage } from "@/lib/usage";

const usage: Usage = {
  requests: { limit: 3, remaining: 0 },
  input_tokens: { limit: 2000, remaining: 1800 },
  output_tokens: { limit: 400, remaining: -40 },
  concurrency: { limit: 1, remaining: 1 },
  at: Date.now(),
  source: "headers",
};

test("numbers, debt, tier and the refill explanation", () => {
  render(<UsageDetails usage={usage} tier="trial" highlight="requests" />);
  expect(screen.getByTestId("usage-requests")).toHaveTextContent("0 / 3");
  expect(screen.getByTestId("usage-input_tokens")).toHaveTextContent("1,800 / 2,000");
  expect(screen.getByTestId("usage-output_tokens")).toHaveTextContent("0 / 400 (-40 owed)");
  expect(screen.getByText("0 of 1 in use")).toBeInTheDocument();
  expect(screen.getByText(/refill continuously/)).toBeInTheDocument();
});

test("heat levels", () => {
  expect(heat({ limit: 10, remaining: 10 })).toBe("ok");
  expect(heat({ limit: 10, remaining: 2 })).toBe("low");
  expect(heat({ limit: 10, remaining: 0 })).toBe("empty");
});
