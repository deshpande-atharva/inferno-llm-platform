"use client";

import { Check, Copy } from "lucide-react";
import { memo, useRef, useState } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import rehypeHighlight from "rehype-highlight";
import remarkGfm from "remark-gfm";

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
      className={`inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-xs text-muted transition hover:bg-paper-2 hover:text-ink ${className}`}
      aria-label={copied ? "Copied" : label}
    >
      {copied ? <Check className="h-3.5 w-3.5 text-ok" aria-hidden /> : <Copy className="h-3.5 w-3.5" aria-hidden />}
      <span>{copied ? "Copied" : label}</span>
    </button>
  );
}

function CodeBlock({ children, className }: { children?: React.ReactNode; className?: string }) {
  const ref = useRef<HTMLPreElement>(null);
  // react-markdown passes <code class="language-x hljs"> as the only child.
  const child = Array.isArray(children) ? children[0] : children;
  const codeClass = (child as { props?: { className?: string } } | undefined)?.props?.className ?? "";
  const lang = /language-([\w+#-]+)/.exec(codeClass)?.[1];
  return (
    <div className="group/code not-prose relative my-4 overflow-hidden rounded-xl border border-line bg-code">
      <div className="flex items-center justify-between border-b border-line px-3 py-1.5">
        <span className="num text-[11px] tracking-wide text-muted uppercase">{lang ?? "text"}</span>
        <CopyButton getText={() => ref.current?.innerText ?? ""} label="Copy code" />
      </div>
      <pre ref={ref} className={`quiet-scroll overflow-x-auto px-4 py-3 text-[13px] leading-relaxed ${className ?? ""}`}>
        {children}
      </pre>
    </div>
  );
}

const components: Components = {
  pre: ({ children, className }) => <CodeBlock className={className}>{children}</CodeBlock>,
  code: ({ children, className }) => <code className={`num ${className ?? ""}`}>{children}</code>,
  a: ({ children, href }) => (
    <a href={href} target="_blank" rel="noopener noreferrer nofollow">
      {children}
    </a>
  ),
  table: ({ children }) => (
    <div className="quiet-scroll overflow-x-auto">
      <table>{children}</table>
    </div>
  ),
};

/** Model output as Markdown. Raw HTML is NOT rendered (react-markdown's
 *  default), and unsafe URLs (javascript:) are dropped: model text is untrusted. */
export const Markdown = memo(function Markdown({ text, streaming = false }: { text: string; streaming?: boolean }) {
  return (
    <div className={`prose-inferno ${streaming ? "is-streaming" : ""}`}>
      <ReactMarkdown remarkPlugins={[remarkGfm]} rehypePlugins={[[rehypeHighlight, { detect: false, ignoreMissing: true }]]} components={components}>
        {text}
      </ReactMarkdown>
    </div>
  );
});
