import { render, screen } from "@testing-library/react";
import { Wordmark } from "@/components/Wordmark";

test("the wordmark says Inferno", () => {
  render(<Wordmark />);
  expect(screen.getByText("Inferno")).toBeInTheDocument();
});
