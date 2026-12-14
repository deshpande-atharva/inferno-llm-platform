# Inferno developer commands. Run from the repo root.
#   make check    ASCII + ruff + tests (same as CI)      make synth   cdk synth, with and without the GPU pool (free; never deploys)
#   make web-check  chat UI: npm ci, build, typecheck, vitest, build checks   make check-all = check + web-check
#   make e2e      Playwright on the running stack (docker; screenshots -> results/ui/)
#   make up       local stack, waits until ready         make down    stop the local stack
#   make up SMART=1  + the smart pool (inference-smart, Qwen3.5-4B; requests with "model":"smart")
#   make logs     follow logs (SERVICE=gateway)          make dash    live terminal dashboard
#   make measure  measure_throughput -> results/$(RESULTS)/measure.txt
#   make load-containment / load-collapse   Artillery -> results/$(RESULTS)/*.json + summary.txt
#                 EXPECT_PROFILE=hardened|professor refuses to start on the wrong stack
#   make eval-models / eval-validate  Phase 7a eval harness (eval/cli.py)
#   make eval-collect MODEL=qwen35-2b [EVAL_URL=http://$$ALB_DNS]  answers -> results/eval/answers/
#   make eval-grade [MODEL=..]  programmatic grades + saved judge verdicts -> results/eval/grades/
#   make eval-judge-server / eval-judge [MODEL=..] / eval-judge-stop   9B judge (stack down first)
#   make eval-blind-export / eval-judge-agreement   10 blind items (reference grader); judge agreement
#   make eval-speed MODEL=.. SLOTS=N / eval-cost   measure_throughput per model; $ per 1,000 answers
#   make eval-report   regrade + judge agreement + cost + CSV/charts/SUMMARY.txt -> results/eval/
#
# The local stack depends on the machine (scripts/local_stack.py):
#   MACHINE=windows (default off macOS): docker-compose.windows.yml + --profile full,
#                   public ALB stand-in on http://127.0.0.1:8080
#   MACHINE=mac     (default on macOS):  gateway (+ redis, dynamodb-local) only,
#                   native llama-server on :8080, gateway on http://127.0.0.1:8000
# SPEC values: .env.local (created from .env.local.example on first `make up`).
#
# Uses the repo venv (.venv, see docs/DEV_SETUP.md) when it exists.

SHELL := /bin/bash

VENV_BIN := $(CURDIR)/.venv/bin
PYTHON ?= $(if $(wildcard $(VENV_BIN)/python),$(VENV_BIN)/python,python3)
COMPOSE ?= docker compose
# windows | mac; empty = detect
MACHINE ?=
# Compose arguments (files, profile, env files). Recursive (=) so .env.local and
# .env.scenario are looked up when a recipe runs, not when make starts.
COMPOSE_ARGS ?= $(shell MACHINE=$(MACHINE) $(PYTHON) scripts/local_stack.py args)
# Base URL for tests: the public ALB on windows, the gateway on mac.
URL ?= $(shell MACHINE=$(MACHINE) $(PYTHON) scripts/local_stack.py url)
# llama-server itself (readiness: model loaded), not through the gateway.
INFERENCE_URL_LOCAL ?= $(shell MACHINE=$(MACHINE) $(PYTHON) scripts/local_stack.py inference-url)
# Phase 6: SMART=1 adds the smart pool (inference-smart, profile smart) on windows.
SMART ?=
SMART_URL_LOCAL ?= $(shell MACHINE=$(MACHINE) $(PYTHON) scripts/local_stack.py smart-url)
ifneq ($(filter 1 true yes,$(SMART)),)
export SMART
ifneq ($(shell MACHINE=$(MACHINE) $(PYTHON) scripts/local_stack.py machine),mac)
export INFERENCE_URL_SMART ?= http://internal-alb:8080
endif
endif
# Results folder under results/
RESULTS ?= local-baseline
# inference_slots of the running stack (for make measure)
SLOTS ?= 4
# make logs SERVICE=gateway (empty = all)
SERVICE ?=
# Profile the running stack must be before a load test starts (break_scenarios.py
# verify): hardened | professor. Empty = no check (prints a warning).
EXPECT_PROFILE ?=
# Artillery --overrides JSON file for load tests, e.g. load-test/overrides/collapse-3x-local-fast.json
OVERRIDES ?=
# Extra args for make dash, e.g. DASH_ARGS="--window 120"
DASH_ARGS ?=
# Seconds make up waits for the gateway and the model
READY_TIMEOUT_S ?= 600
# Extra cdk synth args, e.g. SYNTH_ARGS="-c model_bucket=ci-placeholder"
SYNTH_ARGS ?=

LINT_PATHS := services scripts cdk eval
RESULTS_DIR := results/$(RESULTS)

