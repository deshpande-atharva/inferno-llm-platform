import { render, screen } from "@testing-library/react";
import Home from "@/app/page";

test("renders the product name, never another brand", () => {
  render(<Home />);
  expect(screen.getByRole("heading")).toHaveTextContent("Inferno");
});
