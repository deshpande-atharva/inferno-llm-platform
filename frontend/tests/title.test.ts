import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { autoTitle } from "@/lib/title";

// The gateway's test runs the same file: the UI's instant title matches the saved one.
const FIXTURE = path.resolve(__dirname, "../../services/gateway/tests/data/auto_title_cases.json");
const { default_words, cases } = JSON.parse(readFileSync(FIXTURE, "utf8")) as {
  default_words: number;
  cases: { in: string; out: string; words?: number }[];
};

describe("autoTitle (shared cases with the gateway)", () => {
  it.each(cases)("$in", (c) => {
    expect(autoTitle(c.in, c.words ?? default_words)).toBe(c.out);
  });
});
