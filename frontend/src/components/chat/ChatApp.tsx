"use client";

import { ArrowDown, Keyboard, PanelLeft } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { ShortcutsDialog } from "@/components/ShortcutsDialog";
import { useInferno } from "@/lib/session";
import { useSettings } from "@/lib/settings";
import { useChat } from "@/lib/useChat";
import { copyText } from "./CopyButton";
import { Composer, type ComposerHandle } from "./Composer";
import { EmptyState } from "./EmptyState";
import { MessageView } from "./MessageView";
import { NoticeSlot } from "./NoticeSlot";
import { Sidebar, type SidebarHandle } from "./Sidebar";
import { HeaderUsage } from "./HeaderUsage";
import { meterForLimit } from "@/lib/usage";

function displayName(auth: ReturnType<typeof useInferno>["auth"], userId: string): string {
  const s = auth.session();
  if (s?.kind === "oidc") return s.name || s.username || userId;
  return userId;
}

export function ChatApp() {
  const { me, auth, signOut } = useInferno();
  const chat = useChat();
  const [settings] = useSettings();
  const [drawer, setDrawer] = useState(false); // mobile
  const [collapsed, setCollapsed] = useState(false); // desktop
  const [shortcuts, setShortcuts] = useState(false);
  const [pinned, setPinned] = useState(true); // follow the stream to the bottom
  const scroller = useRef<HTMLDivElement>(null);
  const composer = useRef<ComposerHandle>(null);
  const sidebar = useRef<SidebarHandle>(null);
  const name = me ? displayName(auth, me.user_id) : "";

  // The Markdown renderer (with highlight.js) is a separate chunk: fetched
  // right after first paint, long before most first answers arrive.
  useEffect(() => {
    void import("./Markdown");
  }, []);

  // ------------------------------------------------------ auto-scroll
  const scrollToEnd = useCallback((smooth = false) => {
    const el = scroller.current;
    if (el) el.scrollTo({ top: el.scrollHeight, behavior: smooth ? "smooth" : "auto" });
  }, []);
  useEffect(() => {
    if (pinned) scrollToEnd();
  }, [chat.messages, chat.notice, pinned, scrollToEnd]);
  useEffect(() => setPinned(true), [chat.currentId]);
  const onScroll = () => {
    const el = scroller.current;
    if (el) setPinned(el.scrollHeight - el.scrollTop - el.clientHeight < 80);
  };

  // ----------------------------------------------------- shortcuts
  const lastAnswer = [...chat.messages].reverse().find((m) => m.role === "assistant" && !m.streaming)?.content;
  const lastUser = [...chat.messages].reverse().find((m) => m.role === "user")?.content;
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const mod = e.ctrlKey || e.metaKey;
      const typing = (e.target as HTMLElement)?.closest("input, textarea, [contenteditable]");
      if (mod && e.shiftKey && e.key.toLowerCase() === "o") {
        e.preventDefault();
        chat.newChat();
        setDrawer(false);
        requestAnimationFrame(() => composer.current?.focus());
      } else if (mod && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setDrawer(true);
        setCollapsed(false);
        requestAnimationFrame(() => sidebar.current?.focusFilter());
      } else if (mod && e.key.toLowerCase() === "b") {
        e.preventDefault();
        setCollapsed((c) => !c);
      } else if (mod && e.shiftKey && e.key.toLowerCase() === "c" && lastAnswer) {
        e.preventDefault();
        void copyText(lastAnswer);
      } else if (mod && e.key === "/") {
        e.preventDefault();
        setShortcuts((s) => !s);
      } else if (e.key === "Escape" && chat.phase !== "idle") {
        e.preventDefault();
        chat.stop();
      } else if (e.key === "Escape" && drawer) {
        setDrawer(false);
      } else if (e.key === "/" && !typing && !mod) {
        e.preventDefault();
        composer.current?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [chat, drawer, lastAnswer]);

  // Starter cards and "edit" actions fill the composer.
  useEffect(() => {
    if (chat.composerText) composer.current?.set(chat.composerText.text);
  }, [chat.composerText]);

  // While the gateway asked us to wait (Retry-After), sending is paused.
  const [now, setNow] = useState(() => Date.now());
  const waitUntil =
    chat.notice?.error.retryAfterS !== undefined && chat.notice.error.retryable
      ? chat.notice.error.at + chat.notice.error.retryAfterS * 1000
      : 0;
  useEffect(() => {
    if (waitUntil <= Date.now()) return;
    const t = setInterval(() => setNow(Date.now()), 500);
    return () => clearInterval(t);
  }, [waitUntil]);
  const pausedS = Math.max(0, Math.ceil((waitUntil - now) / 1000));

  if (!me) return null;
  const title = chat.current?.title || (chat.currentId ? "Untitled" : "New chat");
  const showEmpty = !chat.currentId && chat.messages.length === 0;

  return (
    <div className="flex h-dvh overflow-hidden">
      {/* Sidebar: drawer on mobile, collapsible column on desktop. */}
      <div
        className={`fixed inset-0 z-30 bg-black/30 transition-opacity lg:hidden ${drawer ? "opacity-100" : "pointer-events-none opacity-0"}`}
        onClick={() => setDrawer(false)}
        aria-hidden
      />
      <aside
        className={`fixed inset-y-0 left-0 z-40 w-[288px] border-r border-line bg-paper-2 transition-transform duration-200 lg:static lg:z-auto lg:translate-x-0 ${
          drawer ? "translate-x-0" : "-translate-x-full"
        } ${collapsed ? "lg:hidden" : ""}`}
      >
        <Sidebar
          ref={sidebar}
          conversations={chat.conversations}
          listState={chat.listState}
          currentId={chat.currentId}
          me={me}
          displayName={name}
          onSelect={(id) => (chat.select(id), setDrawer(false))}
          onNew={() => (chat.newChat(), setDrawer(false), requestAnimationFrame(() => composer.current?.focus()))}
          onRename={chat.rename}
          onDelete={chat.remove}
          onRetryList={() => void chat.reloadList()}
          onSignOut={signOut}
        />
      </aside>

      <main className="flex min-w-0 flex-1 flex-col">
        <header className="flex h-14 shrink-0 items-center gap-2 border-b border-line px-3 sm:px-4">
          <button
            onClick={() => (window.innerWidth >= 1024 ? setCollapsed((c) => !c) : setDrawer(true))}
            className="grid h-8 w-8 place-items-center rounded-md text-muted hover:bg-paper-2 hover:text-ink"
            aria-label="Toggle the conversation list (Ctrl+B)"
            title="Conversations (Ctrl+B)"
          >
            <PanelLeft className="h-4 w-4" aria-hidden />
          </button>
          <h2 className="min-w-0 flex-1 truncate text-base font-medium" data-testid="conversation-title">
            {title}
          </h2>
          <HeaderUsage
            highlight={chat.notice?.error.kind === "rate_limited" ? meterForLimit(chat.notice.error.limit) : null}
          />
          <button
            onClick={() => setShortcuts(true)}
            className="hidden h-8 w-8 place-items-center rounded-md text-muted hover:bg-paper-2 hover:text-ink sm:grid"
            aria-label="Keyboard shortcuts (Ctrl+/)"
            title="Keyboard shortcuts (Ctrl+/)"
          >
            <Keyboard className="h-4 w-4" aria-hidden />
          </button>
        </header>

        <div ref={scroller} onScroll={onScroll} className="quiet-scroll relative flex flex-1 flex-col overflow-y-auto">
          {showEmpty ? (
            <EmptyState onPick={chat.putInComposer} />
          ) : (
            <div className="column flex-1 space-y-6 pt-8 pb-8">
              {chat.convState === "loading" && chat.messages.length === 0 && <TranscriptSkeleton />}
              {typeof chat.convState === "object" && (
                <ConversationProblem kind={chat.convState.kind} onRetry={() => void chat.reloadConversation()} onNew={chat.newChat} />
              )}
              {chat.messages.map((m) => (
                <MessageView key={m.id} m={m} showStats={settings.showStats} />
              ))}
              {chat.phase === "sending" && (
                // Same box as an assistant message that is waiting: no jump when the stream opens.
                <div data-testid="sending">
                  <SendingLabel />
                  <div className="mt-2 h-8" />
                </div>
              )}
              <NoticeSlot chat={chat} />
            </div>
          )}
          {!pinned && chat.phase === "streaming" && (
            <button
              onClick={() => (setPinned(true), scrollToEnd(true))}
              className="sticky bottom-4 mx-auto flex h-8 items-center gap-1 rounded-md border border-line bg-card px-3 text-sm shadow-card"
            >
              <ArrowDown className="h-3.5 w-3.5" aria-hidden /> Jump to latest
            </button>
          )}
        </div>
        <StreamAnnouncer chat={chat} />

        <Composer
          ref={composer}
          phase={chat.phase}
          incoming={chat.composerText}
          maxInputTokens={me.caps.max_input_tokens}
          lastUserMessage={lastUser}
          disabled={pausedS > 0}
          disabledReason={pausedS > 0 ? `Sending resumes in ${pausedS}s` : undefined}
          onSend={(t) => (setPinned(true), void chat.send(t))}
          onStop={chat.stop}
        />
      </main>

      <ShortcutsDialog open={shortcuts} onClose={() => setShortcuts(false)} />
    </div>
  );
}

