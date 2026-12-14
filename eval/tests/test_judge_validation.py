"""Judge validation: blind export, reference-grader and ground-truth agreement (no human grading)."""

import json

import pytest

from inferno_eval import judge_validation as jv, questions

QS = questions.load()


def jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


@pytest.fixture
def results(tmp_path):
    summ = [q.id for q in QS if q.grader_type == "judge"]
    for m in ("alpha-xx", "beta-yy"):
        jsonl(tmp_path / "answers" / (m + ".jsonl"),
              [{"id": s, "run": 0, "text": "an answer to " + s, "error": None} for s in summ])
        jsonl(tmp_path / "judge" / (m + ".jsonl"),
              [{"id": s, "run": 0, "purpose": "score", "score": 4, "passed": True} for s in summ]
              + [{"id": "math-01", "run": 0, "purpose": "validation", "category": "math", "score": 5, "passed": True},
                 {"id": "fact-01", "run": 0, "purpose": "validation", "category": "factual", "score": 2,
                  "passed": False}])
        jsonl(tmp_path / "grades" / (m + ".jsonl"),
              [{"id": "math-01", "run": 0, "passed": False}, {"id": "fact-01", "run": 0, "passed": False}])
    return tmp_path


def test_export_is_blind_and_balanced(results):
    out = jv.export(QS, ["alpha-xx", "beta-yy"], results)
    key = json.loads((out / "key.json").read_text())
    assert len(key) == 10
    assert sorted(k["id"] for k in key.values()) == sorted(q.id for q in QS if q.grader_type == "judge")
    assert sum(k["model"] == "alpha-xx" for k in key.values()) == 5
    text = (out / "to_grade.txt").read_text()
    assert "H10" in text and "alpha-xx" not in text and "beta-yy" not in text and '"score"' not in text
    assert out == results / "blind"
    assert "reference_scores.csv" in text and "human" not in text.lower()


def write_reference(results, scores):
    path = jv.reference_path(results)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = ["item,reference_score,notes"] + ["H{:02d},{},".format(i, s) for i, s in
                                              zip(range(1, len(scores) + 1), scores, strict=True)]
    path.write_text("\n".join(rows) + "\n")


def test_export_refuses_once_graded(results):
    jv.export(QS, ["alpha-xx", "beta-yy"], results)
    write_reference(results, [3])
    with pytest.raises(FileExistsError):
        jv.export(QS, ["alpha-xx", "beta-yy"], results)


def test_reference_agreement_numbers_and_label(results):
    jv.export(QS, ["alpha-xx", "beta-yy"], results)
    assert jv.reference_agreement(results)["status"] == "not graded"
    write_reference(results, [4, 4, 5, 3, 4, 2, 4, 4, 4, ""])
    h = jv.reference_agreement(results)
    assert h["label"] == "reference grader: a stronger reference model (not human)"
    assert h["status"] == "partial" and h["compared"] == 9
    assert h["exact"] == 6 and h["within_1"] == 8 and h["mean_abs_diff"] == pytest.approx(4 / 9, abs=0.01)
    assert h["pass_agree"] == 7  # reference 3 and 2 fail, the judge passed all
    assert h["judge_minus_reference_mean"] == pytest.approx(2 / 9, abs=0.01)


def test_report_states_the_limitation(results):
    jv.export(QS, ["alpha-xx", "beta-yy"], results)
    data = jv.report(["alpha-xx", "beta-yy"], results)
    assert data["limitation"] == "no human validation; judge checked against ground truth + a stronger model"
    assert "human" not in data and "reference_grader" in data


def test_ground_truth_agreement(results):
    g = jv.ground_truth_agreement(["alpha-xx", "beta-yy"], results)
    assert g["n"] == 4 and g["agree"] == 2 and g["judge_pass_when_wrong"] == 2
    assert g["by_category"]["math"] == {"agree": 0, "n": 2}


@pytest.mark.parametrize("a,b,want", [
    ([True, False, True, False], [True, False, True, False], 1.0),
    ([True, True, False, False], [True, False, True, False], 0.0),
    ([], [], None),
])
def test_kappa(a, b, want):
    assert jv.cohen_kappa(a, b) == want
