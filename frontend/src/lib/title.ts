/**
 * Auto-title, the same rule as the gateway's auto_title (conversations.py):
 * the first N words of the first message, markdown marks dropped, trailing
 * punctuation trimmed, "..." for a cut. The UI shows it as soon as the stream
 * opens; the server's copy replaces it when the turn is saved. Both sides run
 * services/gateway/tests/data/auto_title_cases.json.
 */
export const MAX_TITLE_CHARS = 80;
const NOISE = /[`*_#>~[\]]+/g;
const TRAILING = /[,;:.\-([{"']+$/;

export function titleFrom(content: string): string {
  const text = content.split(/\s+/).filter(Boolean).join(" ");
  return text.length <= MAX_TITLE_CHARS ? text : text.slice(0, MAX_TITLE_CHARS - 3) + "...";
}

export function autoTitle(content: string, words = 6): string {
  if (words <= 0) return "";
  const tokens = content.replace(NOISE, " ").split(/\s+/).filter(Boolean);
  const kept = tokens.slice(0, words);
  const last = kept.pop();
  if (last === undefined) return "";
  kept.push(last.replace(TRAILING, "") || last);
  const cut = tokens.length > words;
  let title = kept.join(" ").trim();
  const first = title.charAt(0);
  if (first !== first.toUpperCase()) title = first.toUpperCase() + title.slice(1);
  if (cut && !/[?!]$/.test(title)) title += "...";
  return titleFrom(title);
}
