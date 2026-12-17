Grading-day rehearsal, LOCAL, 2026-12-17 (authentication ON, grader-tier API key)
=================================================================================

Stack: the local compose stack in the grading profile's shape: AUTH_MODE=jwt,
grading_anonymous_tier OFF, ADMISSION_QUEUE_BUFFER=0, INFERENCE_SLOTS=4, GPU_FALLBACK=none,
UI_MODELS=smart, fast pool only (the smart container stopped: on AWS it is another host).
One grader-tier key minted into dynamodb-local with mint_api_key.py --save-to (0600 file,
never printed); ALB_DNS=localhost:8080 (the local public "ALB").

LOCAL deviation: the local ALB idle timeout was 180 s, not 60 s. This laptop needs about
43-75 s per request with 4 in flight (AWS: 28.3 s), so a 60 s idle timeout cut those
non-stream requests (a first attempt: measure phase 2 got 4 x 504 at 60.0 s). On AWS the
60 s timeout has 2.1x headroom; aws_up.sh verify --profile grading checks it is 60.

Load-test files: load-tests/ = the course's two files with ONLY the Authorization header
added (load-tests/HEADER_ONLY.diff), run with artillery --target http://$ALB_DNS.

Results (timeline.txt, class-requests.txt):
  no header / wrong key before the run     401 / 401
  grading_handoff.py (original measure_throughput.py + header): Target http://localhost:8080,
    7 / 7 OK, 42.6 s per request at full load -> 0.094 req/s; submission.txt written
  containment, original file + header      12 / 12 x 200 (0.53x of LOCAL capacity)
  collapse, original file + header         8 x 200, 22 x 429, 0 x 5xx (5.3x of LOCAL capacity)
  slots idle right after the collapse, then 3 min wait
  class request with the key               200 (1.9 s)
  class request without a header           401
  containment, our 0.35x spec (8 in 240 s) 8 / 8 x 200

The report files were passed through scripts/redact_report.py; no key appears in them.
