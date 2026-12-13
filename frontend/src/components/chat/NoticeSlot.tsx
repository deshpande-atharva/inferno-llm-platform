"use client";

import type { ChatState } from "@/lib/useChat";

/** Where the turn's error card goes (step 9 designs every state). */
export function NoticeSlot({ chat }: { chat: ChatState }) {
  const n = chat.notice;
  if (!n) return null;
  return (
    <div role="alert" className="rounded-xl border border-line bg-card p-4 text-sm" data-testid="notice" data-kind={n.error.kind}>
      <p className="font-semibold">Something went wrong ({n.error.kind}).</p>
      <div className="mt-2 flex gap-2">
        {n.canRetry && n.draft && (
          <button onClick={chat.retry} className="rounded-md bg-ink px-3 py-1 text-paper">
            Retry
          </button>
        )}
        <button onClick={chat.dismissNotice} className="rounded-md border border-line px-3 py-1">
          Dismiss
        </button>
      </div>
    </div>
  );
}
