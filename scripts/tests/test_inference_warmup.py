"""Inference warm-up (both entrypoints): no public listener until one generation has completed.

The entrypoint runs with a fake llama-server (LLAMA_SERVER_BIN) that records
every start and request. The real server is the one started on 0.0.0.0; the
fake exits there instead of serving, so the entrypoint's exec returns.
"""

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINTS = [ROOT / "services/inference/entrypoint.sh", ROOT / "services/inference_gpu/entrypoint.sh"]

FAKE = r'''
import json, os, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer

args = sys.argv[1:]
host, port = args[args.index("--host") + 1], int(args[args.index("--port") + 1])
log = open(os.environ["FAKE_LOG"], "a")

def note(**kw):
    log.write(json.dumps(kw) + "\n"); log.flush()

note(event="start", host=host, port=port, args=args)
mode = os.environ.get("FAKE_MODE", "ok")
if host == "0.0.0.0":
    sys.exit(0)  # the real server: recorded, not served
if mode == "crash":
    sys.exit(3)
health_calls = [0]

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def do_GET(self):
        health_calls[0] += 1
        loading = health_calls[0] <= 2 or mode == "never_ready"
        note(event="health", status=503 if loading else 200)
        self.reply(503 if loading else 200, {"status": "loading" if loading else "ok"})
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        note(event="generate", path=self.path, max_tokens=body.get("max_tokens"))
        time.sleep(float(os.environ.get("FAKE_GEN_DELAY_S", "0")))
        if mode == "gen_fail":
            self.reply(500, {"error": "boom"})
        else:
            self.reply(200, {"choices": [{"message": {"content": "Hello"}}]})

srv = HTTPServer((host, port), H)
import signal
signal.signal(signal.SIGTERM, lambda *a: (note(event="stopped"), sys.exit(0)))
srv.serve_forever()
'''


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def fake(tmp_path):
    script = tmp_path / "fake_llama_server.py"
    script.write_text(FAKE)
    wrapper = tmp_path / "llama-server"
    wrapper.write_text("#!/bin/sh\nexec {} -I {} \"$@\"\n".format(sys.executable, script))
    wrapper.chmod(0o755)
    return wrapper, tmp_path / "fake.log"


def run(entrypoint: Path, fake, **env_extra):
    wrapper, log = fake
    env = {
        "PATH": os.environ["PATH"], "HOME": str(log.parent),
        "LLAMA_SERVER_BIN": str(wrapper), "FAKE_LOG": str(log),
        "LLAMA_WARMUP_PORT": str(free_port()), "LLAMA_PORT": "8080",
        "LLAMA_WARMUP_TIMEOUT_S": "20", "INFERENCE_POOL": "smart",
        **env_extra,
    }
    proc = subprocess.run(["sh", str(entrypoint)], env=env, capture_output=True, text=True, timeout=60)
    events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    out = [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]
    return proc, events, out


@pytest.mark.parametrize("entrypoint", ENTRYPOINTS, ids=["cpu", "gpu"])
def test_public_server_starts_only_after_a_generation(entrypoint, fake):
    proc, events, out = run(entrypoint, fake)
    assert proc.returncode == 0, proc.stderr
    kinds = [e["event"] for e in events]
    # warm-up server on loopback -> health 503, 503, 200 -> one generation -> stopped -> public server
    assert kinds == ["start", "health", "health", "health", "generate", "stopped", "start"]
    warm, public = events[0], events[-1]
    assert warm["host"] == "127.0.0.1" and public["host"] == "0.0.0.0" and public["port"] == 8080
    # Same server arguments for both starts (only host and port differ).
    strip = lambda a: a[: a.index("--host")]  # noqa: E731
    assert strip(warm["args"]) == strip(public["args"])
    assert events[4]["path"] == "/v1/chat/completions" and events[4]["max_tokens"] == 8
    done = next(o for o in out if o.get("event") == "warmup_done")
    assert done["total_s"] >= done["generate_s"] >= 0
    emf = next(o for o in out if "_aws" in o)
    metrics = emf["_aws"]["CloudWatchMetrics"][0]
    assert metrics["Namespace"] == "INFO7375/LLM" and metrics["Dimensions"] == [["Service", "Pool"]]
    assert emf["Service"] == "inference" and emf["Pool"] == "smart"
    assert emf["WarmupSeconds"] == done["total_s"]


