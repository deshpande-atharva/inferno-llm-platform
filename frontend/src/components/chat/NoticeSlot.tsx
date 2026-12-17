"use client";

import { useInferno } from "@/lib/session";
import { offeredModels } from "@/lib/settings";
import type { ChatState } from "@/lib/useChat";
import { ErrorNotice } from "./ErrorNotice";

/** The turn's error card, at the end of the transcript. */
export function NoticeSlot({ chat }: { chat: ChatState }) {
  const { me } = useInferno();
  const n = chat.notice;
  if (!n) return null;
  return (
    <ErrorNotice
      key={n.id}
      error={n.error}
      fastOffered={offeredModels(me).includes("fast")}
      hasDraft={Boolean(n.draft)}
      canRetry={n.canRetry}
      onRetry={chat.retry}
      onEdit={chat.editFailed}
      onDismiss={chat.dismissNotice}
    />
  );
}
