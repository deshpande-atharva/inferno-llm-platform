"use client";

/**
 * Chat state for one browser tab: the conversation list, the open
 * conversation (?c=<id> in the URL, no router needed in a static export), the
 * streaming answer, and the one notice (error card) shown at the end of the
 * transcript.
 *
 * A turn: optimistic user message -> POST .../messages (stream) -> deltas
 * painted once per animation frame -> outcome (done / error / aborted /
 * dropped) -> the conversation is re-read from the server, which is the
 * source of truth (ids, saved partial answers, truncated flags, title).
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { GatewayError, isAbort } from "./errors";
import { useInferno } from "./session";
import { effectiveMaxTokens, effectiveModel, useSettings } from "./settings";
import { streamMessage } from "./stream";
import { autoTitle } from "./title";
import type { Conversation, DoneEvent, FallbackReason, Message, ModelId, TruncatedReason } from "./types";

export interface TurnMeta {
  outputTokens?: number;
  tokensPerSecond?: number | null;
  ttftMs?: number | null;
  totalMs?: number | null;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  truncated: boolean;
  truncatedReason: TruncatedReason;
  blocked: boolean;
  /** Not confirmed by the server yet. */
  local?: boolean;
  /** The answer being streamed right now. */
  streaming?: boolean;
  meta?: TurnMeta;
  /** Phase 6: the pool that answered (null for answers saved before Phase 6). */
  model?: ModelId | null;
  /** Set when Smart was asked for and Fast answered. */
  fallbackReason?: FallbackReason | null;
}

export interface Notice {
  id: number;
  error: GatewayError;
  /** The message that did not go through (put back in the composer to edit). */
  draft?: string;
  /** Retry sends `draft` again (only for errors where waiting helps). */
  canRetry: boolean;
}

export type Phase = "idle" | "sending" | "streaming";

const DRAFT_KEY = "inferno.draft";

export function saveDraft(text: string): void {
  if (text.trim()) window.sessionStorage.setItem(DRAFT_KEY, text);
  else window.sessionStorage.removeItem(DRAFT_KEY);
}

export function takeDraft(): string {
  const d = window.sessionStorage.getItem(DRAFT_KEY) ?? "";
  window.sessionStorage.removeItem(DRAFT_KEY);
  return d;
}

function toChat(m: Message, meta?: TurnMeta): ChatMessage {
  return {
    id: m.id,
    role: m.role,
    content: m.content,
    truncated: m.truncated,
    truncatedReason: m.truncated_reason,
    blocked: m.blocked,
    meta,
    model: m.model ?? null,
    fallbackReason: m.fallback_reason ?? null,
  };
}

function metaFrom(done: DoneEvent | undefined): TurnMeta | undefined {
  if (!done) return undefined;
  return {
    outputTokens: done.output_tokens,
    tokensPerSecond: done.tokens_per_second,
    ttftMs: done.ttft_ms,
    totalMs: done.total_ms,
  };
}

function urlConversation(): string | null {
  return new URLSearchParams(window.location.search).get("c");
}

let noticeSeq = 0;

