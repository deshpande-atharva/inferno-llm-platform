import { SseParser } from "@/lib/sse";

const ev = (o: object) => `data: ${JSON.stringify(o)}\n\n`;

test("whole events in one chunk", () => {
  const p = new SseParser();
  expect(p.feed(ev({ type: "delta", text: "a" }) + ev({ type: "done" }))).toEqual([
    { type: "delta", text: "a" },
    { type: "done" },
  ]);
});

test("an event split at every possible byte boundary", () => {
  const stream = ev({ type: "delta", text: "hello" }) + ev({ type: "delta", text: "world" }) + ev({ type: "done" });
  for (let cut = 1; cut < stream.length; cut++) {
    const p = new SseParser();
    const out = [...p.feed(stream.slice(0, cut)), ...p.feed(stream.slice(cut)), ...p.flush()];
    expect(out).toHaveLength(3);
  }
});

test("one character at a time", () => {
  const p = new SseParser();
  const out: unknown[] = [];
  for (const c of ev({ type: "delta", text: "x" })) out.push(...p.feed(c));
  expect(out).toEqual([{ type: "delta", text: "x" }]);
});

test("CRLF and CR line endings, including a CRLF split across chunks", () => {
  const p = new SseParser();
  expect(p.feed('data: {"a":1}\r')).toEqual([]);
  expect(p.feed('\n\r\ndata: {"b":2}\r\r')).toEqual([{ a: 1 }, { b: 2 }]);
});

test("comments (heartbeats) ignored, no space after colon, other fields ignored", () => {
  const p = new SseParser();
  expect(p.feed(': ping\n\nevent: message\nid: 7\ndata:{"ok":true}\n\n')).toEqual([{ ok: true }]);
});

test("multi-line data is joined with newlines", () => {
  const p = new SseParser();
  expect(p.feed('data: {"text":\ndata: "two lines"}\n\n')).toEqual([{ text: "two lines" }]);
});

test("invalid JSON is reported, not thrown, and the stream continues", () => {
  const bad: string[] = [];
  const p = new SseParser((raw) => bad.push(raw));
  expect(p.feed("data: [DONE]\n\n" + ev({ type: "done" }))).toEqual([{ type: "done" }]);
  expect(bad).toEqual(["[DONE]"]);
});

test("unterminated last event is dispatched on flush", () => {
  const p = new SseParser();
  expect(p.feed('data: {"type":"done"}')).toEqual([]);
  expect(p.flush()).toEqual([{ type: "done" }]);
});

test("blank lines without data dispatch nothing", () => {
  expect(new SseParser().feed("\n\n\r\n")).toEqual([]);
});
