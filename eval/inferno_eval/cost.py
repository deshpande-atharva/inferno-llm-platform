"""Cost per 1,000 answers and per 1M output tokens, from measured speed and cost.yaml.

  answers_per_hour      = aggregate tok/s at full load * 3600 / mean output tokens per answer
  usd_per_1000_answers  = usd_per_hour / answers_per_hour * 1000
  usd_per_1M_tokens     = usd_per_hour / (aggregate tok/s * 3600) * 1e6   (no answer-length assumption)

Mean output tokens per answer = the model's own eval answers (run 0, no errors) when it
has them, else the speed benchmark's max_tokens (200), labeled in tokens_basis.
Assumes the server is kept busy at full load (every slot generating): an idle or
half-loaded server costs more per answer. Compute only (see cost.yaml scope).
"""

from __future__ import annotations

import csv
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from inferno_eval.collect import answers_path, latest_by_key, read_jsonl
from inferno_eval.config import RESULTS_DIR, EvalConfig
from inferno_eval.speed import load_speed


@dataclass
class CostRow:
    model: str
    label: str
    platform: str
    priced_as: str
    usd_per_hour: float | None
    price_source: str | None
    slots: int | None
    aggregate_tps: float | None
    speed_source: str | None
    mean_output_tokens: float | None
    tokens_basis: str
    answers_per_hour: float | None
    usd_per_1000_answers: float | None
    usd_per_1m_output_tokens: float | None


def mean_answer_tokens(model_key: str, results: Path = RESULTS_DIR) -> float | None:
    rows = [r for (_, run), r in latest_by_key(read_jsonl(answers_path(model_key, results))).items()
            if run == 0 and r.get("error") is None and r.get("output_tokens")]
    return round(sum(r["output_tokens"] for r in rows) / len(rows), 1) if rows else None


def cost_rows(cfg: EvalConfig, results: Path = RESULTS_DIR) -> list[CostRow]:
    out: list[CostRow] = []
    for m in cfg.models.values():
        price, src = cfg.price(m.platform)
        speed = load_speed(cfg, m, results)
        agg = speed.get("aggregate_tps") if speed else None
        tokens = mean_answer_tokens(m.quality_key, results)
        basis = "own eval answers ({})".format(m.quality_key)
        if tokens is None and speed:
            tokens, basis = float(speed.get("max_tokens", 200)), "speed benchmark max_tokens (no eval answers yet)"
        elif tokens is None:
            basis = "none"
        aph = round(agg * 3600 / tokens, 1) if agg and tokens else None
        out.append(CostRow(
            model=m.key, label=cfg.platforms[m.platform].label, platform=m.platform, priced_as=src.key,
            usd_per_hour=price, price_source=src.source, slots=speed.get("slots") if speed else None,
            aggregate_tps=agg, speed_source=speed.get("source") if speed else None,
            mean_output_tokens=tokens, tokens_basis=basis, answers_per_hour=aph,
            usd_per_1000_answers=round(price / aph * 1000, 4) if price is not None and aph else None,
            usd_per_1m_output_tokens=round(price / (agg * 3600) * 1e6, 3) if price is not None and agg else None,
        ))
    return out


def write_csv(rows: list[CostRow], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=[f.name for f in fields(CostRow)])
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if v is None else v) for k, v in asdict(r).items()})
    return path
