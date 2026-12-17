Smart-pool overflow, LOCAL, 2026-12-14 (scripts/acceptance_4users.py --overflow, --api ui through the
local alb, 6 hidden dev accounts load-1..6, tier-pro, model smart, think 1-4 s, 300 s).
Stack: make up SMART=1 on the laptop (i7-1165G7, WSL2), fast = Qwen3.5-2B 4 slots, smart = Qwen3.5-4B
4 slots, BOTH pools on the same 4 CPUs. Gateway restarted for these runs with ADMISSION_QUEUE_BUFFER=0
(the AWS grading profile's value; the stale local .env.scenario had 2, under which 6 users never
overflow 4 + 2 smart admissions). gpu_fallback=cpu (default).

run2-128tok (max_tokens 128): PASS. 34/34 ok; answered by smart 17, by fast 17, all fallbacks reason
  "full"; 0 errors, 0 timeouts, 0 per-user 429s, 0 admission 429s, 0 failed UI side requests.
  TTFT p50 8.8 s / p95 40.7 s (recorded, not graded: 8 generations share 4 laptop CPUs).
run1-256tok (max_tokens 256): FAIL on timeouts only. 21 ok (smart 8, fast 13, all fallbacks "full"),
  3 timeouts at 180 s: the first turn of 3 users in the opening burst (4 smart 4B generations of 256
  tokens on a CPU shared with fast); 0 errors, 0 429s of either kind. The overflow path itself worked.
Not run on AWS (smart there is a T4: 10.6 s per request at 4 slots, results/aws-rehearsal/measure-smart.txt).
