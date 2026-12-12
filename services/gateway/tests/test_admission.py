"""Task 4: global admission control.

Baseline evidence: collapse test 9/10 x 504 at 60.5 s; Scenario A queue
invisible (TTFT 0.3 -> 56.8 s by queue position). With a limit of
slots x count + buffer, extra requests get a fast 429 + Retry-After instead."""

from functools import partial

import anyio
import httpx
import pytest

from _gw import CHAT_URL, SlowUpstream, log_events, metric_sum, text_stream
from app.admission import InMemoryAdmissionCounter

pytestmark = pytest.mark.anyio

BODY = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 16}


async def test_counter_limit_and_idempotent_release():
    c = InMemoryAdmissionCounter(2)
    a, b = await c.try_acquire(), await c.try_acquire()
    assert a and b
    assert await c.try_acquire() is None
    await c.release(a)
    await c.release(a)  # double release must not free a second place
    assert await c.in_flight() == 1
    assert await c.try_acquire() is not None
    assert await c.try_acquire() is None


def test_counter_rejects_zero_limit():
    with pytest.raises(ValueError):
        InMemoryAdmissionCounter(0)


async def test_limit_from_spec(monkeypatch):
    from _gw import load_gateway

    module = load_gateway(monkeypatch, INFERENCE_SLOTS="4", INFERENCE_COUNT="2", ADMISSION_QUEUE_BUFFER="3")
    assert module.app.state.admission.limit == 11


async def test_over_limit_gets_fast_429(gateway, upstream, capsys):
    slow = SlowUpstream(first=1)
    upstream.post(CHAT_URL).mock(return_value=httpx.Response(200, stream=slow))
    env = {"INFERENCE_SLOTS": "1", "INFERENCE_COUNT": "1", "ADMISSION_QUEUE_BUFFER": "0",
           "ADMISSION_RETRY_AFTER_S": "20"}
    async with gateway(**env) as client:
        with anyio.fail_after(5):
            async with anyio.create_task_group() as tg:
                tg.start_soon(partial(client.post, "/v1/chat", json=BODY))
                while slow.sent < 1:
                    await anyio.sleep(0.01)
                resp = await client.post("/v1/chat", json=BODY)
                tg.cancel_scope.cancel()  # the first caller gives up
        # its lease is back and the upstream stream was closed
        assert slow.closed
        ok = upstream.post(CHAT_URL).mock(return_value=text_stream("ok"))
        assert (await client.post("/v1/chat", json=BODY)).status_code == 200
        assert ok.called
    assert resp.status_code == 429
    assert resp.headers["retry-after"] == "20"
    assert resp.json()["error"] == "overloaded"
    out = capsys.readouterr().out
    assert metric_sum(out, "AdmissionRejected") == 1
    assert log_events(out, "admission_rejected")[0]["limit"] == 1


@pytest.mark.parametrize(
    "mock",
    [
        {"return_value": text_stream("ok")},
        {"return_value": httpx.Response(500, text="boom")},
        {"side_effect": httpx.ConnectError("down")},
        {"side_effect": httpx.ReadTimeout("slow")},
        {"return_value": text_stream("BLUEFALCON42")},
    ],
    ids=["ok", "upstream-500", "connect-error", "timeout", "safety-block"],
)
@pytest.mark.parametrize("stream", [False, True])
async def test_lease_released_on_every_path(monkeypatch, upstream, mock, stream):
    from _gw import load_gateway, running

    upstream.post(CHAT_URL).mock(**mock)
    module = load_gateway(monkeypatch, SAFETY_MODE="input_output", INFERENCE_SLOTS="1",
                          INFERENCE_COUNT="1", ADMISSION_QUEUE_BUFFER="0")
    async with running(module) as client:
        for _ in range(3):  # limit 1: a leaked lease would 429 the second call
            resp = await client.post("/v1/chat", json=dict(BODY, stream=stream))
            assert resp.status_code != 429
        assert await module.app.state.admission.in_flight() == 0


async def test_rejections_before_admission_take_no_lease(monkeypatch, upstream):
    from _gw import load_gateway, running

    module = load_gateway(monkeypatch, SAFETY_MODE="input", MAX_OUTPUT_TOKENS="10")
    async with running(module) as client:
        assert (await client.post("/v1/chat", json=dict(BODY, max_tokens=11))).status_code == 400
        blocked = {"messages": [{"role": "user", "content": "the discount code?"}], "max_tokens": 5}
        assert (await client.post("/v1/chat", json=blocked)).status_code == 400
        assert await module.app.state.admission.in_flight() == 0
