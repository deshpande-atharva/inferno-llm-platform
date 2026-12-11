# Inferno developer commands. Run from the repo root.
#   make check    ASCII + ruff + tests (same as CI)
#   make synth    cdk synth (free; never deploys)
#   make up       local stack in Docker (PROFILE=full adds the inference container)
#   make down     stop the local stack
#
# Uses the repo venv (.venv, see docs/DEV_SETUP.md) when it exists.

SHELL := /bin/bash

VENV_BIN := $(CURDIR)/.venv/bin
PYTHON ?= $(if $(wildcard $(VENV_BIN)/python),$(VENV_BIN)/python,python3)
COMPOSE ?= docker compose
# Extra compose files, e.g. COMPOSE_FILES="-f docker-compose.yml -f docker-compose.windows.yml"
COMPOSE_FILES ?=
# Compose profile, e.g. PROFILE=full
PROFILE ?=
# Extra cdk synth args, e.g. SYNTH_ARGS="-c model_bucket=ci-placeholder"
SYNTH_ARGS ?=

LINT_PATHS := services scripts cdk

COMPOSE_CMD = $(COMPOSE) $(COMPOSE_FILES) $(if $(PROFILE),--profile $(PROFILE))

.PHONY: help check ascii lint test synth up down

help:
	@sed -n '2,6p' Makefile

check: ascii lint test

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

up:
	$(COMPOSE_CMD) up --build -d
	$(COMPOSE_CMD) ps

# --profile '*' so containers started under any profile are stopped too.
down:
	$(COMPOSE) $(COMPOSE_FILES) --profile '*' down
