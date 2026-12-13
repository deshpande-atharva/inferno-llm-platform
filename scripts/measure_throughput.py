"""Measure the two numbers every spec decision depends on.

  1. Single-slot speed: one request alone. Tokens/s and time to first token.
  2. Full-load speed: SLOTS requests at once. Per-request tokens/s drops
     because all slots share the same vCPUs. Aggregate tokens/s is what the
     server can really deliver.

Then it applies Little's Law to your own numbers:
  slots_needed = arrival_rate x avg_seconds_per_request
  max_sustainable_rate = slots / avg_seconds_per_request

Usage (auth_mode=api_key: export API_KEY first; it is sent as Authorization: Bearer):
  python3 scripts/measure_throughput.py --url http://$ALB_DNS --slots 4
  python3 scripts/measure_throughput.py --url http://127.0.0.1:8080 --slots 4   # LOCAL platform

Phase 6 model pools: --model fast|smart sends the request field "model" (left
out without the flag, so the professor's request is unchanged). A request the
gateway answered from ANOTHER pool (gpu_fallback, "fallback": true) counts as
failed, so the smart pool's numbers are never fast's in disguise. --json PATH
writes the numbers for results/.
"""
import argparse
import asyncio
import json
import os
import statistics
import time

import httpx

PROMPT = (
    "Explain in detail how TCP congestion control works, including slow start, "
    "congestion avoidance, fast retransmit and fast recovery."
)


def default_url(env) -> str:
    """ALB_DNS is a bare host name on AWS; locally it may be host:port or a full URL."""
    dns = (env.get("ALB_DNS") or "").strip().rstrip("/")
    if not dns:
        return "http://localhost:8000"
    return dns if dns.startswith(("http://", "https://")) else "http://" + dns


def auth_headers(env) -> dict:
    """Authorization header for auth_mode=api_key, from API_KEY (scripts/mint_api_key.py)."""
    key = (env.get("API_KEY") or "").strip()
    return {"Authorization": "Bearer " + key} if key else {}


async def one_request(client, url, max_tokens, model=None):
    body = {
        "messages": [{"role": "user", "content": PROMPT}],
        "max_tokens": max_tokens,
        "stream": False,
        "user_id": "measure",
    }
    if model:
        body["model"] = model
    start = time.time()
    resp = await client.post(url + "/v1/chat", json=body)
    wall = time.time() - start
    if resp.status_code != 200:
        return {"ok": False, "status": resp.status_code, "wall": wall}
    data = resp.json()
    if model and (data.get("fallback") or data.get("model", model) != model):
        return {"ok": False, "status": "fallback to {}".format(data.get("model")), "wall": wall}
    return {
        "ok": True,
        "wall": wall,
        "tokens": data.get("output_tokens") or 0,
        "ttft_ms": data.get("ttft_ms") or 0,
        "tps": data.get("tokens_per_second") or 0,
    }


def summarize(label, results):
    ok = [r for r in results if r["ok"]]
    failed = len(results) - len(ok)
    if not ok:
        print("{}: all {} requests failed: {}".format(label, len(results), [r.get("status") for r in results]))
        return None
    walls = [r["wall"] for r in ok]
    print("{}:".format(label))
    print("  requests ok / failed      : {} / {}".format(len(ok), failed))
    print("  output tokens (median)    : {:.0f}".format(statistics.median(r["tokens"] for r in ok)))
    print("  TTFT ms (median)          : {:.0f}".format(statistics.median(r["ttft_ms"] for r in ok)))
    print("  tokens/s per request (med): {:.1f}".format(statistics.median(r["tps"] for r in ok)))
    print("  seconds per request (med) : {:.1f}".format(statistics.median(walls)))
    return ok


def numbers(ok, total) -> dict:
    """Medians of the successful requests (for --json)."""
    return {
        "ok": len(ok), "failed": total - len(ok),
        "output_tokens": statistics.median(r["tokens"] for r in ok),
        "ttft_ms": round(statistics.median(r["ttft_ms"] for r in ok), 1),
        "tps": round(statistics.median(r["tps"] for r in ok), 2),
        "seconds": round(statistics.median(r["wall"] for r in ok), 2),
    }


