"""Report: statistics helpers and the full build on synthetic results."""

import json

import pytest

from inferno_eval import config, questions, report

QS = questions.load()


def test_wilson_interval():
    lo, hi = report.wilson(30, 60)
    assert lo == pytest.approx(0.375, abs=0.005) and hi == pytest.approx(0.625, abs=0.005)
    assert report.wilson(0, 0) == (0.0, 0.0)


@pytest.mark.parametrize("k,n,want", [(0, 0, 1.0), (5, 10, 1.0), (0, 6, 0.0312), (1, 10, 0.0215)])
def test_mcnemar_exact(k, n, want):
    assert report.binom_two_sided(k, n) == pytest.approx(want, abs=1e-4)


def test_nearest_rank():
    assert report.nearest_rank([5, 1, 3, 2, 4], 50) == 3
    assert report.nearest_rank(list(range(1, 61)), 99) == 60
    assert report.nearest_rank([], 50) is None


def jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_build_writes_every_output(tmp_path):
    for key, good in (("qwen35-2b", 0.5), ("qwen35-4b", 0.7)):
        answers, grades = [], []
        for i, q in enumerate(QS):
            ok = (i % 10) < good * 10
            answers.append({"id": q.id, "run": 0, "error": None, "output_tokens": 100, "client_ttft_ms": 500 + i,
                            "total_ms": 9000, "tokens_per_second": 10.0, "finish": "stop"})
            grades.append({"id": q.id, "run": 0, "category": q.category, "grader": q.grader_type, "passed": ok,
                           "score": float(ok), "detail": "d\u00f7", "finish": "stop",
                           "judge_score": 4 if q.grader_type == "judge" else None})
        for r in (1, 2):
            grades.append({"id": "math-01", "run": r, "category": "math", "grader": "number", "passed": r == 1,
                           "detail": "", "finish": "stop"})
        jsonl(tmp_path / "answers" / (key + ".jsonl"), answers)
        jsonl(tmp_path / "grades" / (key + ".jsonl"), grades)
    (tmp_path / "speed").mkdir()
    for key in ("qwen35-2b", "qwen35-4b"):
        (tmp_path / "speed" / (key + ".json")).write_text(json.dumps({
            "slots": 4, "max_tokens": 200, "aggregate_tps": 20.0, "single_tps": 10.0,
            "seconds_per_request_full_load": 30.0, "single": {"ttft_ms": 300.0}}))
    out = report.build(config.load(), QS, tmp_path)
    by = {s["model"]: s for s in out["summaries"]}
    assert by["qwen35-2b"]["pass_rate"] == 0.5 and by["qwen35-4b"]["pass_rate"] == 0.7
    assert by["qwen35-4b"]["usd_per_1m_output_tokens"] is not None
    (pair,) = out["pairs"]
    assert pair["a_only"] == 0 and pair["b_only"] == 12 and pair["mcnemar_exact_p"] < 0.001
    # Without the judge-graded summaries: 50 code-graded items, 10 discordant.
    assert pair["programmatic_common"] == 50 and pair["programmatic_b_only"] == 10
    assert pair["programmatic_mcnemar_exact_p"] == pytest.approx(0.002, abs=0.0005)
    assert "Code-graded items only (50, no judge)" in (tmp_path / "SUMMARY.txt").read_text()
    for name in ("eval.csv", "summary.csv", "pairs.csv", "variance.csv", "SUMMARY.txt",
                 "charts/quality_by_category.png", "charts/quality_vs_cost.png", "charts/speed.png"):
        assert (tmp_path / name).exists(), name
    text = (tmp_path / "SUMMARY.txt").read_text()
    assert text.isascii() and "qwen35-9b-t4" in text and "McNemar" in text
