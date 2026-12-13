"""Judge validation: blind human export and agreement numbers."""

import csv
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
    rows = list(csv.DictReader((out / "human_scores.csv").open()))
    assert [r["item"] for r in rows] == ["H{:02d}".format(i) for i in range(1, 11)]


def test_export_never_overwrites_filled_scores(results):
    out = jv.export(QS, ["alpha-xx", "beta-yy"], results)
    path = out / "human_scores.csv"
    path.write_text("item,human_score,notes\nH01,3,\n")
    with pytest.raises(FileExistsError):
        jv.export(QS, ["alpha-xx", "beta-yy"], results)


def test_human_agreement_numbers(results):
    out = jv.export(QS, ["alpha-xx", "beta-yy"], results)
    rows = ["item,human_score,notes"] + ["H{:02d},{},".format(i, s) for i, s in
                                          zip(range(1, 11), [4, 4, 5, 3, 4, 2, 4, 4, 4, ""], strict=True)]
    (out / "human_scores.csv").write_text("\n".join(rows) + "\n")
    h = jv.human_agreement(results)
    assert h["status"] == "partial" and h["compared"] == 9
    assert h["exact"] == 6 and h["within_1"] == 8 and h["mean_abs_diff"] == pytest.approx(4 / 9, abs=0.01)
    assert h["pass_agree"] == 7  # human 3 and 2 fail, the judge passed all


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
