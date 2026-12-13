"use client";

import { Check, Gauge, LogOut, MessageSquarePlus, Pencil, Search, Settings2, Trash2, X } from "lucide-react";
import Link from "next/link";
import { forwardRef, useImperativeHandle, useMemo, useRef, useState } from "react";
import { Wordmark } from "@/components/Wordmark";
import { ThemeToggle } from "@/components/ThemeToggle";
import type { GatewayError } from "@/lib/errors";
import type { Conversation, Me } from "@/lib/types";

export interface SidebarHandle {
  focusFilter: () => void;
}

interface Props {
  conversations: Conversation[];
  listState: "loading" | "ready" | GatewayError;
  currentId: string | null;
  me: Me;
  displayName: string;
  onSelect: (id: string) => void;
  onNew: () => void;
  onRename: (id: string, title: string) => Promise<GatewayError | null>;
  onDelete: (id: string) => Promise<GatewayError | null>;
  onRetryList: () => void;
  onSignOut: () => void;
}

const DAY = 86400;

function groupOf(c: Conversation, now: number): string {
  const start = new Date(now * 1000);
  start.setHours(0, 0, 0, 0);
  const today = start.getTime() / 1000;
  if (c.updated_at >= today) return "Today";
  if (c.updated_at >= today - DAY) return "Yesterday";
  if (c.updated_at >= today - 7 * DAY) return "Previous 7 days";
  return "Older";
}

