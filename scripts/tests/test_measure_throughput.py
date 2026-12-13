"""Phase 6: measure_throughput.py --model sends the pool and refuses fallbacks."""

import asyncio
import json

import httpx
from _load import load

mt = load("measure_throughput")


def run(model, reply):
    sent = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent.update(json.loads(request.content))
        return httpx.Response(200, json=reply)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await mt.one_request(client, "http://gw", 8, model)

    return asyncio.run(go()), sent


ANSWER = {"text": "x", "output_tokens": 8, "ttft_ms": 100, "tokens_per_second": 5.0}


def test_no_model_flag_keeps_the_professor_request():
    result, sent = run(None, ANSWER)
    assert result["ok"] and "model" not in sent
    assert set(sent) == {"messages", "max_tokens", "stream", "user_id"}


def test_model_is_sent_and_served_pool_checked():
    result, sent = run("smart", {**ANSWER, "model": "smart", "fallback": False})
    assert sent["model"] == "smart" and result["ok"] and result["tps"] == 5.0


def test_fallback_counts_as_failed():
    result, _ = run("smart", {**ANSWER, "model": "fast", "fallback": True})
    assert not result["ok"] and result["status"] == "fallback to fast"


def test_json_numbers(tmp_path):
    ok = [{"tokens": 10, "ttft_ms": 100.0, "tps": 4.0, "wall": 2.0},
          {"tokens": 20, "ttft_ms": 300.0, "tps": 6.0, "wall": 4.0}]
    nums = mt.numbers(ok, 3)
    assert nums == {"ok": 2, "failed": 1, "output_tokens": 15.0, "ttft_ms": 200.0, "tps": 5.0, "seconds": 3.0}
    path = tmp_path / "sub" / "m.json"
    mt.write_json(str(path), nums)
    assert json.loads(path.read_text())["ok"] == 2


cp = load("compare_pools")


def test_compare_render_marks_fallbacks_and_is_ascii():
    rows = [{"prompt": "p", "answers": [
        {"model": "fast", "served": "fast", "fallback": False, "text": "a \u2014 b", "output_tokens": 3,
         "ttft_ms": 10, "total_ms": 20, "tokens_per_second": 5.0},
        {"model": "smart", "served": "fast", "fallback": True, "text": "c", "output_tokens": 1,
         "ttft_ms": 10, "total_ms": 20, "tokens_per_second": 5.0},
        {"model": "smart", "status": 503, "error": "pool_unavailable"},
    ]}]
    text = cp.to_ascii(cp.render(rows))
    text.encode("ascii")
    assert "served by fast (FALLBACK)" in text and "a -- b" in text and "HTTP 503" in text


def test_compare_prompts_are_ascii():
    for prompt in cp.PROMPTS:
        prompt.encode("ascii")
