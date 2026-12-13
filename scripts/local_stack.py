"""Which docker compose command runs the LOCAL stack on this machine.

Single source of truth for the Makefile, scripts/local_metrics.py and
scripts/break_scenarios.py --local, so they all talk to the same containers.

  MACHINE=windows  Intel/AMD (Windows 11 + WSL2, or Linux): everything in Docker.
                   -f docker-compose.yml -f docker-compose.windows.yml --profile full
  MACHINE=mac      Apple Silicon: llama-server runs natively (Metal) on :8080, so
                   only the gateway (+ redis, dynamodb-local) run in Docker.
                   -f docker-compose.yml --profile deps

MACHINE defaults to mac on macOS (Darwin) and windows everywhere else.

SMART=1 (Phase 6, windows): adds --profile smart (the inference-smart container,
the 4B model); the Makefile then gives the gateway
INFERENCE_URL_SMART=http://internal-alb:8080 (header-routed like the AWS ALB).
On mac the smart pool is a second native llama-server: set INFERENCE_URL_SMART
in .env.local instead.

Env files, later ones win:
  .env.local     (per-machine SPEC values, git-ignored; falls back to
                  .env.local.example when it does not exist)
  .env.scenario  (written by `break_scenarios.py deploy X --local`, only the
                  scenario's overrides; absent or empty = baseline)

CLI (used by the Makefile):
  python3 scripts/local_stack.py machine   -> windows | mac
  python3 scripts/local_stack.py args      -> compose arguments, one line
  python3 scripts/local_stack.py url       -> base URL the load tests should hit
  python3 scripts/local_stack.py inference-url -> llama-server, straight (readiness checks)
  python3 scripts/local_stack.py smart-url -> the smart llama-server, straight (SMART=1)
"""

from __future__ import annotations

import os
import platform
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

MACHINES = ("windows", "mac")

# Public entry point of the local stack, per machine. On windows it is the
# "alb" nginx container (stand-in for the public ALB); on mac there is no ALB
# container (native llama-server already owns :8080), so tests hit the gateway.
BASE_URLS = {
    "windows": "http://127.0.0.1:8080",
    "mac": "http://127.0.0.1:8000",
}

# llama-server itself, bypassing the gateway: readiness checks ("model loaded")
# without the gateway's /debug endpoints, which are off by default since Phase 3a.
# windows: the inference container's port 8080 published on 127.0.0.1:8081;
# mac: native llama-server on :8080.
INFERENCE_URLS = {
    "windows": "http://127.0.0.1:8081",
    "mac": "http://127.0.0.1:8080",
}
# Phase 6: the smart pool's llama-server, straight (windows: inference-smart's 8080
# on 127.0.0.1:8082; mac: a second native llama-server, by convention on :8082).
SMART_URLS = {
    "windows": "http://127.0.0.1:8082",
    "mac": "http://127.0.0.1:8082",
}
# What the gateway container uses for the smart pool with SMART=1 on windows.
SMART_GATEWAY_URL = "http://internal-alb:8080"


def smart_enabled(env: dict | None = None) -> bool:
    env = os.environ if env is None else env
    return env.get("SMART", "").strip().lower() in ("1", "true", "yes")

ENV_LOCAL = ".env.local"
ENV_EXAMPLE = ".env.local.example"
ENV_SCENARIO = ".env.scenario"


def detect_machine(env: dict | None = None, system: str | None = None) -> str:
    env = os.environ if env is None else env
    value = env.get("MACHINE", "").strip().lower()
    if value:
        if value not in MACHINES:
            raise ValueError("MACHINE must be one of {}, got {!r}".format(MACHINES, value))
        return value
    system = platform.system() if system is None else system
    return "mac" if system == "Darwin" else "windows"


def env_files(root: Path = REPO_ROOT) -> list[str]:
    files = [ENV_LOCAL if (root / ENV_LOCAL).exists() else ENV_EXAMPLE]
    if (root / ENV_SCENARIO).exists():
        files.append(ENV_SCENARIO)
    return files


def compose_args(machine: str, root: Path = REPO_ROOT, env: dict | None = None) -> list[str]:
    """Arguments that go between `docker compose` and the subcommand."""
    if machine == "windows":
        args = ["-f", "docker-compose.yml", "-f", "docker-compose.windows.yml", "--profile", "full"]
        if smart_enabled(env):
            args += ["--profile", "smart"]
    elif machine == "mac":
        args = ["-f", "docker-compose.yml", "--profile", "deps"]
    else:
        raise ValueError("unknown machine {!r}".format(machine))
    for f in env_files(root):
        args += ["--env-file", f]
    return args


def compose_cmd(machine: str | None = None, root: Path = REPO_ROOT) -> list[str]:
    machine = machine or detect_machine()
    return ["docker", "compose"] + compose_args(machine, root)


def base_url(machine: str | None = None) -> str:
    return BASE_URLS[machine or detect_machine()]


def inference_url(machine: str | None = None) -> str:
    return INFERENCE_URLS[machine or detect_machine()]


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("machine", "args", "url", "inference-url", "smart-url"):
        print(__doc__.strip().splitlines()[0])
        print("usage: local_stack.py machine|args|url|inference-url|smart-url", file=sys.stderr)
        return 2
    machine = detect_machine()
    if argv[1] == "machine":
        print(machine)
    elif argv[1] == "args":
        print(" ".join(compose_args(machine)))
    elif argv[1] == "inference-url":
        print(inference_url(machine))
    elif argv[1] == "smart-url":
        print(SMART_URLS[machine])
    else:
        print(base_url(machine))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
