Artillery --overrides files (deep-merged over the committed load-test*.yml; those files stay unchanged).
Use: make load-collapse OVERRIDES=load-test/overrides/<file>.json RESULTS=...

collapse-3x-local-fast.json  18 arrivals / 60 s = 0.30 req/s. Phase 4 recalibration: the laptop ran 2-3x faster
  than during the Phase 2 calibration (results/local-hardened/after/measure/measure.txt: 39.2 s per request at
  full load, 4 slots -> 4 / 39.2 = 0.10 req/s), so load-test.yml's 10 / 60 s (0.167 req/s) was only 1.6x capacity.
  0.30 req/s ~ 3x. Little's Law: 0.30 x 39.2 s = 11.8 slots needed, 4 exist.
  Scenario A (inference_slots=1) uses the same file: 1 slot at ~19 tok/s takes ~10.5 s per 200-token answer
  (~0.095 req/s), so 0.30 req/s is ~3x there too.
