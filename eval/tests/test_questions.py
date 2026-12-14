"""eval/questions.jsonl is valid and balanced."""

import json
from collections import Counter

import pytest

from inferno_eval import questions


def test_repo_question_set_is_valid_and_balanced():
    qs = questions.load()
    assert len(qs) == 60
    assert Counter(q.category for q in qs) == {c: 10 for c in questions.CATEGORIES}


def test_most_items_are_graded_programmatically():
    qs = questions.load()
    assert sum(q.programmatic for q in qs) / len(qs) >= 0.6


def test_phase6_arithmetic_failure_is_included():
    q = {q.id: q for q in questions.load()}["math-01"]
    assert "14:35" in q.prompt and "17:10" in q.prompt and "12-minute stop" in q.prompt
    assert q.grader["answer"] == 143


def good(**over):
    q = {"id": "x-1", "category": "math", "prompt": "1+1?", "max_tokens": 10,
         "grader": {"type": "number", "answer": 2, "tol": 0}, "reference": "2"}
    q.update(over)
    return json.dumps(q, ensure_ascii=False)


def test_good_line_parses():
    (q,) = questions.parse([good(), ""])
    assert q.programmatic and q.grader_type == "number"


@pytest.mark.parametrize("lines,msg", [
    ([good(), good()], "duplicate"),
    ([good(category="poetry")], "category"),
    ([good(max_tokens=600)], "max_tokens"),
    ([good(max_tokens=0)], "max_tokens"),
    ([good(reference="")], "reference"),
    ([good(grader={"type": "vibes"})], "grader.type"),
    ([good(grader={"type": "number", "answer": 2})], "tol"),
    ([good(grader={"type": "number", "answer": 2, "tol": 0, "extract": "middle"})], "extract"),
    ([good(grader={"type": "regex", "pattern": "("})], "bad regex"),
    ([good(grader={"type": "constraints", "checks": [{"kind": "rhymes"}]})], "unknown check"),
    ([good(grader={"type": "constraints", "checks": [{"kind": "max_words"}]})], "needs 'n'"),
    ([good(grader={"type": "judge", "key_points": [], "length_rule": "x"})], "key points"),
    ([good(prompt="caf\u00e9")], "non-ASCII"),
    (["{not json"], "line 1"),
])
def test_invalid_lines_are_rejected(lines, msg):
    with pytest.raises(questions.QuestionError, match=msg):
        questions.parse(lines)
