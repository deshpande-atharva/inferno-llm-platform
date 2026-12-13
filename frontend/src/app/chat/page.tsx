"use client";

import { ChatApp } from "@/components/chat/ChatApp";
import { RequireAuth } from "@/lib/session";

export default function ChatPage() {
  return (
    <RequireAuth>
      <ChatApp />
    </RequireAuth>
  );
}
