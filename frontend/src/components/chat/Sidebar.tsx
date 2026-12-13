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

  return (
    <nav className="flex h-full flex-col" aria-label="Conversations">
      <div className="flex items-center justify-between px-4 pt-4 pb-3">
        <Link href="/chat/" onClick={(e) => (e.preventDefault(), props.onNew())} aria-label="Inferno, new chat">
          <Wordmark size="sm" />
        </Link>
        <button
          type="button"
          onClick={props.onNew}
          className="grid h-8 w-8 place-items-center rounded-lg text-ink-2 transition hover:bg-paper hover:text-ink"
          aria-label="New chat (Ctrl+Shift+O)"
          title="New chat (Ctrl+Shift+O)"
          data-testid="new-chat"
        >
          <MessageSquarePlus className="h-[18px] w-[18px]" aria-hidden />
        </button>
      </div>

      <div className="px-3 pb-2">
        <label className="flex items-center gap-2 rounded-lg border border-line bg-paper px-2.5 py-1.5 text-sm focus-within:border-line-strong">
          <Search className="h-3.5 w-3.5 text-muted" aria-hidden />
          <input
            ref={filterRef}
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            onKeyDown={(e) => e.key === "Escape" && (setFilter(""), e.currentTarget.blur())}
            placeholder="Filter"
            className="w-full bg-transparent outline-none placeholder:text-muted"
            aria-label="Filter conversations (Ctrl+K)"
          />
          <kbd className="num hidden rounded border border-line px-1 text-[10px] text-muted sm:inline">Ctrl K</kbd>
        </label>
      </div>

      <div className="quiet-scroll flex-1 overflow-y-auto px-2 pb-4">
        {listState === "loading" && (
          <ul className="space-y-1.5 px-2 pt-3" aria-label="Loading conversations">
            {[70, 55, 80, 45].map((w) => (
              <li key={w} className="h-6 animate-pulse rounded-md bg-line/60" style={{ width: `${w}%` }} />
            ))}
          </ul>
        )}
        {typeof listState === "object" && (
          <div className="mx-2 mt-3 rounded-lg border border-line bg-paper p-3 text-xs text-ink-2">
            Couldn&rsquo;t load your conversations.{" "}
            <button onClick={props.onRetryList} className="font-semibold text-ember-ink underline">
              Retry
            </button>
          </div>
        )}
        {listState === "ready" && conversations.length === 0 && (
          <p className="px-3 pt-4 text-xs leading-relaxed text-muted">
            No conversations yet. They appear here as soon as you send a first message, and are kept for 30 days.
          </p>
        )}
        {listState === "ready" && conversations.length > 0 && groups.length === 0 && (
          <p className="px-3 pt-4 text-xs text-muted">Nothing matches &ldquo;{filter}&rdquo;.</p>
        )}
        {groups.map(([label, items]) => (
          <section key={label} className="mt-3">
            <h3 className="px-3 pb-1 text-[11px] font-semibold tracking-wider text-muted uppercase">{label}</h3>
            <ul>
              {items.map((c) => (
                <Item
                  key={c.id}
                  c={c}
                  active={c.id === currentId}
                  onSelect={() => props.onSelect(c.id)}
                  onRename={(t) => props.onRename(c.id, t)}
                  onDelete={() => props.onDelete(c.id)}
                />
              ))}
            </ul>
          </section>
        ))}
      </div>

      <div className="border-t border-line p-3">
        <div className="flex items-center gap-2.5 px-1">
          <span className="grid h-8 w-8 shrink-0 place-items-center rounded-full bg-ink text-xs font-semibold text-paper">
            {displayName.slice(0, 1).toUpperCase()}
          </span>
          <div className="min-w-0 flex-1">
            <p className="truncate text-sm font-medium" data-testid="user-name">
              {displayName}
            </p>
            <p className="num truncate text-[11px] text-muted">
              {me.tier} tier{me.role === "admin" ? " / admin" : ""}
            </p>
          </div>
          <ThemeToggle />
        </div>
        <div className="mt-2 grid grid-cols-3 gap-1 text-xs">
          <FooterLink href="/settings/" icon={Settings2} label="Settings" />
          {me.role === "admin" ? <FooterLink href="/admin/" icon={Gauge} label="Admin" /> : <span />}
          <button
            onClick={props.onSignOut}
            className="flex items-center justify-center gap-1.5 rounded-md py-1.5 text-muted transition hover:bg-paper hover:text-ink"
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
      className="flex items-center justify-center gap-1.5 rounded-md py-1.5 text-muted transition hover:bg-paper hover:text-ink"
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
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const saveTitle = async () => {
    const t = title.trim();
    if (!t || t === c.title) return setMode("view");
    setBusy(true);
    const err = await onRename(t);
    setBusy(false);
    if (err) setProblem("Rename failed. Try again.");
    else setMode("view");
  };

  const confirmDelete = async () => {
    setBusy(true);
    const err = await onDelete();
    setBusy(false);
    if (err) setProblem("Delete failed. Try again.");
  };

  const base = `group/item relative flex items-center rounded-lg text-sm transition ${
    active ? "bg-card text-ink shadow-card" : "text-ink-2 hover:bg-paper"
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
            onKeyDown={(e) => e.key === "Escape" && (setTitle(c.title), setMode("view"))}
            onBlur={() => void saveTitle()}
            className="min-w-0 flex-1 rounded-md border border-ember bg-paper px-2 py-1 outline-none"
            aria-label="Conversation title"
            disabled={busy}
          />
          <button type="submit" className="grid h-7 w-7 place-items-center rounded-md hover:bg-paper-2" aria-label="Save title">
            <Check className="h-3.5 w-3.5" aria-hidden />
          </button>
        </form>
        {problem && <span className="sr-only" role="alert">{problem}</span>}
      </li>
    );
  }

  if (mode === "confirm") {
    return (
      <li className={`${base} flex-col items-stretch gap-1.5 bg-card p-2.5`}>
        <p className="text-xs text-ink-2">
          Delete <span className="font-semibold text-ink">{c.title || "Untitled"}</span>? This cannot be undone.
        </p>
        {problem && <p className="text-xs text-danger" role="alert">{problem}</p>}
        <div className="flex gap-1.5">
          <button
            onClick={() => void confirmDelete()}
            disabled={busy}
            className="flex-1 rounded-md bg-danger py-1 text-xs font-semibold text-white disabled:opacity-60"
            autoFocus
          >
            Delete
          </button>
          <button onClick={() => (setMode("view"), setProblem(null))} className="flex-1 rounded-md border border-line py-1 text-xs">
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
        className="min-w-0 flex-1 truncate px-3 py-2 text-left"
        aria-current={active ? "page" : undefined}
        title={c.title || "Untitled"}
      >
        {c.title || <span className="text-muted italic">Untitled</span>}
      </button>
      <span className="absolute right-1 hidden items-center gap-0.5 rounded-md bg-inherit group-focus-within/item:flex group-hover/item:flex">
        <button
          onClick={() => (setTitle(c.title), setProblem(null), setMode("rename"))}
          className="grid h-7 w-7 place-items-center rounded-md text-muted hover:bg-paper-2 hover:text-ink"
          aria-label={`Rename ${c.title || "Untitled"}`}
        >
          <Pencil className="h-3.5 w-3.5" aria-hidden />
        </button>
        <button
          onClick={() => (setProblem(null), setMode("confirm"))}
          className="grid h-7 w-7 place-items-center rounded-md text-muted hover:bg-paper-2 hover:text-danger"
          aria-label={`Delete ${c.title || "Untitled"}`}
        >
          {mode === "view" ? <Trash2 className="h-3.5 w-3.5" aria-hidden /> : <X className="h-3.5 w-3.5" aria-hidden />}
        </button>
      </span>
    </li>
  );
}
