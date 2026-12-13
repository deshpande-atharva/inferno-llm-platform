"""eval/models.yaml + cost.yaml loading and validation."""

from pathlib import Path

import pytest

from inferno_eval import config


def test_repo_config_loads():
    cfg = config.load()
    assert {"qwen35-2b", "qwen35-4b", "qwen35-9b-t4", "qwen35-2b-fargate"} <= set(cfg.models)
    assert cfg.models["qwen35-2b"].target.pool == "fast"
    assert cfg.models["qwen35-4b"].target.pool == "smart"
    assert cfg.models["qwen35-2b-fargate"].quality_key == "qwen35-2b"
    assert cfg.judge.target.kind == "openai"
    assert cfg.platforms["local-cpu"].label == "LOCAL"


def test_local_platform_is_priced_as_its_aws_stand_in():
    cfg = config.load()
    _, source = cfg.price("local-cpu")
    assert source.key == "fargate-4vcpu-8gb"


@pytest.mark.parametrize("template,env,want", [
    ("http://${ALB_DNS}", {"ALB_DNS": "x.elb"}, "http://x.elb"),
    ("${EVAL_URL:-http://127.0.0.1:8080}", {}, "http://127.0.0.1:8080"),
    ("${EVAL_URL:-http://127.0.0.1:8080}", {"EVAL_URL": "http://h"}, "http://h"),
    ("${EVAL_URL:-http://${ALB_DNS}}", {"ALB_DNS": "a.b"}, "http://a.b"),
    ("${EVAL_URL:-http://${ALB_DNS}}", {"EVAL_URL": "http://e", "ALB_DNS": "a.b"}, "http://e"),
    ("$HOST/x", {"HOST": "h"}, "h/x"),
])
def test_expand(template, env, want):
    assert config.expand(template, env) == want


def test_target_url_strips_trailing_slash():
    t = config.Target(kind="gateway", url_template="${U}/", pool="fast")
    assert t.url({"U": "http://h"}) == "http://h"


def write(tmp_path: Path, models: str, cost: str) -> tuple[Path, Path]:
    m, c = tmp_path / "models.yaml", tmp_path / "cost.yaml"
    m.write_text(models)
    c.write_text(cost)
    return m, c


SHA = "a" * 64
COST = """
platforms:
  local: {label: LOCAL, priced_as: aws}
  aws: {label: AWS, usd_per_hour: 1.5, source: test, retrieved: "2026-12-13"}
"""
JUDGE = """
judge: {key: j, family: f, params_b: 9, gguf: j.gguf, sha256: SHA, quant: Q4, platform: local,
        target: {kind: openai, url: "http://j"}}
""".replace("SHA", SHA)


def model(extra: str = "", pool: str = "fast", platform: str = "local", sha: str = SHA) -> str:
    return """
models:
  m:
    {{family: f, params_b: 2, gguf: m.gguf, sha256: {sha}, quant: Q4, platform: {platform},
     target: {{kind: gateway, url: "http://g", pool: {pool}}} {extra}}}
""".format(sha=sha, platform=platform, pool=pool, extra=extra) + JUDGE


def test_price_follows_priced_as(tmp_path):
    cfg = config.load(*write(tmp_path, model(), COST))
    assert cfg.price("local") == (1.5, cfg.platforms["aws"])


def test_fargate_price_is_vcpu_plus_memory(tmp_path):
    cost = """
platforms:
  local: {label: LOCAL, priced_as: f}
  f: {label: AWS, vcpu: 4, memory_gb: 8, usd_per_vcpu_hour: 0.04, usd_per_gb_hour: 0.004, source: s}
"""
    cfg = config.load(*write(tmp_path, model(), cost))
    assert cfg.platforms["f"].usd_per_hour == pytest.approx(0.192)


@pytest.mark.parametrize("models,cost,msg", [
    (model(pool="huge"), COST, "pool"),
    (model(platform="nowhere"), COST, "not in cost.yaml"),
    (model(sha="xyz"), COST, "sha256"),
    (model(extra=", quality_from: ghost"), COST, "quality_from"),
    (model(), "platforms:\n  local: {label: LOCAL, priced_as: aws}\n  aws: {label: AWS, usd_per_hour: 1}\n",
     "source"),
    (model(), "platforms:\n  local: {label: CLOUD}\n", "LOCAL or AWS"),
])
def test_invalid_config_fails_at_load(tmp_path, models, cost, msg):
    with pytest.raises(config.ConfigError, match=msg):
        config.load(*write(tmp_path, models, cost))


def test_unknown_model_names_the_known_ones():
    with pytest.raises(config.ConfigError, match="qwen35-2b"):
        config.load().model("gpt-9")