.PHONY: eval-models eval-validate eval-collect eval-grade eval-judge eval-judge-server eval-judge-stop eval-blind-export eval-judge-agreement eval-speed eval-cost eval-report web-check check-all e2e verify-profile help check ascii lint test synth env up down ps logs dash wait measure load-containment load-collapse demo-seed shots

help:
	@sed -n '2,21p' Makefile

check: ascii lint test

# Chat UI (frontend/). Separate from `check` so Python-only work needs no Node.
web-check:
	cd frontend && npm ci --no-audit --no-fund && npm run build && npm run typecheck && npm test
	$(PYTHON) scripts/check_frontend_build.py

check-all: check web-check

# Playwright end-to-end on the running local stack (make up first). Runs in the
# official Playwright image (browser + system libraries included, no sudo); the
# version matches @playwright/test. E2E_RUNNER=host uses the host's browsers
# (needs: cd frontend && sudo npx playwright install-deps chromium).
# Screenshots land in results/ui/.
PLAYWRIGHT_IMAGE ?= mcr.microsoft.com/playwright:v1.66.0-noble
E2E_RUNNER ?= docker
e2e:
	@curl -sf -o /dev/null --max-time 3 http://127.0.0.1:8080/login/ || { echo "UI not up on :8080: make up"; exit 1; }
	@mkdir -p results/ui
ifeq ($(E2E_RUNNER),host)
	cd frontend && npx playwright test
else
	docker run --rm --network host --ipc=host --user "$$(id -u):$$(id -g)" -e HOME=/tmp -e CI=1 \
	  -v "$(CURDIR)":/repo -w /repo/frontend $(PLAYWRIGHT_IMAGE) npx playwright test
endif

# The demo account (log in as demo / inferno-dev): wipes dev-demo's conversations
# only, then writes six realistic ones (scripts/seed_demo.py, local dynamodb only).
demo-seed:
	$(PYTHON) scripts/seed_demo.py

# Design screenshots on the demo account, then re-seed so it stays clean.
SHOTS_ROUND ?= round4
shots: demo-seed
	@curl -sf -o /dev/null --max-time 3 http://127.0.0.1:8080/login/ || { echo "UI not up on :8080: make up"; exit 1; }
	docker run --rm --network host --ipc=host --user "$$(id -u):$$(id -g)" -e HOME=/tmp -e CI=1 \
	  -e SHOTS_ROUND=$(SHOTS_ROUND) -v "$(CURDIR)":/repo -w /repo/frontend $(PLAYWRIGHT_IMAGE) \
	  npx playwright test -c playwright.screens.config.ts
	$(PYTHON) scripts/seed_demo.py

ascii:
	$(PYTHON) scripts/check_ascii.py

lint:
	$(PYTHON) -m ruff check $(LINT_PATHS)

# pytest exit code 5 = "no tests collected": not a failure.
test:
	@$(PYTHON) -m pytest; rc=$$?; \
	if [ $$rc -eq 5 ]; then echo "pytest: no tests collected (ok)"; exit 0; fi; exit $$rc

# PATH includes the venv so cdk.json's "python3 app.py" finds aws-cdk-lib.
synth:
	cd cdk && PATH="$(VENV_BIN):$$PATH" cdk synth --no-notices $(SYNTH_ARGS) > /dev/null && echo "synth OK"
	cd cdk && PATH="$(VENV_BIN):$$PATH" cdk synth --no-notices -c gpu_enabled=true $(SYNTH_ARGS) > /dev/null && echo "synth OK (gpu_enabled=true)"

# ---- local stack -------------------------------------------------------------

env:
	@test -f .env.local || { cp .env.local.example .env.local && echo "created .env.local from .env.local.example"; }
	@mkdir -p local/keys

up: env
	@echo "machine: $$(MACHINE=$(MACHINE) $(PYTHON) scripts/local_stack.py machine)"
	$(COMPOSE) $(COMPOSE_ARGS) up --build -d
	$(COMPOSE) $(COMPOSE_ARGS) ps
	@$(MAKE) --no-print-directory wait
	@if [ "$$(MACHINE=$(MACHINE) $(PYTHON) scripts/local_stack.py machine)" = mac ]; then \
	  echo "UI: cd frontend && npm run dev   -> http://localhost:3000 (proxies /v1 to :8000, /idp to :9000)"; \
	else echo "UI: $(URL)/  (log in as alice / bob / admin / trial / demo, password inferno-dev; make demo-seed fills demo)"; fi