/** Before the response headers arrive: admission, history load, prefill. */
function SendingLabel() {
  const [s, setS] = useState(0);
  useEffect(() => {
    const t = setInterval(() => setS((x) => x + 1), 1000);
    return () => clearInterval(t);
  }, []);
  return (
    <p className="caret-alone h-[25.6px] text-lg text-muted">
      {s < 2 ? "" : "Waiting for a free slot "}
      <span className="num text-sm">{s >= 2 ? `${s}s` : ""}</span>
    </p>
  );
}

function TranscriptSkeleton() {
  return (
    <div className="space-y-6" aria-label="Loading the conversation">
      <div className="ml-auto h-10 w-1/2 rounded-xl bg-line/60" />
      <div className="space-y-3">
        {[92, 80, 64].map((w) => (
          <div key={w} className="h-4 rounded-sm bg-line/60" style={{ width: `${w}%` }} />
        ))}
      </div>
    </div>
  );
}

function ConversationProblem({ kind, onRetry, onNew }: { kind: string; onRetry: () => void; onNew: () => void }) {
  const gone = kind === "not_found";
  return (
    <div className="rounded-xl border border-line p-6">
      <p className="text-lg font-medium">{gone ? "This conversation isn't here" : "Couldn't open this conversation"}</p>
      <p className="mt-1 text-base text-muted">
        {gone ? "It may have been deleted, or it belongs to another account." : "The conversation store didn't answer."}
      </p>
      <button
        onClick={gone ? onNew : onRetry}
        className="mt-4 h-8 rounded-md bg-accent px-3 text-base font-medium text-accent-fg hover:opacity-90"
      >
        {gone ? "Start a new chat" : "Try again"}
      </button>
    </div>
  );
}

/** Screen readers: one polite announcement when an answer starts and the
 *  whole answer when it ends (token-by-token updates would be noise). */
function StreamAnnouncer({ chat }: { chat: ReturnType<typeof useChat> }) {
  const [text, setText] = useState("");
  const prev = useRef(chat.phase);
  useEffect(() => {
    if (prev.current === chat.phase) return;
    if (chat.phase === "streaming") setText("Inferno is answering.");
    if (chat.phase === "idle" && prev.current !== "idle") {
      const last = [...chat.messages].reverse().find((m) => m.role === "assistant");
      setText(last?.content ? `Answer: ${last.content}` : "");
    }
    prev.current = chat.phase;
  }, [chat.phase, chat.messages]);
  return (
    <div className="sr-only" aria-live="polite" aria-atomic="true">
      {text}
    </div>
  );
}