export function useChat() {
  const { api, me, goLogin, refreshMe } = useInferno();
  const [settings] = useSettings();
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [listState, setListState] = useState<"loading" | "ready" | GatewayError>("loading");
  const [currentId, setCurrentId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  // Saved messages before the turn in flight (for the reload after it).
  const messagesRef = useRef<ChatMessage[]>([]);
  messagesRef.current = messages;
  const [convState, setConvState] = useState<"idle" | "loading" | "ready" | GatewayError>("idle");
  const [phase, setPhase] = useState<Phase>("idle");
  const [notice, setNotice] = useState<Notice | null>(null);
  /** Text the composer should take over (a failed message to edit, a starter prompt). */
  const [composerText, setComposerText] = useState<{ text: string; seq: number } | null>(null);

  const abortRef = useRef<AbortController | null>(null);
  const metaRef = useRef(new Map<string, TurnMeta>());
  const frameRef = useRef<number | null>(null);
  const currentRef = useRef<string | null>(null);
  currentRef.current = currentId;

  const handleAuth = useCallback(
    (e: unknown, draft?: string): boolean => {
      if (e instanceof GatewayError && e.kind === "unauthorized") {
        if (draft) saveDraft(draft);
        goLogin("expired");
        return true;
      }
      return false;
    },
    [goLogin],
  );

  const putInComposer = useCallback((text: string) => setComposerText({ text, seq: Date.now() }), []);

  // ------------------------------------------------------------- list
  const loadList = useCallback(async () => {
    try {
      setConversations(await api.listConversations());
      setListState("ready");
    } catch (e) {
      if (!handleAuth(e) && e instanceof GatewayError) setListState(e);
    }
  }, [api, handleAuth]);

  // ------------------------------------------------- open a conversation
  const loadConversation = useCallback(
    async (id: string, expectMessages = 0) => {
      if (!expectMessages) setConvState("loading");
      try {
        let detail = await api.getConversation(id);
        // After a stopped stream the gateway saves the partial answer when it
        // notices the disconnect, which can be just after this read. Re-read a
        // few times; if the server is still behind, keep the local copy.
        for (let i = 0; i < 4 && detail.messages.length < expectMessages; i++) {
          await new Promise((r) => setTimeout(r, 300 * (i + 1)));
          if (currentRef.current !== id) return;
          detail = await api.getConversation(id);
        }
        if (currentRef.current !== id) return; // the user moved on
        if (detail.messages.length < expectMessages) {
          setConvState("ready");
          return;
        }
        setMessages(detail.messages.map((m) => toChat(m, metaRef.current.get(m.id))));
        setConversations((list) => {
          const others = list.filter((c) => c.id !== id);
          const { messages: _m, ...meta } = detail;
          return list.some((c) => c.id === id) ? list.map((c) => (c.id === id ? meta : c)) : [meta, ...others];
        });
        setConvState("ready");
      } catch (e) {
        if (currentRef.current !== id) return;
        if (!handleAuth(e) && e instanceof GatewayError) setConvState(e);
      }
    },
    [api, handleAuth],
  );

  const select = useCallback(
    (id: string | null, push = true) => {
      if (phase !== "idle") abortRef.current?.abort();
      setCurrentId(id);
      currentRef.current = id;
      setNotice(null);
      setMessages([]);
      if (push) {
        const url = id ? `/chat/?c=${encodeURIComponent(id)}` : "/chat/";
        if (window.location.pathname + window.location.search !== url) window.history.pushState({}, "", url);
      }
      if (id) void loadConversation(id);
      else setConvState("idle");
    },
    [loadConversation, phase],
  );

  useEffect(() => {
    void loadList();
    select(urlConversation(), false);
    const onPop = () => select(urlConversation(), false);
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // --------------------------------------------------------------- send
  const send = useCallback(
    async (content: string) => {
      const text = content.trim();
      if (!text || phase !== "idle") return;
      setNotice(null);
      setPhase("sending");
      const ctrl = new AbortController();
      abortRef.current = ctrl;

      let convId = currentRef.current;
      if (!convId) {
        try {
          const conv = await api.createConversation();
          convId = conv.id;
          setConversations((list) => [conv, ...list]);
          setCurrentId(conv.id);
          currentRef.current = conv.id;
          window.history.pushState({}, "", `/chat/?c=${encodeURIComponent(conv.id)}`);
          setConvState("ready");
        } catch (e) {
          setPhase("idle");
          if (handleAuth(e, text)) return;
          const err = e instanceof GatewayError ? e : new GatewayError({ kind: "unknown", status: 0 });
          setNotice({ id: ++noticeSeq, error: err, draft: text, canRetry: err.retryable });
          return;
        }
      }

      const savedBefore = messagesRef.current.filter((x) => !x.local).length;
      let expected = 0;
      const userLocal: ChatMessage = {
        id: `local-user-${Date.now()}`,
        role: "user",
        content: text,
        truncated: false,
        truncatedReason: null,
        blocked: false,
        local: true,
      };
      const answerId = `local-answer-${Date.now()}`;
      setMessages((m) => [...m, userLocal]);

      let latest = "";
      const paint = () => {
        frameRef.current = null;
        setMessages((m) => m.map((x) => (x.id === answerId ? { ...x, content: latest } : x)));
      };

      try {
        const outcome = await streamMessage(api, convId, {
          content: text,
          maxTokens: effectiveMaxTokens(settings, me?.caps.max_output_tokens),
          model: effectiveModel(settings, me),
          signal: ctrl.signal,
          onOpen: () => {
            setPhase("streaming");
            // Admitted: title an untitled conversation at once, by the gateway's
            // rule (it saves the same title now; a rename wins on both sides).
            const title = autoTitle(text, me?.caps.title_words ?? 6);
            if (title) setConversations((list) => list.map((c) => (c.id === convId && !c.title ? { ...c, title } : c)));
            setMessages((m) => [
              ...m,
              { id: answerId, role: "assistant", content: "", truncated: false, truncatedReason: null, blocked: false, local: true, streaming: true },
            ]);
          },
          onText: (t) => {
            latest = t;
            if (frameRef.current === null) frameRef.current = requestAnimationFrame(paint);
          },
        });
        if (frameRef.current !== null) cancelAnimationFrame(frameRef.current);
        frameRef.current = null;

        const done = outcome.kind === "done" ? outcome.done : outcome.kind === "error" ? outcome.done : undefined;
        if (done?.message_id) {
          const meta = metaFrom(done);
          if (meta) metaRef.current.set(done.message_id, meta);
        }
        // Show the final local state at once; the server copy replaces it below.
        setMessages((m) =>
          m
            .map((x) =>
              x.id === answerId
                ? {
                    ...x,
                    content: outcome.text,
                    streaming: false,
                    meta: metaFrom(done),
                    model: done?.model ?? null,
                    fallbackReason: done?.fallback ? (done.fallback_reason ?? "down") : null,
                    truncated: outcome.kind !== "done" || Boolean(done?.truncated),
                    truncatedReason:
                      outcome.kind === "aborted"
                        ? "client_disconnect"
                        : outcome.kind === "dropped"
                          ? "upstream_error"
                          : (done?.truncated_reason ?? null),
                    blocked: outcome.kind === "error" && outcome.error.kind === "blocked",
                  }
                : x,
            )
            // An answer with no text at all is not kept (the gateway saved nothing).
            .filter((x) => !(x.id === answerId && !outcome.text && outcome.kind !== "done")),
        );
        // A turn with text is saved as user + assistant (a stopped one a moment later).
        if (outcome.text) expected = savedBefore + 2;
        if (outcome.kind === "error" || outcome.kind === "dropped") {
          const err = outcome.error;
          setNotice({ id: ++noticeSeq, error: err, draft: outcome.text ? undefined : text, canRetry: err.retryable });
        }
        if (outcome.kind === "aborted" && !outcome.text) {
          // Stopped before the first token: nothing was saved; the message goes back.
          setMessages((m) => m.filter((x) => x.id !== userLocal.id));
          putInComposer(text);
        }
      } catch (e) {
        if (frameRef.current !== null) cancelAnimationFrame(frameRef.current);
        frameRef.current = null;
        setMessages((m) => m.filter((x) => x.id !== userLocal.id && x.id !== answerId));
        if (isAbort(e)) {
          putInComposer(text);
        } else if (!handleAuth(e, text)) {
          const err = e instanceof GatewayError ? e : new GatewayError({ kind: "unknown", status: 0 });
          setNotice({ id: ++noticeSeq, error: err, draft: text, canRetry: err.retryable });
          if (err.needsEdit) putInComposer(text);
        }
      } finally {
        abortRef.current = null;
        setPhase("idle");
      }
      // The server copy is the truth: ids, saved partial, flags, title.
      if (currentRef.current === convId) void loadConversation(convId, expected);
      void refreshMe();
    },
    [api, handleAuth, loadConversation, me, phase, putInComposer, refreshMe, settings],
  );

  const stop = useCallback(() => abortRef.current?.abort(), []);

  const retry = useCallback(() => {
    const n = notice;
    if (!n?.draft) return;
    setNotice(null);
    void send(n.draft);
  }, [notice, send]);

  const editFailed = useCallback(() => {
    if (notice?.draft) putInComposer(notice.draft);
    setNotice(null);
  }, [notice, putInComposer]);

  // ----------------------------------------------------- rename / delete
  // Rename and delete are optimistic: the list changes at once and rolls
  // back (the caller shows the error) if the gateway refuses.
  const rename = useCallback(
    async (id: string, title: string): Promise<GatewayError | null> => {
      const before = conversations.find((c) => c.id === id);
      setConversations((list) => list.map((c) => (c.id === id ? { ...c, title } : c)));
      try {
        const conv = await api.renameConversation(id, title);
        setConversations((list) => list.map((c) => (c.id === id ? conv : c)));
        return null;
      } catch (e) {
        if (before) setConversations((list) => list.map((c) => (c.id === id ? before : c)));
        if (handleAuth(e)) return null;
        return e instanceof GatewayError ? e : new GatewayError({ kind: "unknown", status: 0 });
      }
    },
    [api, conversations, handleAuth],
  );

  const remove = useCallback(
    async (id: string): Promise<GatewayError | null> => {
      const index = conversations.findIndex((c) => c.id === id);
      const before = conversations[index];
      setConversations((list) => list.filter((c) => c.id !== id));
      if (currentRef.current === id) select(null);
      try {
        await api.deleteConversation(id);
      } catch (e) {
        if (handleAuth(e)) return null;
        if (!(e instanceof GatewayError && e.kind === "not_found")) {
          if (before) {
            setConversations((list) => {
              const next = list.filter((c) => c.id !== id);
              next.splice(Math.min(index, next.length), 0, before);
              return next;
            });
          }
          return e instanceof GatewayError ? e : new GatewayError({ kind: "unknown", status: 0 });
        }
      }
      return null;
    },
    [api, conversations, handleAuth, select],
  );

  return {
    conversations,
    listState,
    reloadList: loadList,
    currentId,
    current: conversations.find((c) => c.id === currentId) ?? null,
    messages,
    convState,
    reloadConversation: () => currentId && loadConversation(currentId),
    phase,
    notice,
    dismissNotice: () => setNotice(null),
    composerText,
    putInComposer,
    select,
    newChat: () => select(null),
    send,
    stop,
    retry,
    editFailed,
    rename,
    remove,
  };
}

export type ChatState = ReturnType<typeof useChat>;
