"""Speed (measure_throughput reuse, AWS citation) and cost arithmetic."""

import json

import httpx
import pytest

from inferno_eval import config, cost, speed

CFG = config.load()


def test_aws_rows_cite_the_smoke_test_files_unchanged():
    for key, path in (("qwen35-9b-t4", "results/aws-gpu-smoke/throughput-smart.json"),
                      ("qwen35-2b-fargate", "results/aws-gpu-smoke/throughput-fast.json")):
        data = speed.load_speed(CFG, CFG.model(key))
        raw = json.loads((config.REPO_ROOT / path).read_text())
        assert data["source"] == path and data["label"] == "AWS"
        assert data["aggregate_tps"] == raw["aggregate_tps"] and data["slots"] == raw["slots"]


def test_prices_follow_cost_yaml():
    assert CFG.platforms["g4dn-xlarge"].usd_per_hour == pytest.approx(0.526 + 0.041028)
    assert CFG.platforms["fargate-4vcpu-8gb"].usd_per_hour == pytest.approx(4 * 0.04048 + 8 * 0.004445)
    assert CFG.price("local-cpu")[0] == CFG.platforms["fargate-4vcpu-8gb"].usd_per_hour


def test_cost_arithmetic_with_own_answer_lengths(tmp_path):
    (tmp_path / "answers").mkdir()
    (tmp_path / "answers" / "qwen35-2b.jsonl").write_text("".join(json.dumps(r) + "\n" for r in [
        {"id": "a", "run": 0, "output_tokens": 100, "error": None},
        {"id": "b", "run": 0, "output_tokens": 300, "error": None},
        {"id": "c", "run": 1, "output_tokens": 999, "error": None},   # variance runs do not count
        {"id": "d", "run": 0, "output_tokens": 0, "error": "http 504"},
    ]))
    (tmp_path / "speed").mkdir()
    (tmp_path / "speed" / "qwen35-2b.json").write_text(json.dumps({"aggregate_tps": 20.0, "slots": 4,
                                                                    "max_tokens": 200}))
    rows = {r.model: r for r in cost.cost_rows(CFG, tmp_path)}
    r = rows["qwen35-2b"]
    price = CFG.platforms["fargate-4vcpu-8gb"].usd_per_hour
    assert r.label == "LOCAL" and r.priced_as == "fargate-4vcpu-8gb"
    assert r.mean_output_tokens == 200.0 and r.answers_per_hour == 360.0
    assert r.usd_per_1000_answers == pytest.approx(price / 360 * 1000, abs=1e-4)
    assert r.usd_per_1m_output_tokens == pytest.approx(price / 72000 * 1e6, abs=1e-3)
    # 2B on Fargate reuses the 2B answer lengths; the 9B has none yet -> benchmark basis.
    assert rows["qwen35-2b-fargate"].mean_output_tokens == 200.0
    assert "benchmark" in rows["qwen35-9b-t4"].tokens_basis
    assert rows["qwen35-4b"].usd_per_1000_answers is None  # no speed measured in tmp_path
    out = cost.write_csv(list(rows.values()), tmp_path / "cost.csv")
    assert "usd_per_1000_answers" in out.read_text().splitlines()[0]


def test_measure_model_reuses_measure_throughput(tmp_path):
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        return httpx.Response(200, json={"text": "x", "output_tokens": body["max_tokens"], "ttft_ms": 50,
                                         "tokens_per_second": 10.0, "model": body["model"], "fallback": False})

    data = speed.measure_model(CFG, CFG.model("qwen35-4b"), "http://gw", 2, headers={}, max_tokens=20,
                               repeats=2, results=tmp_path, transport=httpx.MockTransport(handler))
    assert data["slots"] == 2 and data["label"] == "LOCAL" and data["eval_model"] == "qwen35-4b"
    assert all(b["model"] == "smart" for b in seen) and len(seen) == 1 + 2 + 2  # warm-up, phase 1, phase 2
    assert json.loads(speed.speed_path("qwen35-4b", tmp_path).read_text())["aggregate_tps"] > 0
