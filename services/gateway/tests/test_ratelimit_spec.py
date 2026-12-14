"""Phase 3b SPEC checks: the gateway's defaults match cdk/stack.py DEFAULTS,
and the grader tier is generous enough that the TAs' Artillery tests are
limited ONLY by global admission control (never by per-user buckets).

The grader math, from the course's AWS load-test rates (Lecture 2: collapse
2 req/s for 60 s, containment 0.3 req/s) and our LOCAL measurements:

  RPM          collapse sends 2 x 60 = 120 requests in a minute.
  ITPM         every request is charged its estimate up front (refunded
               only when admission rejects it), then settled to the real
               prompt_tokens: longest prompts.csv line ceil(60 / 4) + 4 = 19
               plus the system prompt (41 by /tokenize) = 60 estimated; the
               real prompt_tokens measured LOCAL is 67 -> 120 x 67 = 8,040.
  OTPM         only ADMITTED requests generate, so output is bounded by what
               the inference tier can produce: 642 tokens/min LOCAL (10.7
               tok/s aggregate, results/local-baseline/measure.txt), about
               2x on Fargate (Lecture 2) -> ~1,300 per inference task.
  concurrency  must be >= the admission limit (slots x count + buffer).

Each grader limit must cover its demand with a 5x margin, for up to
MAX_INFERENCE_COUNT inference tasks.
"""

import ast
import csv
import json
import math
from pathlib import Path

from app.config import Settings
from app.ratelimit import DEFAULT_TIERS, DEFAULT_TIERS_JSON, Limits

REPO = Path(__file__).resolve().parents[3]

COLLAPSE_RATE_PER_S = 2.0  # Lecture 2 default collapse rate (AWS)
SYSTEM_PROMPT_TOKENS = 41  # /tokenize on the local stack, incl. the 4-token template allowance
REAL_PROMPT_TOKENS = 67  # usage.prompt_tokens for the same request (local stack)
OTPM_PER_TASK_LOCAL = 642  # 10.7 tok/s x 60
FARGATE_SPEEDUP = 2.0  # Lecture 2: Fargate ~0.10 req/s vs LOCAL 0.053
MAX_INFERENCE_COUNT = 10  # well past anything we plan to deploy
MARGIN = 5


def cdk_defaults() -> dict[str, str]:
    tree = ast.parse((REPO / "cdk" / "stack.py").read_text())
    node = next(
        n.value for n in ast.walk(tree)
        if isinstance(n, ast.Assign) and any(getattr(t, "id", None) == "DEFAULTS" for t in n.targets)
    )
    return {k.value: v.value for k, v in zip(node.keys, node.values, strict=True)}


def test_tiers_match_cdk():
    assert json.loads(cdk_defaults()["rate_limit_tiers"]) == DEFAULT_TIERS
    assert json.loads(DEFAULT_TIERS_JSON) == DEFAULT_TIERS


def test_gateway_defaults_match_cdk():
    d = cdk_defaults()
    s = Settings.from_env({})
    assert str(s.rate_limit_enabled).lower() == d["rate_limit_enabled"]
    assert s.rate_limit_backend == d["rate_limit_backend"]
    assert s.anonymous_tier == d["anonymous_tier"]
    assert s.otpm_charge_every_n == int(d["otpm_charge_every_n"])
    assert s.otpm_exhaustion_policy == d["otpm_exhaustion_policy"]
    assert s.ratelimit_fail_mode == d["ratelimit_fail_mode"]
    assert s.admission_counter == d["admission_counter"]
    assert s.lease_ttl_s == float(d["lease_ttl_s"])
    assert s.lease_renew_s == float(d["lease_renew_s"])
    assert s.redis_timeout_ms == int(d["redis_timeout_ms"])
    assert s.redis_retry_s == float(d["redis_retry_s"])
    assert s.jwt_jwks_cache_s == float(d["jwt_jwks_cache_s"])
    assert s.jwt_leeway_s == float(d["jwt_leeway_s"])
    assert s.jwt_groups_claim == d["jwt_groups_claim"]
    assert s.jwt_default_tier == d["jwt_default_tier"]
    assert str(s.admin_stats_enabled).lower() == d["admin_stats_enabled"]
    assert s.admin_stats_window_min == int(d["admin_stats_window_min"])
    assert s.admin_stats_top_users == int(d["admin_stats_top_users"])


def longest_prompt_estimate() -> int:
    with open(REPO / "load-test" / "prompts.csv", encoding="utf-8") as f:
        longest = max(len(row["prompt"]) for row in csv.DictReader(f))
    return math.ceil(longest / 4) + 4 + SYSTEM_PROMPT_TOKENS


def test_grader_tier_never_binds_before_admission():
    d = cdk_defaults()
    grader = Limits(**DEFAULT_TIERS["grader"])
    requests_per_min = COLLAPSE_RATE_PER_S * 60
    itpm_demand = requests_per_min * max(longest_prompt_estimate(), REAL_PROMPT_TOKENS)
    otpm_capacity = OTPM_PER_TASK_LOCAL * FARGATE_SPEEDUP * MAX_INFERENCE_COUNT
    admission_limit = int(d["inference_slots"]) * MAX_INFERENCE_COUNT + int(d["admission_queue_buffer"])

    assert requests_per_min == 120
    assert longest_prompt_estimate() == 60
    assert grader.rpm >= MARGIN * requests_per_min  # 1,200 vs 120
    assert grader.itpm >= MARGIN * itpm_demand  # 100,000 vs 8,040
    assert grader.otpm >= MARGIN * otpm_capacity  # 100,000 vs 12,840 (10 tasks)
    assert grader.concurrency >= MARGIN * admission_limit / 2  # 256 vs 42 (10 tasks)
    assert grader.concurrency >= admission_limit


def test_free_tier_reasoning():
    """free: OTPM ~ one slot running alone for a minute (6.8 tok/s LOCAL),
    concurrency 2 = half of the 4 slots; ITPM: the largest prompt the default
    deploy accepts fits the bucket. Conformance F4: that cap is what one slot
    holds (ctx / slots - max_output_tokens - system prompt - template), at
    most 2,048 - 512 = 1,536 tokens, not the old fixed 1,024 (2 x 1,024 - 100)."""
    free = Limits(**DEFAULT_TIERS["free"])
    d = cdk_defaults()
    assert free.otpm == 400 and abs(free.otpm - 6.8 * 60) < 10
    assert free.concurrency * 2 == int(d["inference_slots"])
    slot_cap = int(d["inference_ctx"]) // int(d["inference_slots"]) - int(d["max_output_tokens"])
    assert free.itpm >= min(int(d["max_input_tokens"]), slot_cap)
