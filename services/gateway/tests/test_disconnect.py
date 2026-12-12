"""Task 10: cancel upstream generation when the client disconnects.

Baseline evidence (results/local-baseline, Scenario C and the collapse test):
non-stream answers kept generating 88-106 s after the ALB returned 504, and
that abandoned work slowed the next user 2x. The fix: close the upstream
stream (llama-server then frees the slot), release the admission lease, emit
ClientDisconnects."""

import anyio
import httpx
import pytest

from _gw import CHAT_URL, SlowUpstream, call_asgi, load_gateway, log_events, metric_sum

pytestmark = pytest.mark.anyio

BODY = {"messages": [{"role": "user", "content": "write an essay"}], "max_tokens": 64}


async def run_with_disconnect(module, upstream_stream: SlowUpstream, body: dict, disconnect_when):
    app = module.app
    disconnect = anyio.Event()

    def on_send(message):
        if disconnect_when(message):
            disconnect.set()

    async with app.router.lifespan_context(app):
        with anyio.fail_after(5):
            async with anyio.create_task_group() as tg:

                async def trigger():
                    # Non-stream clients get no bytes before the end: disconnect
                    # once the upstream has started generating.
                    while upstream_stream.sent < 1:
                        await anyio.sleep(0.01)
                    if not disconnect_when(None):
                        return
                    await anyio.sleep(0.05)
                    disconnect.set()

                tg.start_soon(trigger)
                sent = await call_asgi(app, body, disconnect, on_send=on_send)
        in_flight = await app.state.admission.in_flight()
    return sent, in_flight


async def test_stream_disconnect_closes_upstream_and_releases(monkeypatch, upstream, capsys):
    slow = SlowUpstream(first=2)
    upstream.post(CHAT_URL).mock(return_value=httpx.Response(200, stream=slow))
    module = load_gateway(monkeypatch)

    def after_first_delta(message):
        return message is not None and message.get("type") == "http.response.body" and b"delta" in message.get(
            "body", b""
        )

    sent, in_flight = await run_with_disconnect(module, slow, dict(BODY, stream=True), after_first_delta)

    assert slow.closed, "upstream stream must be closed so llama-server frees the slot"
    assert in_flight == 0, "admission lease must be released"
    assert any(b"delta" in m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    out = capsys.readouterr().out
    assert metric_sum(out, "ClientDisconnects") == 1
    events = log_events(out, "client_disconnect")
    assert len(events) == 1 and events[0]["stream"] is True
    assert log_events(out, "request_complete")[0]["status"] == 499


async def test_non_stream_disconnect_cancels_generation(monkeypatch, upstream, capsys):
    slow = SlowUpstream(first=1)
    upstream.post(CHAT_URL).mock(return_value=httpx.Response(200, stream=slow))
    module = load_gateway(monkeypatch, DISCONNECT_POLL_S="0.02")

    sent, in_flight = await run_with_disconnect(module, slow, BODY, lambda message: message is None)

    assert slow.closed
    assert in_flight == 0
    out = capsys.readouterr().out
    assert metric_sum(out, "ClientDisconnects") == 1
    assert log_events(out, "client_disconnect")[0]["stream"] is False
    # Nothing useful can reach a client that is gone; the log records 499.
    assert log_events(out, "request_complete")[0]["status"] == 499
    assert sent[0]["status"] == 499


async def test_no_false_disconnect_on_normal_non_stream(gateway, upstream, capsys):
    from _gw import text_stream

    upstream.post(CHAT_URL).mock(return_value=text_stream("a", "b"))
    async with gateway(DISCONNECT_POLL_S="0.001") as client:
        resp = await client.post("/v1/chat", json=BODY)
    assert resp.status_code == 200
    assert metric_sum(capsys.readouterr().out, "ClientDisconnects") == 0
