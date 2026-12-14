"""Speed per model: scripts/measure_throughput.py's measurement, reused as-is.

Two sources, never mixed silently:
  speed_source in models.yaml  a measure_throughput JSON already in results/ (the AWS
                               smoke test), cited by path, numbers not re-typed.
  measured                     `cli.py speed --model X --slots N` runs the same
                               measure() against the model's target and writes
                               results/eval/speed/<model>.json.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

from inferno_eval.collect import git_sha
from inferno_eval.config import REPO_ROOT, RESULTS_DIR, EvalConfig, ModelSpec


def speed_path(model_key: str, results: Path = RESULTS_DIR) -> Path:
    return results / "speed" / "{}.json".format(model_key)


def measure_throughput() -> ModuleType:
    """scripts/ is not a package: load measure_throughput.py by path."""
    name = "measure_throughput"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "scripts" / "measure_throughput.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def measure_model(cfg: EvalConfig, model: ModelSpec, url: str, slots: int, *, headers: dict[str, str],
                  max_tokens: int = 200, repeats: int = 3, results: Path = RESULTS_DIR,
                  transport: Any = None) -> dict[str, Any] | None:
    if model.target.kind != "gateway":
        raise ValueError("speed measures gateway targets (measure_throughput speaks /v1/chat)")
    mt = measure_throughput()

    async def run() -> dict[str, Any] | None:
        import httpx

        async with httpx.AsyncClient(timeout=httpx.Timeout(600.0), headers=headers, transport=transport) as client:
            return await mt.measure(client, url, slots, max_tokens, repeats, model.target.pool)

    data = asyncio.run(run())
    if data is None:
        return None
    data.update({"eval_model": model.key, "platform": model.platform, "label": cfg.platforms[model.platform].label,
                 "url": url, "measured_at": datetime.now(UTC).isoformat(timespec="seconds"), "git_sha": git_sha(),
                 "source": "measured by eval/cli.py speed (scripts/measure_throughput.py measure())"})
    out = speed_path(model.key, results)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2) + "\n")
    return data


def load_speed(cfg: EvalConfig, model: ModelSpec, results: Path = RESULTS_DIR) -> dict[str, Any] | None:
    label = cfg.platforms[model.platform].label
    if model.speed_source:
        path = REPO_ROOT / model.speed_source
        if not path.exists():
            raise FileNotFoundError("{}: speed_source {} does not exist".format(model.key, model.speed_source))
        data = json.loads(path.read_text())
        return dict(data, source=model.speed_source, label=label)
    path = speed_path(model.key, results)
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    data["source"] = str(path.relative_to(REPO_ROOT)) if path.is_relative_to(REPO_ROOT) else str(path)
    data["label"] = label
    return data
