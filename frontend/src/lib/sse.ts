/**
 * Incremental Server-Sent Events parser (the subset the gateway uses, per the
 * WHATWG EventSource rules): events end at a blank line; "data:" lines are
 * joined with "\n"; one optional space after the colon is dropped; lines
 * starting with ":" are comments (heartbeats); \n, \r\n and \r all end a line.
 * A chunk may end anywhere, even inside "\r\n" or a multi-byte character
 * (the caller decodes with a streaming TextDecoder).
 *
 * Each complete event's data is parsed as JSON; non-JSON data is reported
 * through onInvalid and skipped (never thrown mid-stream).
 */
export class SseParser<T = unknown> {
  private buffer = "";
  private data: string[] = [];
  private pendingCR = false;

  constructor(private readonly onInvalid: (raw: string) => void = () => {}) {}

  /** Feed decoded text; returns the events completed by it. */
  feed(chunk: string): T[] {
    const out: T[] = [];
    let text = chunk;
    if (this.pendingCR) {
      // The previous chunk ended with "\r": a "\n" right here belongs to it.
      if (text.startsWith("\n")) text = text.slice(1);
      this.pendingCR = false;
    }
    this.buffer += text;
    let start = 0;
    for (let i = 0; i < this.buffer.length; i++) {
      const c = this.buffer[i];
      if (c !== "\n" && c !== "\r") continue;
      const line = this.buffer.slice(start, i);
      if (c === "\r") {
        if (i + 1 === this.buffer.length) this.pendingCR = true;
        else if (this.buffer[i + 1] === "\n") i++;
      }
      start = i + 1;
      this.line(line, out);
    }
    this.buffer = this.buffer.slice(start);
    return out;
  }

  /** End of stream: an unterminated last event is dispatched (lenient). */
  flush(): T[] {
    const out: T[] = [];
    if (this.buffer) this.line(this.buffer, out);
    this.buffer = "";
    this.line("", out);
    return out;
  }

  private line(line: string, out: T[]): void {
    if (line === "") {
      if (this.data.length) {
        const raw = this.data.join("\n");
        this.data = [];
        try {
          out.push(JSON.parse(raw) as T);
        } catch {
          this.onInvalid(raw);
        }
      }
      return;
    }
    if (line.startsWith(":")) return;
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "data") this.data.push(value);
    // event:, id:, retry: are not used by the gateway.
  }
}
