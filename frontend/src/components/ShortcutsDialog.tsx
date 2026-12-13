"use client";

import { X } from "lucide-react";
import { useEffect, useRef } from "react";

export const SHORTCUTS: [string, string][] = [
  ["Enter", "Send"],
  ["Shift + Enter", "New line"],
  ["Esc", "Stop the answer"],
  ["Up (empty box)", "Edit your last message"],
  ["Ctrl + Shift + O", "New chat"],
  ["Ctrl + K", "Filter conversations"],
  ["Ctrl + B", "Show or hide the sidebar"],
  ["Ctrl + Shift + C", "Copy the last answer"],
  ["/", "Focus the message box"],
  ["Ctrl + /", "This list"],
];

export function ShortcutsDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const d = ref.current;
    if (!d) return;
    if (open && !d.open) d.showModal();
    if (!open && d.open) d.close();
  }, [open]);
  return (
    <dialog
      ref={ref}
      onClose={onClose}
      onClick={(e) => e.target === ref.current && onClose()}
      className="m-auto w-[min(420px,92vw)] rounded-2xl border border-line bg-card p-0 text-ink shadow-card backdrop:bg-black/30 backdrop:backdrop-blur-[2px]"
    >
      <div className="flex items-center justify-between border-b border-line px-5 py-3.5">
        <h2 className="display text-lg">Keyboard shortcuts</h2>
        <button onClick={onClose} className="grid h-7 w-7 place-items-center rounded-md text-muted hover:bg-paper-2" aria-label="Close">
          <X className="h-4 w-4" aria-hidden />
        </button>
      </div>
      <dl className="grid grid-cols-[auto_1fr] gap-x-6 gap-y-2.5 px-5 py-4 text-sm">
        {SHORTCUTS.map(([k, v]) => (
          <div key={k} className="contents">
            <dt>
              <kbd className="num rounded-md border border-line-strong bg-paper px-1.5 py-0.5 text-[11px]">{k}</kbd>
            </dt>
            <dd className="text-ink-2">{v}</dd>
          </div>
        ))}
      </dl>
      <p className="border-t border-line px-5 py-3 text-xs text-muted">On a Mac, Cmd works wherever Ctrl is shown.</p>
    </dialog>
  );
}