export const Sidebar = forwardRef<SidebarHandle, Props>(function Sidebar(props, ref) {
  const { conversations, listState, currentId, me, displayName } = props;
  const [filter, setFilter] = useState("");
  const filterRef = useRef<HTMLInputElement>(null);
  useImperativeHandle(ref, () => ({ focusFilter: () => filterRef.current?.focus() }));

  const groups = useMemo(() => {
    const now = Date.now() / 1000;
    const q = filter.trim().toLowerCase();
    const sorted = [...conversations]
      .filter((c) => !q || (c.title || "untitled").toLowerCase().includes(q))
      .sort((a, b) => b.updated_at - a.updated_at);
    const out: [string, Conversation[]][] = [];
    for (const c of sorted) {
      const g = groupOf(c, now);
      const last = out[out.length - 1];
      if (last && last[0] === g) last[1].push(c);
      else out.push([g, [c]]);
    }
    return out;
  }, [conversations, filter]);

  // Rename/delete are optimistic; a refusal comes back here as one line.
  const [note, setNote] = useState<string | null>(null);
  const report = async (p: Promise<GatewayError | null>, message: string) => {
    const err = await p;
    if (err) {
      setNote(message);
      setTimeout(() => setNote(null), 5000);
    }
    return null;
  };

  return (
    <nav className="flex h-full flex-col" aria-label="Conversations">
      <div className="flex h-14 items-center justify-between px-4">
        <Link href="/chat/" onClick={(e) => (e.preventDefault(), props.onNew())} aria-label="Inferno, new chat">
          <Wordmark size="sm" />
        </Link>
        <button
          type="button"
          onClick={props.onNew}
          className="grid h-8 w-8 place-items-center rounded-md text-ink-2 transition-colors hover:bg-paper hover:text-ink"
          aria-label="New chat (Ctrl+Shift+O)"
          title="New chat (Ctrl+Shift+O)"
          data-testid="new-chat"
        >
          <MessageSquarePlus className="h-4 w-4" aria-hidden />
        </button>
      </div>

      <div className="px-3 pb-2">
        <label className="flex h-8 items-center gap-2 rounded-md border border-line bg-paper px-2 text-base focus-within:outline-2 focus-within:outline-offset-2 focus-within:outline-accent">
          <Search className="h-3.5 w-3.5 text-muted" aria-hidden />
          <input
            ref={filterRef}
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            onKeyDown={(e) => e.key === "Escape" && (setFilter(""), e.currentTarget.blur())}
            placeholder="Filter"
            className="w-full bg-transparent outline-none focus-visible:outline-none placeholder:text-muted"
            aria-label="Filter conversations (Ctrl+K)"
          />
          <kbd className="num hidden rounded-sm border border-line px-1 text-xs whitespace-nowrap text-muted sm:inline">Ctrl K</kbd>
        </label>
      </div>

      <div className="quiet-scroll flex-1 overflow-y-auto px-2 pb-4">
        {note && (
          <p role="alert" className="mx-2 mt-4 rounded-md border border-line p-3 text-sm text-ink-2">
            {note}
          </p>
        )}
        {listState === "loading" && (
          <ul className="space-y-2 px-2 pt-4" aria-label="Loading conversations">
            {[70, 55, 80, 45].map((w) => (
              <li key={w} className="h-6 rounded-md bg-line/60" style={{ width: `${w}%` }} />
            ))}
          </ul>
        )}
        {typeof listState === "object" && (
          <div className="mx-2 mt-4 rounded-md border border-line p-3 text-sm text-ink-2">
            Couldn&rsquo;t load your conversations.{" "}
            <button onClick={props.onRetryList} className="underline underline-offset-2">
              Retry
            </button>
          </div>
        )}
        {listState === "ready" && conversations.length === 0 && (
          <p className="px-2 pt-4 text-sm text-muted">
            No conversations yet.
          </p>
        )}
        {listState === "ready" && conversations.length > 0 && groups.length === 0 && (
          <p className="px-2 pt-4 text-sm text-muted">Nothing matches &ldquo;{filter}&rdquo;.</p>
        )}
        {groups.map(([label, items]) => (
          <section key={label} className="mt-4">
            <h3 className="px-2 pb-1 text-xs text-muted">{label}</h3>
            <ul>
              {items.map((c) => (
                <Item
                  key={c.id}
                  c={c}
                  active={c.id === currentId}
                  onSelect={() => props.onSelect(c.id)}
                  onRename={(t) => report(props.onRename(c.id, t), `Couldn't rename "${c.title || "New chat"}". Try again.`)}
                  onDelete={() => report(props.onDelete(c.id), `Couldn't delete "${c.title || "New chat"}". Try again.`)}
                />
              ))}
            </ul>
          </section>
        ))}
      </div>

      <div className="border-t border-line p-3">
        <div className="flex items-center gap-2 px-1">
          <span className="grid h-8 w-8 shrink-0 place-items-center rounded-full bg-ink text-xs font-medium text-paper">
            {displayName.slice(0, 1).toUpperCase()}
          </span>
          <div className="min-w-0 flex-1">
            <p className="truncate text-base font-medium" data-testid="user-name">
              {displayName}
            </p>
            <p className="truncate text-xs text-muted">
              {me.tier} tier{me.role === "admin" ? " / admin" : ""}
            </p>
          </div>
          <ThemeToggle />
        </div>
        <div className="mt-2 grid grid-cols-3 gap-1 text-sm">
          <FooterLink href="/settings/" icon={Settings2} label="Settings" />
          {me.role === "admin" ? <FooterLink href="/admin/" icon={Gauge} label="Admin" /> : <span />}
          <button
            onClick={props.onSignOut}
            className="flex h-8 items-center justify-center gap-1 rounded-md text-muted transition-colors hover:bg-paper hover:text-ink"
          >
            <LogOut className="h-3.5 w-3.5" aria-hidden /> Sign out
          </button>
        </div>
      </div>
    </nav>
  );
});

function FooterLink({ href, icon: Icon, label }: { href: string; icon: typeof Gauge; label: string }) {
  return (
    <Link
      href={href}
      className="flex h-8 items-center justify-center gap-1 rounded-md text-muted transition-colors hover:bg-paper hover:text-ink"
    >
      <Icon className="h-3.5 w-3.5" aria-hidden /> {label}
    </Link>
  );
}

