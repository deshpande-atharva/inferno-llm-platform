"""Answer collection: SSE parsing for both targets, retries, resume."""

import json

import httpx
import pytest
import respx

from inferno_eval import collect, config, questions
from inferno_eval.targets import Answer, GatewayTarget, OpenAITarget


def sse(*events) -> bytes:
    return "".join("data: {}\n\n".format(e if isinstance(e, str) else json.dumps(e)) for e in events).encode()


DONE = {"type": "done", "output_tokens": 3, "thinking_tokens": 0, "ttft_ms": 120.0, "total_ms": 900,
        "tokens_per_second": 9.5, "model": "smart", "fallback": False}


@respx.mock
def test_gateway_stream_collects_text_and_stats():
    route = respx.post("http://gw/v1/chat").mock(return_value=httpx.Response(
        200, content=sse({"type": "delta", "text": "Hel"}, {"type": "delta", "text": "lo"}, DONE)))
    with httpx.Client() as client:
        ans = GatewayTarget(client, "http://gw/", "smart").ask([{"role": "user", "content": "hi"}], 3)
    sent = json.loads(route.calls[0].request.content)
    assert sent == {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 3, "stream": True,
                    "user_id": "eval", "model": "smart"}
    assert ans.ok and ans.text == "Hello" and ans.output_tokens == 3 and ans.ttft_ms == 120.0
    assert ans.client_ttft_ms is not None and ans.finish == "length" and ans.served_by == "smart"


@respx.mock
@pytest.mark.parametrize("events,err", [
    ([{"type": "delta", "text": "x"}, dict(DONE, model="fast", fallback=True)], "fallback"),
    ([{"type": "delta", "text": "x"}, {"type": "error", "error": "blocked"}], "blocked"),
    ([{"type": "delta", "text": "x"}], "without a done"),
])
def test_gateway_answers_that_are_not_this_models_are_errors(events, err):
    respx.post("http://gw/v1/chat").mock(return_value=httpx.Response(200, content=sse(*events)))
    with httpx.Client() as client:
        ans = GatewayTarget(client, "http://gw", "smart").ask([], 10)
    assert not ans.ok and err in ans.error


@respx.mock
def test_gateway_429_keeps_retry_after():
    respx.post("http://gw/v1/chat").mock(return_value=httpx.Response(429, headers={"retry-after": "7"}, json={}))
    with httpx.Client() as client:
        ans = GatewayTarget(client, "http://gw", "fast").ask([], 10)
    assert ans.status == 429 and collect.retry_delay(ans, 1) == 7.0


@respx.mock
def test_openai_target_sends_entrypoint_sampling_and_reads_timings():
    chunks = [{"choices": [{"delta": {"content": "4"}}]},
              {"choices": [{"delta": {}, "finish_reason": "stop"}],
               "timings": {"predicted_n": 1, "predicted_per_second": 3.2, "prompt_ms": 450.25}},
              "[DONE]"]
    route = respx.post("http://ls/v1/chat/completions").mock(return_value=httpx.Response(200, content=sse(*chunks)))
    with httpx.Client() as client:
        ans = OpenAITarget(client, "http://ls", sampling={"temperature": 0}, seed=7).ask(
            [{"role": "user", "content": "2+2"}], 5)
    sent = json.loads(route.calls[0].request.content)
    assert sent["temperature"] == 0 and sent["seed"] == 7 and sent["stream"] is True
    assert sent["chat_template_kwargs"] == {"enable_thinking": False}
    assert ans.ok and ans.text == "4" and ans.finish == "stop" and ans.ttft_ms == 450.2
    assert ans.tokens_per_second == 3.2


def test_openai_default_sampling_matches_the_entrypoint():
    s = OpenAITarget(httpx.Client(), "http://x").sampling
    assert s == {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "min_p": 0.0}


@pytest.mark.parametrize("ans,attempt,want", [
    (Answer(), 1, None),
    (Answer(error="http 503", status=503), 1, 5.0),
    (Answer(error="http 503", status=503), collect.MAX_ATTEMPTS, None),
    (Answer(error="http 422", status=422), 1, None),
    (Answer(error="stream error: blocked"), 1, None),
    (Answer(error="fallback: answered by pool fast"), 1, None),
])
def test_retry_policy(ans, attempt, want):
    assert collect.retry_delay(ans, attempt) == want


class FakeTarget:
    def __init__(self, fail_ids=()):
        self.asked, self.fail_ids = [], set(fail_ids)

    def ask(self, messages, max_tokens):
        prompt = messages[0]["content"]
        self.asked.append(prompt)
        if prompt in self.fail_ids:
            return Answer(error="http 400", status=400)
        return Answer(text="ok " + prompt[:5], output_tokens=2, total_ms=10.0)


def test_collect_resumes_and_retries_only_failed(tmp_path):
    qs = questions.load()[:4]
    model = config.load().model("qwen35-2b")
    first = FakeTarget(fail_ids={qs[1].prompt})
    out = collect.collect(model, first, "http://gw", qs, results=tmp_path, log=lambda _: None)
    assert len(first.asked) == 4
    second = FakeTarget()
    collect.collect(model, second, "http://gw", qs, results=tmp_path, log=lambda _: None)
    assert second.asked == [qs[1].prompt]
    latest = collect.latest_by_key(collect.read_jsonl(out))
    assert all(r["error"] is None for r in latest.values()) and len(latest) == 4
    meta = json.loads(out.with_suffix(".meta.json").read_text())
    assert meta["sha256"] == model.sha256 and len(meta["sessions"]) == 2
    assert meta["target"]["pool"] == "fast"


def test_repeats_cover_the_variance_subset_only():
    qs = questions.load()
    jobs = collect.plan_jobs(qs, 3, set())
    assert len(jobs) == 60 + 2 * len(collect.VARIANCE_IDS)
    assert {j.question.id for j in jobs if j.run > 0} == set(collect.VARIANCE_IDS)


def test_variance_ids_exist_two_per_category():
    by_id = {q.id: q for q in questions.load()}
    cats = [by_id[i].category for i in collect.VARIANCE_IDS]
    assert all(cats.count(c) == 2 for c in questions.CATEGORIES)


def test_answers_for_another_question_set_are_not_resumed(tmp_path):
    qs = questions.load()[:2]
    model = config.load().model("qwen35-2b")
    out = collect.collect(model, FakeTarget(), "http://gw", qs, results=tmp_path, log=lambda _: None)
    meta_path = out.with_suffix(".meta.json")
    meta = json.loads(meta_path.read_text())
    meta["prompts_sha256"] = "0" * 64
    meta_path.write_text(json.dumps(meta))
    with pytest.raises(collect.StaleAnswers):
        collect.collect(model, FakeTarget(), "http://gw", qs, results=tmp_path, log=lambda _: None)
    again = FakeTarget()
    collect.collect(model, again, "http://gw", qs, results=tmp_path, log=lambda _: None, fresh=True)
    assert len(again.asked) == 2 and out.with_name(out.name + ".old").exists()


def test_grader_edits_do_not_change_the_prompts_hash():
    qs = questions.load()
    import dataclasses
    edited = [dataclasses.replace(q, grader={"type": "regex", "pattern": "x"}) if q.id == "instr-07" else q
              for q in qs]
    assert collect.prompts_sha256(edited) == collect.prompts_sha256(qs)
    reworded = [dataclasses.replace(q, prompt=q.prompt + "!") if q.id == "instr-07" else q for q in qs]
    assert collect.prompts_sha256(reworded) != collect.prompts_sha256(qs)
