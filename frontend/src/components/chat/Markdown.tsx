"use client";

import { memo, useRef } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import rehypeHighlightSome from "@/lib/highlight";
import remarkGfm from "remark-gfm";
import { CopyButton } from "./CopyButton";

function CodeBlock({ children, className }: { children?: React.ReactNode; className?: string }) {
  const ref = useRef<HTMLPreElement>(null);
  // react-markdown passes <code class="language-x hljs"> as the only child.
  const child = Array.isArray(children) ? children[0] : children;
  const codeClass = (child as { props?: { className?: string } } | undefined)?.props?.className ?? "";
  const lang = /language-([\w+#-]+)/.exec(codeClass)?.[1];
  return (
    <div className="group/code my-4 rounded-xl bg-code">
      {/* Its own row, not floated over the code: long lines never run under it. */}
      <div className="flex h-8 items-center justify-end gap-1 px-2 pt-2">
        {lang && <span className="num px-1 text-xs text-muted group-hover/code:hidden group-focus-within/code:hidden">{lang}</span>}
        <CopyButton
          getText={() => ref.current?.innerText ?? ""}
          label="Copy code"
          className="hidden group-hover/code:inline-flex group-focus-within/code:inline-flex [@media(hover:none)]:inline-flex"
        />
      </div>
      <pre ref={ref} className={`quiet-scroll overflow-x-auto px-4 pt-1 pb-4 text-sm ${className ?? ""}`}>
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
      <ReactMarkdown remarkPlugins={[remarkGfm]} rehypePlugins={[rehypeHighlightSome]} components={components}>
        {text}
      </ReactMarkdown>
    </div>
  );
});
