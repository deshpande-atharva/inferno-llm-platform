import { fireEvent, render, screen, within } from "@testing-library/react";
import { LimitBars, MinuteChart } from "@/components/admin/MinuteChart";
import { UserTable } from "@/components/admin/UserTable";
import type { AdminMinute, AdminUserRow } from "@/lib/types";

const minutes: AdminMinute[] = [
  { t: 1_700_000_000, admitted: 5, rejected: { rpm: 2 }, input_tokens: 100, output_tokens: 50 },
  { t: 1_700_000_060, admitted: 3, rejected: { overloaded: 4 }, input_tokens: 80, output_tokens: 40 },
];

const rows: AdminUserRow[] = [
  { user_id: "alice", tier: "free", requests: 4, rejected: 0, input_tokens: 900, output_tokens: 100, remaining: { requests: 6, input_tokens: 1, output_tokens: 1, concurrency: 1 } },
  { user_id: "trial", tier: "trial", requests: 2, rejected: 7, input_tokens: 50, output_tokens: 20, remaining: null },
];

describe("admin components", () => {
  it("LimitBars lists every limit with its count", () => {
    render(<LimitBars rejected={{ rpm: 3, overloaded: 1 }} />);
    expect(screen.getByTestId("limit-rpm")).toHaveTextContent("3");
    expect(screen.getByTestId("limit-overloaded")).toHaveTextContent("1");
  });

  it("MinuteChart toggles to a table with one row per minute", () => {
    render(<MinuteChart minutes={minutes} />);
    fireEvent.click(screen.getByRole("button", { name: /show as table/i }));
    const table = screen.getByRole("table");
    expect(within(table).getAllByRole("row").length).toBe(minutes.length + 1);
  });

  it("UserTable sorts by the chosen column", () => {
    render(<UserTable rows={rows} total={5} />);
    const first = () => within(screen.getByTestId("user-table")).getAllByRole("row")[1];
    expect(first()).toHaveTextContent("alice");
    fireEvent.click(screen.getByRole("button", { name: /429s/ }));
    expect(first()).toHaveTextContent("trial");
    expect(screen.getByText(/Top 2 of 5 users/)).toBeInTheDocument();
  });

  it("UserTable has an empty state", () => {
    render(<UserTable rows={[]} total={0} />);
    expect(screen.getByText(/No traffic/)).toBeInTheDocument();
  });
});
