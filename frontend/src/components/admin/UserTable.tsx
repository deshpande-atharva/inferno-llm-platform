"use client";

import { ArrowDownWideNarrow } from "lucide-react";
import { useMemo, useState } from "react";
import { Bar } from "@/components/UsageMeter";
import type { AdminUserRow } from "@/lib/types";

type SortKey = "requests" | "rejected" | "input_tokens" | "output_tokens";
const COLS: { key: SortKey; label: string }[] = [
  { key: "requests", label: "Requests" },
  { key: "rejected", label: "429s" },
  { key: "input_tokens", label: "Input tok" },
  { key: "output_tokens", label: "Output tok" },
];

export function UserTable({ rows, total }: { rows: AdminUserRow[]; total: number }) {
  const [sort, setSort] = useState<SortKey>("requests");
  const sorted = useMemo(() => [...rows].sort((a, b) => b[sort] - a[sort]), [rows, sort]);
  if (rows.length === 0) {
    return <p className="py-8 text-center text-sm text-muted">No traffic in this window yet.</p>;
  }
  return (
    <div className="quiet-scroll overflow-x-auto">
      <table className="w-full min-w-[640px] text-sm" data-testid="user-table">
        <thead>
          <tr className="border-b border-line text-left text-xs text-muted">
            <th className="py-2 pr-3 font-medium">User</th>
            <th className="pr-3 font-medium">Tier</th>
            {COLS.map((c) => (
              <th key={c.key} className="pr-3 text-right font-medium" aria-sort={sort === c.key ? "descending" : "none"}>
                <button onClick={() => setSort(c.key)} className={`inline-flex items-center gap-1 hover:text-ink ${sort === c.key ? "text-ink" : ""}`}>
                  {c.label}
                  {sort === c.key && <ArrowDownWideNarrow className="h-3 w-3" aria-hidden />}
                </button>
              </th>
            ))}
            <th className="w-36 font-medium">Requests left now</th>
          </tr>
        </thead>
        <tbody>
          {sorted.map((r) => (
            <tr key={r.user_id} className="border-b border-line last:border-0">
              <td className="num max-w-56 truncate py-2.5 pr-3 text-[13px]" title={r.user_id}>{r.user_id}</td>
              <td className="pr-3"><span className="rounded-full border border-line-strong px-2 py-0.5 text-[11px]">{r.tier ?? "?"}</span></td>
              {COLS.map((c) => (
                <td key={c.key} className={`num pr-3 text-right text-[13px] ${c.key === "rejected" && r.rejected ? "font-semibold text-ember-ink" : ""}`}>
                  {r[c.key].toLocaleString()}
                </td>
              ))}
              <td>
                {r.remaining ? (
                  <span className="flex items-center gap-2">
                    <span className="w-20"><Bar m={{ limit: Math.max(r.remaining.requests, 1), remaining: r.remaining.requests }} thin /></span>
                    <span className="num text-[11px] text-muted">{r.remaining.requests}</span>
                  </span>
                ) : (
                  <span className="text-xs text-muted">n/a</span>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {total > rows.length && <p className="mt-2 text-xs text-muted">Top {rows.length} of {total} users.</p>}
    </div>
  );
}
