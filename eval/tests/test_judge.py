"""LLM judge: prompt rendering, verdict parsing, resumable verdicts."""

import json

import pytest

from inferno_eval import config, judge, questions
from inferno_eval.targets import Answer

QS = questions.load()
BY = {q.id: q for q in QS}


def test_prompt_renders_every_field_and_no_model_name():
    t = judge.prompt_template()
    text = judge.render(t, BY["summ-03"], "- a\n- b\n- c")
    assert BY["summ-03"].prompt in text and BY["summ-03"].reference in text
    assert "- rolled back 14:41, recovered in ~2 min" in text
    assert "exactly three bullet points" in text and "- a\n- b\n- c" in text
    assert '{"score": <1-5>' in text  # the literal braces survive .format
    for name in ("qwen", "2b", "4b", "9b", "fast", "smart", "inferno"):
        assert name not in t.lower()


def test_programmatic_items_get_the_generic_rubric():
    text = judge.render(judge.prompt_template(), BY["math-02"], "Answer: 18")
    assert judge.GENERIC_KEY_POINTS in text


@pytest.mark.parametrize("raw,want", [
    ('{"score": 4, "reason": "ok"}', 4),
    ('Sure.\n{"score": 5, "reason": "all points"}', 5),
    ('```json\n{"reason": "x", "score": 2}\n```', 2),
    ('{"score": 6, "reason": "x"}', None),
    ('{"score": 3.5, "reason": "x"}', None),
    ('{"score": true}', None),
    ("score: 4", None),
])
def test_parse_verdict(raw, want):
    assert judge.parse_verdict(raw)[0] == want


def test_validation_sample_is_stratified_and_programmatic():
    ids = judge.validation_sample(QS, 4)
    assert len(ids) == 20  # summarization has no programmatic items
    assert all(BY[i].programmatic for i in ids)
    assert sum(BY[i].category == "coding" for i in ids) == 4


class FakeJudge:
    def __init__(self, replies):
        self.replies, self.prompts = list(replies), []

    def ask(self, messages, max_tokens):
        self.prompts.append(messages)
        return Answer(text=self.replies.pop(0) if self.replies else '{"score": 4, "reason": "fine"}')


def write_answers(tmp_path, rows):
    p = tmp_path / "answers" / "m.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_judge_model_scores_validates_resumes_and_retries(tmp_path):
    write_answers(tmp_path, [
        {"id": "summ-01", "run": 0, "text": "Two sentences.", "error": None},
        {"id": "summ-01", "run": 1, "text": "Again.", "error": None},
        {"id": "math-01", "run": 0, "text": "143", "error": None},   # in the validation sample
        {"id": "math-09", "run": 0, "text": "4", "error": None},     # not in a 1-per-category sample
        {"id": "summ-02", "run": 0, "text": "", "error": "http 504"},
    ])
    jm = config.load().judge
    fake = FakeJudge(["I think 5", '{"score": 5, "reason": "all"}'])  # first needs the retry
    out = judge.judge_model("m", QS, fake, jm, validation_per_category=1, results=tmp_path, log=lambda _: None)
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert {(r["id"], r["run"], r["purpose"]) for r in rows} == {
        ("math-01", 0, "validation"), ("summ-01", 0, "score"), ("summ-01", 1, "score")}
    assert all(r["prompt_sha256"] == judge.prompt_sha(judge.prompt_template()) for r in rows)
    assert len(fake.prompts[1]) == 3  # retry carried the nudge
    again = FakeJudge([])
    judge.judge_model("m", QS, again, jm, validation_per_category=1, results=tmp_path, log=lambda _: None)
    assert again.prompts == []
    edited = FakeJudge([])
    judge.judge_model("m", QS, edited, jm, validation_per_category=1, results=tmp_path,
                      template=judge.prompt_template() + "\n", log=lambda _: None)
    assert len(edited.prompts) == 3  # a new prompt re-asks everything


def test_cli_refuses_a_judge_that_serves_another_model():
    import httpx
    import respx
    from cli_loader import cli

    with respx.mock:
        respx.get("http://j/v1/models").mock(return_value=httpx.Response(
            200, json={"data": [{"id": "/models/Qwen3.5-2B-Q4_K_M.gguf"}]}))
        with httpx.Client() as client:
            assert cli.judge_serves(client, "http://j", "Qwen3.5-9B-Q4_K_M.gguf") == "/models/Qwen3.5-2B-Q4_K_M.gguf"
            assert cli.judge_serves(client, "http://j", "Qwen3.5-2B-Q4_K_M.gguf") is None


def test_malformed_json_with_score_first_is_salvaged():
    raw = '{"score": 3, "reason": "misses the Retry-After header, instead stating \'paused\'.}'
    score, reason = judge.parse_verdict(raw)
    assert score == 3 and reason.startswith("(regex-parsed, malformed JSON)")
    assert judge.parse_verdict('{"reason": "x", "score": 9')[0] is None  # out of range / not first: refused
    assert judge.parse_verdict("I think 4")[0] is None