def write_json(path, data) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")


async def measure(client, url, slots, max_tokens=200, repeats=3, model=None):
    """Phase 1 (one at a time) + Phase 2 (all slots busy). Prints the two summaries
    and returns the --json numbers, or None if either phase had no successful request.
    Also used by eval/ (Phase 7a)."""
    print("Warming up (first request may include model page-in)...")
    await one_request(client, url, 16, model)

    single = []
    for _ in range(repeats):
        single.append(await one_request(client, url, max_tokens, model))
    single_ok = summarize("Phase 1 - one request at a time", single)

    print()
    start = time.time()
    full = await asyncio.gather(*[one_request(client, url, max_tokens, model) for _ in range(slots)])
    elapsed = time.time() - start
    full_ok = summarize("Phase 2 - {} requests at once (all slots busy)".format(slots), full)

    if not single_ok or not full_ok:
        return None

    total_tokens = sum(r["tokens"] for r in full_ok)
    aggregate = total_tokens / elapsed
    single_tps = statistics.median(r["tps"] for r in single_ok)
    t_full = statistics.median(r["wall"] for r in full_ok)
    return {
        "model": model, "slots": slots, "max_tokens": max_tokens, "repeats": repeats,
        "single": numbers(single_ok, len(single)), "full_load": numbers(full_ok, len(full)),
        "aggregate_tps": round(aggregate, 2), "single_tps": round(single_tps, 2),
        "scaling_efficiency": round(aggregate / max(single_tps * slots, 0.001), 3),
        "seconds_per_request_full_load": round(t_full, 2),
        "max_rate_rps": round(slots / t_full, 3),
    }


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=default_url(os.environ),
                        help="base URL (default: http:// + ALB_DNS, else http://localhost:8000). "
                             "Local platform: http://127.0.0.1:8080 (the alb container)")
    parser.add_argument("--slots", type=int, required=True, help="the inference_slots value you deployed")
    parser.add_argument("--max-tokens", type=int, default=200)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--model", choices=("fast", "smart"), default=None,
                        help="Phase 6 pool to measure (request field model); default: not sent")
    parser.add_argument("--json", dest="json_path", default=None, help="also write the numbers here")
    args = parser.parse_args()
    args.url = args.url.rstrip("/")
    model = args.model

    async with httpx.AsyncClient(timeout=httpx.Timeout(300.0), headers=auth_headers(os.environ)) as client:
        print("Target: {}  slots: {}  max_tokens: {}  model: {}\n".format(
            args.url, args.slots, args.max_tokens, model or "(not sent)"))
        result = await measure(client, args.url, args.slots, args.max_tokens, args.repeats, model)

    if result is None:
        return

    aggregate, single_tps = result["aggregate_tps"], result["single_tps"]
    t_full = result["seconds_per_request_full_load"]
    if args.json_path:
        write_json(args.json_path, result)

    print("\nAggregate tokens/s at full load : {:.1f}".format(aggregate))
    print("Single-slot tokens/s            : {:.1f}".format(single_tps))
    print("Scaling efficiency              : {:.0f}% of perfect ({} slots x single)".format(
        100 * aggregate / max(single_tps * args.slots, 0.001), args.slots))

    print("\nLittle's Law with YOUR numbers (seconds per request at full load = {:.1f}s):".format(t_full))
    print("  max sustainable arrival rate with {} slots: {:.2f} requests/s".format(args.slots, args.slots / t_full))
    print("  {:>14}  {:>14}".format("arrivals/s", "slots needed"))
    for rate in (0.1, 0.25, 0.5, 1.0, 2.0, 5.0):
        print("  {:>14.2f}  {:>14.1f}".format(rate, rate * t_full))
    print("\nCaveat: 'slots needed' assumes each slot keeps the full-load speed.")
    print("Adding slots on the same vCPUs makes every request slower, so the")
    print("real number is higher. Re-run with a different inference_slots to see.")


if __name__ == "__main__":
    asyncio.run(main())
