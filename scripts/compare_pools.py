"""Phase 6: the same prompts answered by the fast and the smart pool, side by side.

One request at a time (no load), non-streaming, through the gateway with the
request field "model". A fallback (the other pool answered) is recorded, not
hidden. Writes a readable text file and the raw JSON.

  API_KEY=... python3 scripts/compare_pools.py --url http://127.0.0.1:8080 \
      --out results/local-pools/side-by-side
"""
import argparse
import json
import os
import sys
import textwrap

import httpx

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from measure_throughput import auth_headers, default_url  # noqa: E402

# Short, checkable tasks where a bigger model is expected to differ: arithmetic
# reasoning, a constraint, code, a fact with a trap, and a summary.
PROMPTS = [
    "A train leaves at 14:35 and arrives at 17:10. The trip has a 12-minute stop. "
    "How many minutes is the train moving? Answer with the number and one line of working.",
    "Write exactly three bullet points on why rate limiting by tokens is better than by requests "
    "for an LLM API. No more than 15 words per bullet.",
    "Write a Python function is_palindrome(s) that ignores case, spaces and punctuation. Code only.",
    "Which is heavier, a kilogram of feathers or a kilogram of steel? One sentence.",
    "Summarize in two sentences: Little's law says the average number of items in a system equals "
    "the arrival rate times the average time each item spends in the system. It holds for any "
    "stable system regardless of the arrival distribution.",
]


def ask(client: httpx.Client, url: str, prompt: str, model: str, max_tokens: int) -> dict:
    body = {"messages": [{"role": "user", "content": prompt}], "max_tokens": max_tokens,
            "stream": False, "user_id": "compare", "model": model}
    resp = client.post(url + "/v1/chat", json=body)
    if resp.status_code != 200:
        return {"model": model, "status": resp.status_code, "error": resp.text[:300]}
    data = resp.json()
    return {
        "model": model,
        "served": data.get("model"),
        "fallback": bool(data.get("fallback")),
        "text": data.get("text", ""),
        "output_tokens": data.get("output_tokens"),
        "ttft_ms": data.get("ttft_ms"),
        "total_ms": data.get("total_ms"),
        "tokens_per_second": data.get("tokens_per_second"),
    }


def render(rows: list[dict]) -> str:
    lines = ["Fast vs Smart, same prompt, one request at a time (no load).", ""]
    for i, row in enumerate(rows, 1):
        lines.append("=" * 78)
        lines.append("Prompt {}: {}".format(i, row["prompt"]))
        for answer in row["answers"]:
            lines.append("-" * 78)
            if "error" in answer:
                lines.append("[{}] HTTP {}: {}".format(answer["model"], answer["status"], answer["error"]))
                continue
            served = answer["served"] + (" (FALLBACK)" if answer["fallback"] else "")
            lines.append("[{} -> served by {}] {} tokens, TTFT {} ms, {} tok/s, total {} ms".format(
                answer["model"], served, answer["output_tokens"], answer["ttft_ms"],
                answer["tokens_per_second"], answer["total_ms"]))
            for para in answer["text"].strip().splitlines() or [""]:
                lines.extend(textwrap.wrap(para, 76, replace_whitespace=False) or [""])
        lines.append("")
    return "\n".join(lines) + "\n"


def to_ascii(text: str) -> str:
    """Repo files are ASCII only; model output may contain typographic characters."""
    table = {0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"', 0x2013: "-", 0x2014: "--",
             0x2026: "...", 0x00D7: "x", 0x2192: "->", 0x2264: "<=", 0x2265: ">=", 0x00A0: " "}
    return text.translate(table).encode("ascii", "replace").decode("ascii")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=default_url(os.environ))
    parser.add_argument("--out", default="results/local-pools/side-by-side")
    parser.add_argument("--max-tokens", type=int, default=400)
    args = parser.parse_args()
    url = args.url.rstrip("/")
    rows = []
    with httpx.Client(timeout=httpx.Timeout(300.0), headers=auth_headers(os.environ)) as client:
        for prompt in PROMPTS:
            answers = [ask(client, url, prompt, model, args.max_tokens) for model in ("fast", "smart")]
            rows.append({"prompt": prompt, "answers": answers})
            print("prompt {} done".format(len(rows)), flush=True)
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "answers.json"), "w") as fh:
        fh.write(to_ascii(json.dumps(rows, indent=2, ensure_ascii=False)) + "\n")
    with open(os.path.join(args.out, "answers.txt"), "w") as fh:
        fh.write(to_ascii(render(rows)))
    print("wrote {}".format(args.out))


if __name__ == "__main__":
    main()
