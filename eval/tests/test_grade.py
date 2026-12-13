"""grade stage: answers + judge verdicts -> grades file."""

import json

from inferno_eval import grade, graders, questions


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_grade_model_merges_programmatic_and_judge(tmp_path):
    qs = questions.load()
    write_jsonl(tmp_path / "answers" / "m.jsonl", [
        {"id": "math-02", "run": 0, "text": "Answer: 18", "error": None, "output_tokens": 4},
        {"id": "math-02", "run": 1, "text": "Answer: 20", "error": None},
        {"id": "fact-01", "run": 0, "text": "", "error": "http 504"},
        {"id": "summ-01", "run": 0, "text": "A summary.", "error": None},
        {"id": "summ-02", "run": 0, "text": "Another.", "error": None},
        {"id": "gone-01", "run": 0, "text": "x", "error": None},
    ])
    write_jsonl(tmp_path / "judge" / "m.jsonl", [
        {"id": "summ-01", "run": 0, "purpose": "score", "score": 4, "passed": True, "reason": "covers it"},
        {"id": "summ-02", "run": 0, "purpose": "validation", "score": 5, "passed": True},
    ])
    rows = grade.grade_model("m", qs, graders.TrustedLocalRunner(), results=tmp_path, log=lambda _: None)
    by = {(r["id"], r["run"]): r for r in rows}
    assert by[("math-02", 0)]["passed"] is True and by[("math-02", 1)]["passed"] is False
    assert by[("fact-01", 0)]["passed"] is False and "504" in by[("fact-01", 0)]["detail"]
    summ = by[("summ-01", 0)]
    assert summ["judge_score"] == 4 and summ["score"] == 1.0 and summ["passed"] is True
    assert by[("summ-02", 0)]["passed"] is None  # only a validation verdict: not a score
    assert ("gone-01", 0) not in by
    assert (tmp_path / "grades" / "m.jsonl").exists()