# Ready = gateway /health is 200 AND llama-server /health is 200 (model loaded);
# with SMART=1 the smart llama-server too.
# Checked directly: the gateway's /debug endpoints are off by default (Phase 3a).
wait:
	@echo "waiting for $(URL) (gateway + model), up to $(READY_TIMEOUT_S)s..."; \
	end=$$(( $$(date +%s) + $(READY_TIMEOUT_S) )); \
	while [ $$(date +%s) -lt $$end ]; do \
	  if curl -sf -o /dev/null --max-time 3 $(URL)/health && \
	     curl -sf -o /dev/null --max-time 3 $(INFERENCE_URL_LOCAL)/health && \
	     { [ -z "$(filter 1 true yes,$(SMART))" ] || curl -sf -o /dev/null --max-time 3 $(SMART_URL_LOCAL)/health; }; \
	  then echo "ready: $(URL)$(if $(filter 1 true yes,$(SMART)), (+ smart pool),)"; exit 0; fi; \
	  sleep 3; \
	done; echo "not ready after $(READY_TIMEOUT_S)s: make logs"; exit 1

# --profile '*' so containers started under any profile are stopped too.
down:
	$(COMPOSE) $(COMPOSE_ARGS) --profile '*' down

ps:
	$(COMPOSE) $(COMPOSE_ARGS) ps

logs:
	$(COMPOSE) $(COMPOSE_ARGS) logs -f --tail 100 $(SERVICE)

dash:
	$(PYTHON) scripts/local_metrics.py $(DASH_ARGS)

# ---- measurements (LOCAL numbers) --------------------------------------------

measure:
	@mkdir -p $(RESULTS_DIR)
	set -o pipefail; $(PYTHON) scripts/measure_throughput.py --url $(URL) --slots $(SLOTS) | tee $(RESULTS_DIR)/measure.txt

# Reports are redacted (scripts/redact_report.py) even when artillery fails: a grader URL
# target (/g/<token>) would otherwise be written into the committed report.
# Refuses to start a load test on the wrong stack (a mis-deployed run is worse than none).
verify-profile:
	@if [ -n "$(EXPECT_PROFILE)" ]; then $(PYTHON) scripts/break_scenarios.py verify --profile $(EXPECT_PROFILE); \
	else echo "WARNING: no EXPECT_PROFILE: the running stack is not checked"; fi

load-containment: verify-profile
	@mkdir -p $(RESULTS_DIR)
	set -o pipefail; (cd load-test && artillery run --output ../$(RESULTS_DIR)/containment.json \
	  --target $(URL) $(if $(OVERRIDES),--overrides "$$(cat ../$(OVERRIDES))") load-test-containment.yml | tee ../$(RESULTS_DIR)/containment.txt); \
	  status=$$?; $(PYTHON) scripts/redact_report.py $(RESULTS_DIR)/containment.json $(RESULTS_DIR)/containment.txt; exit $$status
	$(PYTHON) scripts/summarize_artillery.py $(RESULTS_DIR)/containment.json --name containment

load-collapse: verify-profile
	@mkdir -p $(RESULTS_DIR)
	set -o pipefail; (cd load-test && artillery run --output ../$(RESULTS_DIR)/collapse.json \
	  --target $(URL) $(if $(OVERRIDES),--overrides "$$(cat ../$(OVERRIDES))") load-test.yml | tee ../$(RESULTS_DIR)/collapse.txt); \
	  status=$$?; $(PYTHON) scripts/redact_report.py $(RESULTS_DIR)/collapse.json $(RESULTS_DIR)/collapse.txt; exit $$status
	$(PYTHON) scripts/summarize_artillery.py $(RESULTS_DIR)/collapse.json --name collapse

# ---- Phase 7a: evaluation harness (eval/cli.py) ----
EVAL := $(PYTHON) eval/cli.py
# make eval-collect MODEL=<key of eval/models.yaml> (REPEATS=3: variance subset runs)
MODEL ?=
REPEATS ?= 3

eval-models:
	$(EVAL) models

eval-validate:
	$(EVAL) validate

eval-collect:
	@test -n "$(MODEL)" || { echo 'usage: make eval-collect MODEL=<key>  (make eval-models lists them)'; exit 2; }
	$(EVAL) collect --model $(MODEL) --repeats $(REPEATS)

eval-grade:
	$(EVAL) grade $(if $(MODEL),--model $(MODEL),)

eval-judge-server:
	eval/judge_server.sh start

eval-judge-stop:
	eval/judge_server.sh stop

eval-judge:
	$(EVAL) judge $(if $(MODEL),--model $(MODEL),)
	$(EVAL) grade $(if $(MODEL),--model $(MODEL),)

eval-blind-export:
	$(EVAL) judge-validate export

eval-judge-agreement:
	$(EVAL) judge-validate report

eval-speed:
	@test -n "$(MODEL)" || { echo 'usage: make eval-speed MODEL=<key> SLOTS=<pool slots>'; exit 2; }
	$(EVAL) speed --model $(MODEL) --slots $(SLOTS)

eval-cost:
	$(EVAL) cost

eval-report:
	$(EVAL) grade
	$(EVAL) judge-validate report
	$(EVAL) cost
	$(EVAL) report