function Item({
  c,
  active,
  onSelect,
  onRename,
  onDelete,
}: {
  c: Conversation;
  active: boolean;
  onSelect: () => void;
  onRename: (title: string) => Promise<GatewayError | null>;
  onDelete: () => Promise<GatewayError | null>;
}) {
  const [mode, setMode] = useState<"view" | "rename" | "confirm">("view");
  const [title, setTitle] = useState(c.title);
  const editing = useRef(false); // submit and blur both end a rename: save once

  const saveTitle = () => {
    if (!editing.current) return;
    editing.current = false;
    const t = title.trim();
    setMode("view");
    if (t && t !== c.title) void onRename(t);
  };

  const confirmDelete = () => {
    setMode("view");
    void onDelete();
  };

  const base = `group/item relative flex items-center rounded-md text-base transition-colors ${
    active ? "bg-card text-ink shadow-[inset_2px_0_0_var(--accent)]" : "text-ink-2 hover:bg-paper"
  }`;

  if (mode === "rename") {
    return (
      <li className={base}>
        <form
          className="flex w-full items-center gap-1 p-1"
          onSubmit={(e) => {
            e.preventDefault();
            void saveTitle();
          }}
        >
          <input
            autoFocus
            value={title}
            maxLength={80}
            onChange={(e) => setTitle(e.target.value)}
            onKeyDown={(e) => e.key === "Escape" && ((editing.current = false), setTitle(c.title), setMode("view"))}
            onBlur={() => void saveTitle()}
            className="h-7 min-w-0 flex-1 rounded-md border border-field bg-paper px-2"
            aria-label="Conversation title"
          />
          <button type="submit" className="grid h-7 w-7 place-items-center rounded-md hover:bg-paper-2" aria-label="Save title">
            <Check className="h-3.5 w-3.5" aria-hidden />
          </button>
        </form>
      </li>
    );
  }

  if (mode === "confirm") {
    return (
      <li className={`${base} flex-col items-stretch gap-2 bg-card p-3`}>
        <p className="text-sm text-ink-2">
          Delete <span className="font-medium text-ink">{c.title || "New chat"}</span>? This can&rsquo;t be undone.
        </p>
        <div className="flex gap-2">
          <button
            onClick={() => void confirmDelete()}
            className="h-7 flex-1 rounded-md bg-danger text-sm font-medium text-accent-fg disabled:opacity-60"
            autoFocus
          >
            Delete
          </button>
          <button onClick={() => setMode("view")} className="h-7 flex-1 rounded-md border border-field text-sm">
            Keep
          </button>
        </div>
      </li>
    );
  }

  return (
    <li className={base}>
      <button
        onClick={onSelect}
        className="h-8 min-w-0 flex-1 truncate px-2 text-left"
        aria-current={active ? "page" : undefined}
        title={c.title || "New chat"}
      >
        {c.title || <span className="text-muted">New chat</span>}
      </button>
      <span className="absolute right-1 hidden items-center gap-0.5 rounded-md bg-inherit group-focus-within/item:flex group-hover/item:flex">
        <button
          onClick={() => ((editing.current = true), setTitle(c.title), setMode("rename"))}
          className="grid h-7 w-7 place-items-center rounded-md text-muted hover:bg-paper-2 hover:text-ink"
          aria-label={`Rename ${c.title || "New chat"}`}
        >
          <Pencil className="h-3.5 w-3.5" aria-hidden />
        </button>
        <button
          onClick={() => setMode("confirm")}
          className="grid h-7 w-7 place-items-center rounded-md text-muted hover:bg-paper-2 hover:text-danger"
          aria-label={`Delete ${c.title || "New chat"}`}
        >
          {mode === "view" ? <Trash2 className="h-3.5 w-3.5" aria-hidden /> : <X className="h-3.5 w-3.5" aria-hidden />}
        </button>
      </span>
    </li>
  );
}