@pytest.mark.parametrize("entrypoint", ENTRYPOINTS, ids=["cpu", "gpu"])
@pytest.mark.parametrize("mode,reason", [("gen_fail", "generation_failed"), ("crash", "server_exited")])
def test_failed_warmup_never_starts_the_public_server(entrypoint, fake, mode, reason):
    proc, events, out = run(entrypoint, fake, FAKE_MODE=mode)
    assert proc.returncode == 1
    assert not any(e["event"] == "start" and e["host"] == "0.0.0.0" for e in events)
    assert any(o.get("event") == "warmup_failed" and o.get("reason") == reason for o in out)


def test_load_timeout_fails(fake):
    proc, events, out = run(ENTRYPOINTS[0], fake, FAKE_MODE="never_ready", LLAMA_WARMUP_TIMEOUT_S="3")
    assert proc.returncode == 1
    assert any(o.get("reason") == "load_timeout" for o in out)
    assert not any(e["event"] == "start" and e["host"] == "0.0.0.0" for e in events)


def test_warmup_off_execs_directly(fake):
    proc, events, out = run(ENTRYPOINTS[0], fake, LLAMA_WARMUP="0")
    assert proc.returncode == 0
    assert [(e["event"], e["host"]) for e in events] == [("start", "0.0.0.0")]
    assert not any("_aws" in o for o in out)


@pytest.mark.parametrize("value,warm", [("true", True), ("1", True), ("false", False), ("0", False)])
def test_spec_values_true_false_work(fake, value, warm):
    """SPEC inference_warmup is true|false (.env / docker compose); CDK passes 1|0."""
    proc, events, _ = run(ENTRYPOINTS[0], fake, LLAMA_WARMUP=value)
    assert proc.returncode == 0
    assert any(e["host"] == "127.0.0.1" for e in events if e["event"] == "start") is warm


def warmup_done(out: list[dict]) -> dict:
    return next(o for o in out if o.get("event") == "warmup_done")


@pytest.mark.parametrize("entrypoint", ENTRYPOINTS, ids=["cpu", "gpu"])
@pytest.mark.parametrize("delay_s", [0.0, 1.3], ids=["instant", "delayed"])
def test_warmup_durations_are_consistent(entrypoint, fake, delay_s):
    """CI regression: generate_s was -0.8 when the fake answered instantly (uutils
    date %3N bug). Durations come from one monotonic clock, so they are never
    negative, the parts add up to the total, and a known delay is measured."""
    proc, _, out = run(entrypoint, fake, FAKE_GEN_DELAY_S=str(delay_s))
    assert proc.returncode == 0, proc.stderr
    done = warmup_done(out)
    assert done["generate_s"] >= 0 and done["load_s"] >= 0
    assert done["total_s"] >= done["generate_s"]
    assert abs(done["load_s"] + done["generate_s"] - done["total_s"]) <= 0.1 + 1e-9  # 1-decimal rounding
    assert done["generate_s"] >= delay_s - 0.05  # rounding of e.g. 1.30x to 1.3
    if delay_s == 0.0:
        assert done["generate_s"] < 1.0


@pytest.mark.parametrize("entrypoint", ENTRYPOINTS, ids=["cpu", "gpu"])
def test_timing_does_not_use_date(entrypoint, fake, tmp_path):
    """A `date` that prints garbage (like uutils %3N for a leading-zero nanosecond)
    must not change any duration: warm-up timing never calls date."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "date").write_text("#!/bin/sh\necho 999999999999999\n")
    (bin_dir / "date").chmod(0o755)
    proc, _, out = run(entrypoint, fake, PATH="{}:{}".format(bin_dir, os.environ["PATH"]))
    assert proc.returncode == 0, proc.stderr
    done = warmup_done(out)
    assert 0 <= done["generate_s"] <= done["total_s"] < 30
    emf = next(o for o in out if "_aws" in o)
    assert emf["_aws"]["Timestamp"] != 999999999999999  # wall clock from python, not date
