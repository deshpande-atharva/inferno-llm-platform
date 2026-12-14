"""Collect answers: every question, one request at a time, into a resumable JSONL.

results/eval/answers/<model>.jsonl   one line per (question, run)
results/eval/answers/<model>.meta.json   what produced them (git sha, weights sha256,
                                         target, sampling, question-set sha256, times)

One request at a time on purpose: these are quality runs, and per-answer timings
should be the unloaded numbers (load is measured separately by `speed`).
A line with an error is retried on the next run; a good line is never re-asked.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from inferno_eval.config import REPO_ROOT, RESULTS_DIR, ModelSpec
from inferno_eval.questions import QUESTIONS_PATH, Question
from inferno_eval.targets import CANDIDATE_SAMPLING, Answer, Target

# Repeated RUN_COUNT times to show run-to-run variance at temperature 0.7: two per category.
VARIANCE_IDS = ("reason-04", "reason-07", "math-01", "math-08", "code-03", "code-10",
                "fact-03", "fact-08", "instr-01", "instr-06", "summ-03", "summ-08")
MAX_ATTEMPTS = 3


def answers_path(model_key: str, results: Path = RESULTS_DIR) -> Path:
    return results / "answers" / "{}.jsonl".format(model_key)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def latest_by_key(rows: list[dict[str, Any]]) -> dict[tuple[str, int], dict[str, Any]]:
    """Last line wins for each (id, run): a retry appends, it never rewrites."""
    out: dict[tuple[str, int], dict[str, Any]] = {}
    for r in rows:
        out[(r["id"], int(r.get("run", 0)))] = r
    return out


def git_sha() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT, capture_output=True,
                              text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prompts_sha256(qs: list[Question]) -> str:
    """What was ASKED: id, prompt, max_tokens. Grader fixes (a wrong forbidden word,
    a regex) do not change the answers, so they must not invalidate them."""
    asked = [[q.id, q.prompt, q.max_tokens] for q in sorted(qs, key=lambda q: q.id)]
    return hashlib.sha256(json.dumps(asked, ensure_ascii=True).encode()).hexdigest()


@dataclass(frozen=True)
class Job:
    question: Question
    run: int


def plan_jobs(qs: list[Question], repeats: int, done: set[tuple[str, int]]) -> list[Job]:
    jobs = [Job(q, 0) for q in qs]
    variance = [q for q in qs if q.id in VARIANCE_IDS]
    jobs += [Job(q, r) for r in range(1, repeats) for q in variance]
    return [j for j in jobs if (j.question.id, j.run) not in done]


def retry_delay(ans: Answer, attempt: int) -> float | None:
    """Seconds to wait before another attempt, or None to give up on this one."""
    if ans.ok or attempt >= MAX_ATTEMPTS:
        return None
    if ans.error and (ans.error.startswith("stream error: blocked") or ans.error.startswith("fallback")):
        return None  # a property of the answer, not a transient failure
    if ans.status == 429:
        try:
            return min(float(ans.raw_done.get("retry_after_s", 5)), 60.0)
        except (TypeError, ValueError):
            return 5.0
    if ans.status in (400, 401, 403, 404, 422):
        return None
    return 5.0 * attempt


class StaleAnswers(RuntimeError):
    """The saved answers were collected for a different version of questions.jsonl."""


def collect(model: ModelSpec, target: Target, url: str, qs: list[Question], *, repeats: int = 1,
            results: Path = RESULTS_DIR, sleep: Callable[[float], None] = time.sleep,
            log: Callable[[str], None] = print, fresh: bool = False,
            qs_all: list[Question] | None = None) -> Path:
    out = answers_path(model.key, results)
    out.parent.mkdir(parents=True, exist_ok=True)
    meta_path = out.with_suffix(".meta.json")
    if out.exists() and meta_path.exists():
        old = json.loads(meta_path.read_text()).get("prompts_sha256")
        if old != prompts_sha256(qs_all or qs):
            if not fresh:
                raise StaleAnswers(
                    "{} was collected for other prompts (prompts sha256 {}...); use --fresh to start over "
                    "(the old files are kept as *.old)".format(out, str(old)[:12]))
            for p in (out, meta_path):
                p.replace(p.with_name(p.name + ".old"))
    existing = latest_by_key(read_jsonl(out))
    done = {k for k, r in existing.items() if r.get("error") is None}
    jobs = plan_jobs(qs, repeats, done)
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {"sessions": []}
    meta.update({
        "model": model.key, "family": model.family, "params_b": model.params_b, "gguf": model.gguf,
        "sha256": model.sha256, "quant": model.quant, "platform": model.platform,
        "target": {"kind": model.target.kind, "url": url, "pool": model.target.pool},
        "sampling": ("gateway production settings (temperature 0.7, top-p 0.8, top-k 20, thinking off)"
                     if model.target.kind == "gateway" else dict(CANDIDATE_SAMPLING, enable_thinking=False)),
        "questions_sha256": file_sha256(QUESTIONS_PATH), "prompts_sha256": prompts_sha256(qs_all or qs),
        "repeats": repeats,
        "variance_ids": list(VARIANCE_IDS),
    })
    session = {"git_sha": git_sha(), "started": datetime.now(UTC).isoformat(timespec="seconds"),
               "jobs": len(jobs)}
    meta["sessions"].append(session)
    log("{}: {} to ask ({} already answered) -> {}".format(model.key, len(jobs), len(done), out))
    ok = failed = 0
    with out.open("a") as fh:
        for n, job in enumerate(jobs, 1):
            q = job.question
            attempt = 0
            while True:
                attempt += 1
                ans = target.ask([{"role": "user", "content": q.prompt}], q.max_tokens)
                delay = retry_delay(ans, attempt)
                if delay is None:
                    break
                log("  {} run {}: {} (retry in {:.0f} s)".format(q.id, job.run, ans.error, delay))
                sleep(delay)
            row = {"id": q.id, "category": q.category, "run": job.run, "model": model.key,
                   "attempts": attempt, "at": datetime.now(UTC).isoformat(timespec="seconds"), **ans.to_dict()}
            fh.write(json.dumps(row, ensure_ascii=True) + "\n")
            fh.flush()
            ok, failed = ok + ans.ok, failed + (not ans.ok)
            log("  [{}/{}] {} run {}: {} tokens, {:.1f} s{}".format(
                n, len(jobs), q.id, job.run, ans.output_tokens, ans.total_ms / 1000,
                "" if ans.ok else "  ERROR " + str(ans.error)))
    session.update({"finished": datetime.now(UTC).isoformat(timespec="seconds"), "ok": ok, "failed": failed})
    meta_path.write_text(json.dumps(meta, indent=2) + "\n")
    log("{}: {} ok, {} failed".format(model.key, ok, failed))
    return out
