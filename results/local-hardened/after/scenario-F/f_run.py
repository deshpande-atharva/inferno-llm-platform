"""Scenario F after: thinking ON on the hardened stack, same prompt and format as
results/local-baseline/scenarios/F/variant_max_tokens.txt. Non-stream, direct to the gateway,
API_KEY from the environment.   python3 f_run.py [URL] > variant_max_tokens.txt"""
import os
import sys
import time

import httpx

URL = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000") + "/v1/chat"
PROMPT = ("Explain in detail how TCP congestion control works, including slow start, congestion avoidance, "
          "fast retransmit and fast recovery.")
HEADERS = {"Authorization": "Bearer " + os.environ["API_KEY"]}

for max_tokens in (200, 512, 800):
    print("== thinking ON  max_tokens={}  {}  (POST {}, non-stream)".format(
        max_tokens, time.strftime("%H:%M:%S", time.gmtime()), URL), flush=True)
    print("prompt: " + PROMPT, flush=True)
    for i in range(3):
        start = time.time()
        r = httpx.post(URL, json={"messages": [{"role": "user", "content": PROMPT}], "max_tokens": max_tokens,
                                  "stream": False, "user_id": "scenario-f"}, headers=HEADERS, timeout=300)
        wall = (time.time() - start) * 1000
        if r.status_code != 200:
            print("req {}: status={} wall_ms={:.1f} body={}".format(i + 1, r.status_code, wall, r.text[:200]), flush=True)
            continue
        b = r.json()
        text = b.get("text") or ""
        print("req {}: status=200 total_ms={} ttft_ms={} output_tokens(all)={} thinking_tokens={} visible_tokens~{} "
              "text_chars={} empty={}".format(i + 1, b.get("total_ms"), b.get("ttft_ms"), b.get("output_tokens"),
                                              b.get("thinking_tokens"),
                                              (b.get("output_tokens") or 0) - (b.get("thinking_tokens") or 0),
                                              len(text), not text.strip()), flush=True)
        print("   text: " + repr(text[:300]), flush=True)
