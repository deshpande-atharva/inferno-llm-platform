"""Load eval/models.yaml and eval/cost.yaml into typed objects.

Validation happens at load (a typo in a platform key fails before a 1-hour run).
Environment variables in target URLs are expanded only when a model is used,
so `cli.py models` works without ALB_DNS set.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

EVAL_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = EVAL_DIR.parent
RESULTS_DIR = REPO_ROOT / "results" / "eval"
TARGET_KINDS = ("gateway", "openai")
POOLS = ("fast", "smart")
LABELS = ("LOCAL", "AWS")


class ConfigError(ValueError):
    """eval/models.yaml or eval/cost.yaml is invalid."""


@dataclass(frozen=True)
class Target:
    kind: str
    url_template: str
    pool: str | None = None

    def url(self, env: Mapping[str, str] | None = None) -> str:
        return expand(self.url_template, os.environ if env is None else env).rstrip("/")


@dataclass(frozen=True)
class ModelSpec:
    key: str
    family: str
    params_b: float
    gguf: str
    sha256: str
    quant: str
    platform: str
    target: Target
    quality_from: str | None = None
    speed_source: str | None = None

    @property
    def quality_key(self) -> str:
        """Whose answers/grades this row reports (itself unless quality_from)."""
        return self.quality_from or self.key


@dataclass(frozen=True)
class Platform:
    key: str
    label: str
    description: str
    usd_per_hour: float | None
    priced_as: str | None = None
    source: str | None = None
    retrieved: str | None = None


@dataclass(frozen=True)
class EvalConfig:
    models: dict[str, ModelSpec]
    judge: ModelSpec
    platforms: dict[str, Platform]

    def model(self, key: str) -> ModelSpec:
        if key not in self.models:
            raise ConfigError("unknown model {!r}; known: {}".format(key, ", ".join(self.models)))
        return self.models[key]

    def price(self, platform_key: str) -> tuple[float | None, Platform]:
        """$/hour for a platform, following priced_as (LOCAL -> its AWS stand-in).
        Returns (price, the platform the price came from)."""
        platform = self.platforms[platform_key]
        if platform.priced_as:
            source = self.platforms[platform.priced_as]
            return source.usd_per_hour, source
        return platform.usd_per_hour, platform


_VAR = re.compile(r"\$(?:\{|([A-Za-z_][A-Za-z0-9_]*))")


def expand(text: str, env: Mapping[str, str]) -> str:
    """Expand $NAME, ${NAME} and ${NAME:-default}; defaults may nest (${A:-x${B}})."""
    out: list[str] = []
    i = 0
    while i < len(text):
        m = _VAR.search(text, i)
        if not m:
            out.append(text[i:])
            break
        out.append(text[i:m.start()])
        if m.group(1):  # $NAME
            out.append(env.get(m.group(1), ""))
            i = m.end()
            continue
        depth, j = 1, m.end()
        while j < len(text) and depth:
            depth += {"{": 1, "}": -1}.get(text[j], 0)
            j += 1
        if depth:
            raise ConfigError("unbalanced ${{ in {!r}".format(text))
        body = text[m.end():j - 1]
        name, sep, default = body.partition(":-")
        value = env.get(name, "")
        out.append(value if value else (expand(default, env) if sep else ""))
        i = j
    return "".join(out)


def _need(entry: Mapping[str, Any], field: str, where: str) -> Any:
    if entry.get(field) in (None, ""):
        raise ConfigError("{}: missing {!r}".format(where, field))
    return entry[field]


def _model(key: str, entry: Mapping[str, Any], where: str) -> ModelSpec:
    t = _need(entry, "target", where)
    kind = _need(t, "kind", where + ".target")
    if kind not in TARGET_KINDS:
        raise ConfigError("{}: target.kind must be one of {}".format(where, TARGET_KINDS))
    pool = t.get("pool")
    if kind == "gateway" and pool not in POOLS:
        raise ConfigError("{}: a gateway target needs pool fast|smart".format(where))
    sha = str(_need(entry, "sha256", where))
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise ConfigError("{}: sha256 must be 64 hex characters".format(where))
    return ModelSpec(
        key=key, family=str(_need(entry, "family", where)), params_b=float(_need(entry, "params_b", where)),
        gguf=str(_need(entry, "gguf", where)), sha256=sha, quant=str(_need(entry, "quant", where)),
        platform=str(_need(entry, "platform", where)),
        target=Target(kind=kind, url_template=str(_need(t, "url", where + ".target")), pool=pool),
        quality_from=entry.get("quality_from"), speed_source=entry.get("speed_source"),
    )


def _platform(key: str, entry: Mapping[str, Any]) -> Platform:
    where = "cost.yaml platforms." + key
    label = _need(entry, "label", where)
    if label not in LABELS:
        raise ConfigError("{}: label must be LOCAL or AWS".format(where))
    price = entry.get("usd_per_hour")
    if price is None and entry.get("usd_per_vcpu_hour") is not None and entry.get("usd_per_gb_hour") is not None:
        # Fargate bills per vCPU-hour and per GB-hour.
        price = entry["vcpu"] * entry["usd_per_vcpu_hour"] + entry["memory_gb"] * entry["usd_per_gb_hour"]
    if price is not None and not entry.get("source"):
        raise ConfigError("{}: a price needs a source".format(where))
    return Platform(
        key=key, label=label, description=str(entry.get("description", "")),
        usd_per_hour=None if price is None else round(float(price), 6),
        priced_as=entry.get("priced_as"), source=entry.get("source"), retrieved=entry.get("retrieved"),
    )


def load(models_path: Path | None = None, cost_path: Path | None = None) -> EvalConfig:
    models_raw = yaml.safe_load((models_path or EVAL_DIR / "models.yaml").read_text())
    cost_raw = yaml.safe_load((cost_path or EVAL_DIR / "cost.yaml").read_text())
    platforms = {k: _platform(k, v) for k, v in (cost_raw.get("platforms") or {}).items()}
    for p in platforms.values():
        if p.priced_as and (p.priced_as not in platforms or platforms[p.priced_as].priced_as):
            raise ConfigError("platform {}: priced_as must name a platform that has its own price".format(p.key))
    models = {k: _model(k, v, "models." + k) for k, v in (models_raw.get("models") or {}).items()}
    judge_raw = _need(models_raw, "judge", "models.yaml")
    judge = _model(str(_need(judge_raw, "key", "judge")), judge_raw, "judge")
    for m in [*models.values(), judge]:
        if m.platform not in platforms:
            raise ConfigError("{}: platform {!r} is not in cost.yaml".format(m.key, m.platform))
        if m.quality_from and m.quality_from not in models:
            raise ConfigError("{}: quality_from {!r} is not a model".format(m.key, m.quality_from))
        if m.quality_from and models[m.quality_from].sha256 != m.sha256:
            raise ConfigError("{}: quality_from must use the same weights (sha256)".format(m.key))
    return EvalConfig(models=models, judge=judge, platforms=platforms)
