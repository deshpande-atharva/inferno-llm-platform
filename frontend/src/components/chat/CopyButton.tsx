"use client";

import { Check, Copy } from "lucide-react";
import { useState } from "react";

/** Copy text to the clipboard, with a fallback for non-secure contexts. */
export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  }
}

export function CopyButton({ getText, label = "Copy", className = "" }: { getText: () => string; label?: string; className?: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      onClick={async () => {
        if (await copyText(getText())) {
          setCopied(true);
          setTimeout(() => setCopied(false), 1400);
        }
      }}
      className={`inline-flex h-7 items-center gap-1 rounded-md px-2 text-xs text-muted transition-colors hover:bg-paper-2 hover:text-ink ${className}`}
      aria-label={copied ? "Copied" : label}
    >
      {copied ? <Check className="h-3.5 w-3.5" aria-hidden /> : <Copy className="h-3.5 w-3.5" aria-hidden />}
      <span>{copied ? "Copied" : label}</span>
    </button>
  );
}
