/**
 * Syntax highlighting for answers: a small rehype plugin on lowlight with the
 * languages the model writes most. rehype-highlight would bundle highlight.js's
 * 37 "common" grammars (it imports them even when told to use fewer); this
 * keeps the lazily loaded Markdown chunk about half the size. Unknown
 * languages render as plain code.
 */
import type { Element, ElementContent, Root } from "hast";
import { toText } from "hast-util-to-text";
import bash from "highlight.js/lib/languages/bash";
import css from "highlight.js/lib/languages/css";
import go from "highlight.js/lib/languages/go";
import java from "highlight.js/lib/languages/java";
import javascript from "highlight.js/lib/languages/javascript";
import json from "highlight.js/lib/languages/json";
import python from "highlight.js/lib/languages/python";
import rust from "highlight.js/lib/languages/rust";
import sql from "highlight.js/lib/languages/sql";
import typescript from "highlight.js/lib/languages/typescript";
import xml from "highlight.js/lib/languages/xml";
import yaml from "highlight.js/lib/languages/yaml";
import { createLowlight } from "lowlight";
import { visit } from "unist-util-visit";

const lowlight = createLowlight({ bash, css, go, java, javascript, json, python, rust, sql, typescript, xml, yaml });
lowlight.registerAlias({
  bash: ["sh", "shell", "zsh", "console"],
  javascript: ["js", "jsx", "mjs"],
  typescript: ["ts", "tsx"],
  python: ["py"],
  xml: ["html", "svg"],
  yaml: ["yml"],
  rust: ["rs"],
});

function languageOf(node: Element): string | null {
  const classes = node.properties.className;
  if (!Array.isArray(classes)) return null;
  for (const c of classes) {
    const m = /^lang(?:uage)?-(.+)$/.exec(String(c));
    if (m) return m[1]!.toLowerCase();
  }
  return null;
}

export default function rehypeHighlightSome() {
  return (tree: Root) => {
    visit(tree, "element", (node: Element, _i, parent) => {
      if (node.tagName !== "code" || !parent || parent.type !== "element" || parent.tagName !== "pre") return;
      const lang = languageOf(node);
      if (!lang || !lowlight.registered(lang)) return;
      const classes = Array.isArray(node.properties.className) ? node.properties.className : [];
      node.properties.className = ["hljs", ...classes];
      const result = lowlight.highlight(lang, toText(node, { whitespace: "pre" }));
      if (result.children.length > 0) node.children = result.children as ElementContent[];
    });
  };
}
