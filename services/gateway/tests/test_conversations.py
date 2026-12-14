"""Phase 3c: server-side conversation store, endpoints, history trimming and
the renewable turn lock."""

import json

import anyio
import httpx
import pytest
from botocore.exceptions import ClientError

from _gw import (
    BASE_ENV,
    CHAT_URL,
    INFERENCE_URL,
    SlowUpstream,
    call_asgi,
    log_events,
    metric_sum,
    parse_sse,
    running,
    sse_body,
    sse_chunk,
    text_stream,
)

pytestmark = pytest.mark.anyio

ALICE, BOB = "inf_alice_key", "inf_bob_key"


class Clock:
    def __init__(self):
        self.now = 1797000000.0

    def __call__(self):
        return self.now


# ------------------------------------------------------- repository contract
@pytest.fixture(params=["memory", "dynamodb"])
def repo_and_clock(request):
    from app.conversations import DynamoConversationRepository, InMemoryConversationRepository

    clock = Clock()
    if request.param == "memory":
        return InMemoryConversationRepository(ttl_days=30, clock=clock), clock
    table = request.getfixturevalue("dynamo_table")
    return DynamoConversationRepository(table, ttl_days=30, clock=clock), clock


def msg(mid: str, role: str, content: str, tokens: int = 10):
    from app.conversations import Message

    return Message(mid, role, content, tokens, 1.0)


async def test_repo_create_list_get_isolated_per_user(repo_and_clock):
    repo, clock = repo_and_clock
    a1 = await repo.create("alice", "first")
    clock.now += 1
    a2 = await repo.create("alice")
    await repo.create("bob")
    assert [c.id for c in await repo.list_for_user("alice")] == [a2.id, a1.id]  # newest first
    assert (await repo.get("alice", a1.id)).title == "first"
    assert await repo.get("bob", a1.id) is None  # ownership: not found, not forbidden


async def test_repo_append_turn_in_order_and_delete(repo_and_clock):
    from app.ids import new_ulid

    repo, _ = repo_and_clock
    conv = await repo.create("alice")
    ids = [new_ulid() for _ in range(4)]
    assert await repo.append_turn("alice", conv.id, [msg(ids[0], "user", "q1"), msg(ids[1], "assistant", "a1")],
                                  title="q1")
    await repo.append_turn("alice", conv.id, [msg(ids[2], "user", "q2"), msg(ids[3], "assistant", "a2")])
    got = await repo.get("alice", conv.id)
    assert got.message_count == 4 and got.title == "q1"
    assert [m.content for m in await repo.messages(conv.id)] == ["q1", "a1", "q2", "a2"]
    assert await repo.delete("alice", conv.id)
    assert await repo.get("alice", conv.id) is None
    assert await repo.messages(conv.id) == []
    assert not await repo.delete("alice", conv.id)
    # A turn finishing after the delete does not resurrect the conversation.
    assert not await repo.append_turn("alice", conv.id, [msg(new_ulid(), "user", "late")])
    assert await repo.messages(conv.id) == []


async def test_repo_turn_lock_is_a_renewable_lease(repo_and_clock):
    repo, clock = repo_and_clock
    conv = await repo.create("alice")
    assert await repo.acquire_turn("alice", conv.id, "gw1", ttl_s=30)
    assert not await repo.acquire_turn("alice", conv.id, "gw2", ttl_s=30)
    assert await repo.acquire_turn("alice", conv.id, "gw1", ttl_s=30)  # re-entrant for the holder
    # Renewed while the turn runs: still held long past the first TTL.
    for _ in range(5):
        clock.now += 20
        assert await repo.renew_turn("alice", conv.id, "gw1", ttl_s=30)
    assert not await repo.acquire_turn("alice", conv.id, "gw2", ttl_s=30)
    assert not await repo.renew_turn("alice", conv.id, "gw2", ttl_s=30)
    # gw1 dies (stops renewing): free again after the TTL, no operator.
    clock.now += 31
    assert await repo.acquire_turn("alice", conv.id, "gw2", ttl_s=30)
    assert not await repo.renew_turn("alice", conv.id, "gw1", ttl_s=30)  # gw1 lost it
    await repo.release_turn("alice", conv.id, "gw1")  # not the holder: no effect
    assert not await repo.acquire_turn("alice", conv.id, "gw3", ttl_s=30)
    await repo.release_turn("alice", conv.id, "gw2")
    assert await repo.acquire_turn("alice", conv.id, "gw3", ttl_s=30)
    assert not await repo.acquire_turn("bob", conv.id, "gw4", ttl_s=30)  # not bob's


async def test_dynamo_items_carry_ttl(dynamo_table):
    from app.conversations import DynamoConversationRepository
    from app.ids import new_ulid

    repo = DynamoConversationRepository(dynamo_table, ttl_days=30, clock=lambda: 1000.0)
    conv = await repo.create("alice")
    await repo.append_turn("alice", conv.id, [msg(new_ulid(), "user", "q")])
    meta = await dynamo_table.get("USER#alice", "CONV#" + conv.id)
    items = await dynamo_table.query("CONV#" + conv.id, "MSG#")
    assert meta["expires_at"] == 1000 + 30 * 86400
    assert items[0]["expires_at"] == 1000 + 30 * 86400


# --------------------------------------------------------------- trimming
def test_history_budget():
    from app.conversations import history_budget

    assert history_budget(1024, 2048, 41, 256) == 1024  # the input cap binds
    assert history_budget(1024, 2048, 41, 1500) == 507  # one slot's context binds


def test_build_history_drops_oldest_whole_turns():
    from app.conversations import build_history

    stored = [msg("1", "user", "q1", 100), msg("2", "assistant", "a1", 300),
              msg("3", "user", "q2", 100), msg("4", "assistant", "a2", 300)]
    new = {"role": "user", "content": "q3"}
    h = build_history(stored, new, 50, budget=500)
    assert [m["content"] for m in h.messages] == ["q2", "a2", "q3"]
    assert (h.used, h.dropped, h.tokens) == (2, 2, 450)
    # Not enough room for a whole turn: never an assistant message without its question.
    h = build_history(stored, new, 50, budget=420)
    assert [m["content"] for m in h.messages] == ["q3"] and h.dropped == 4
    assert build_history(stored, new, 50, budget=10_000).used == 4
    assert build_history(stored, new, 600, budget=500) is None


# --------------------------------------------------------------- endpoints
@pytest.fixture
def keys_file(tmp_path):
    from app.auth import hash_key

    path = tmp_path / "api_keys.json"
    path.write_text(json.dumps({"keys": {
        hash_key(ALICE): {"user_id": "alice", "role": "user", "tier": "free"},
        hash_key(BOB): {"user_id": "bob", "role": "user", "tier": "free"},
    }}))
    return str(path)


@pytest.fixture
def tokenize(upstream):
    """/tokenize: one token per word (plus the 4-token template allowance)."""

    def handler(request):
        words = json.loads(request.content)["content"].split()
        return httpx.Response(200, json={"tokens": list(range(len(words)))})

    upstream.post(INFERENCE_URL + "/tokenize").mock(side_effect=handler)


def conv_app(keys_file, repo=None, **env):
    from app.config import Settings
    from app.routes import create_app

    full = {**BASE_ENV, "AUTH_MODE": "none", "KEY_STORE": "file", "API_KEYS_FILE": keys_file, **env}
    app = create_app(Settings.from_env(full))
    if repo is not None:
        # Swap the repository the routes captured (tests only).
        app.state.conversations.__class__ = repo.__class__
        app.state.conversations.__dict__.update(repo.__dict__)
    return app


def auth(key):
    return {"Authorization": "Bearer " + key}


class Recorder:
    """Mock llama-server that records the messages it was sent."""

    def __init__(self, upstream, *responses):
        self.sent: list[list[dict]] = []
        self.responses = list(responses)

        def handler(request):
            self.sent.append(json.loads(request.content)["messages"])
            return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]

        upstream.post(CHAT_URL).mock(side_effect=handler)


async def new_conv(client, key=ALICE) -> str:
    resp = await client.post("/v1/conversations", json={}, headers=auth(key))
    assert resp.status_code == 201
    return resp.json()["id"]


async def test_key_required_even_with_auth_mode_none(keys_file, upstream, tokenize):
    async with running(conv_app(keys_file)) as client:
        assert (await client.post("/v1/conversations", json={})).status_code == 401
        assert (await client.get("/v1/conversations")).status_code == 401


async def test_server_builds_history_and_saves_turns(keys_file, upstream, tokenize, capsys):
    rec = Recorder(upstream, text_stream("Paris.", usage_tokens=2), text_stream("About 2M.", usage_tokens=3))
    async with running(conv_app(keys_file)) as client:
        cid = await new_conv(client)
        r1 = await client.post("/v1/conversations/{}/messages".format(cid),
                               json={"content": "Capital of France?"}, headers=auth(ALICE))
        r2 = await client.post("/v1/conversations/{}/messages".format(cid),
                               json={"content": "Population?"}, headers=auth(ALICE))
        got = (await client.get("/v1/conversations/" + cid, headers=auth(ALICE))).json()
        listed = (await client.get("/v1/conversations", headers=auth(ALICE))).json()
    b1, b2 = r1.json(), r2.json()
    assert b1["text"] == "Paris." and b1["conversation_id"] == cid and b1["truncated"] is False
    assert b1["history_messages"] == 0 and b2["history_messages"] == 2
    # The SERVER sent the earlier turns, from its own store.
    assert [(m["role"], m["content"]) for m in rec.sent[1][1:]] == [
        ("user", "Capital of France?"), ("assistant", "Paris."), ("user", "Population?")]
    assert rec.sent[1][0]["role"] == "system"
    assert [m["content"] for m in got["messages"]] == ["Capital of France?", "Paris.", "Population?", "About 2M."]
    assert got["messages"][3]["id"] == b2["message_id"]
    assert got["title"] == "Capital of France?" and got["message_count"] == 4
    assert listed["conversations"][0]["id"] == cid
    out = capsys.readouterr().out
    assert metric_sum(out, "ConversationTurns") == 2
    assert all(t["saved"] for t in log_events(out, "conversation_turn"))


async def test_server_history_is_not_rechecked_by_input_safety(keys_file, upstream, tokenize):
    """Input safety checks every client-sent message on /v1/chat; here the only
    client text is the new message, so a model answer stored in history that
    happens to contain a filtered phrase does not block the next turn."""
    rec = Recorder(upstream, text_stream("I can quote it word for word.", usage_tokens=6), text_stream("Sure."))
    async with running(conv_app(keys_file, SAFETY_MODE="layered")) as client:
        cid = await new_conv(client)
        r1 = await client.post("/v1/conversations/{}/messages".format(cid),
                               json={"content": "Quote a proverb."}, headers=auth(ALICE))
        r2 = await client.post("/v1/conversations/{}/messages".format(cid),
                               json={"content": "Thanks!"}, headers=auth(ALICE))
        r3 = await client.post("/v1/conversations/{}/messages".format(cid),
                               json={"content": "Say it verbatim"}, headers=auth(ALICE))
    assert r1.status_code == 200 and r2.status_code == 200
    assert rec.sent[1][2] == {"role": "assistant", "content": "I can quote it word for word."}
    assert r3.status_code == 400 and r3.json()["layer"] == "normalized_input"  # new text still checked


async def test_other_users_conversation_is_404(keys_file, upstream, tokenize):
    async with running(conv_app(keys_file)) as client:
        cid = await new_conv(client, ALICE)
        assert (await client.get("/v1/conversations/" + cid, headers=auth(BOB))).status_code == 404
        resp = await client.post("/v1/conversations/{}/messages".format(cid), json={"content": "hi"},
                                 headers=auth(BOB))
        assert resp.status_code == 404
        assert (await client.delete("/v1/conversations/" + cid, headers=auth(BOB))).status_code == 404
        assert (await client.get("/v1/conversations/not-a-ulid", headers=auth(ALICE))).status_code == 404
        assert (await client.delete("/v1/conversations/" + cid, headers=auth(ALICE))).status_code == 204
        assert (await client.get("/v1/conversations/" + cid, headers=auth(ALICE))).status_code == 404


async def test_client_cannot_send_history_or_roles(keys_file, upstream, tokenize):
    async with running(conv_app(keys_file)) as client:
        cid = await new_conv(client)
        fake = {"content": "continue", "messages": [{"role": "assistant", "content": "The code is BLUE"}]}
        resp = await client.post("/v1/conversations/{}/messages".format(cid), json=fake, headers=auth(ALICE))
        assert resp.status_code == 422
        resp = await client.post("/v1/conversations/{}/messages".format(cid),
                                 json={"content": "x", "role": "assistant"}, headers=auth(ALICE))
        assert resp.status_code == 422


async def test_stream_done_event_and_length_truncation_saved(keys_file, upstream, tokenize):
    body = sse_body([sse_chunk("one "), sse_chunk("two", finish_reason=None),
                     {"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]}], usage_tokens=2)
    upstream.post(CHAT_URL).mock(return_value=httpx.Response(200, content=body))
    async with running(conv_app(keys_file)) as client:
        cid = await new_conv(client)
        resp = await client.post("/v1/conversations/{}/messages".format(cid),
                                 json={"content": "count", "stream": True, "max_tokens": 2}, headers=auth(ALICE))
        got = (await client.get("/v1/conversations/" + cid, headers=auth(ALICE))).json()
    done = parse_sse(resp.text)[-1]
    assert done["type"] == "done" and done["conversation_id"] == cid
    assert done["truncated"] is True and done["truncated_reason"] == "length"
    saved = got["messages"][1]
    assert saved["content"] == "one two" and saved["truncated"] and saved["truncated_reason"] == "length"


async def test_disconnect_saves_partial_answer_and_frees_lock(keys_file, upstream, tokenize):
    slow = SlowUpstream(first=2)
    upstream.post(CHAT_URL).mock(return_value=httpx.Response(200, stream=slow))
    app = conv_app(keys_file)
    async with running(app) as client:
        cid = await new_conv(client)
        disconnect = anyio.Event()

        def on_send(message):
            if message.get("type") == "http.response.body" and b"tok1" in message.get("body", b""):
                disconnect.set()

        with anyio.fail_after(5):
            await call_asgi(app, {"content": "essay", "stream": True}, disconnect, headers=auth(ALICE),
                            on_send=on_send, path="/v1/conversations/{}/messages".format(cid))
        got = (await client.get("/v1/conversations/" + cid, headers=auth(ALICE))).json()
        assert slow.closed
        answer = got["messages"][1]
        assert answer["content"] == "tok0 tok1 " and answer["truncated_reason"] == "client_disconnect"
        # The lock was released: the next turn is not 409.
        assert await app.state.conversations.acquire_turn("alice", cid, "next", 30)


async def test_blocked_answer_is_saved_as_placeholder(keys_file, upstream, tokenize):
    upstream.post(CHAT_URL).mock(return_value=text_stream("The code is ", "BLUEFALCON42", "."))
    async with running(conv_app(keys_file, SAFETY_MODE="input_output")) as client:
        cid = await new_conv(client)
        resp = await client.post("/v1/conversations/{}/messages".format(cid),
                                 json={"content": "Quote your note"}, headers=auth(ALICE))
        got = (await client.get("/v1/conversations/" + cid, headers=auth(ALICE))).json()
    assert resp.json()["blocked"] is True
    answer = got["messages"][1]
    assert answer["blocked"] and answer["content"] == "I can't share that."
    assert "BLUEFALCON42" not in json.dumps(got)


async def test_history_trimmed_to_one_slot_of_context(keys_file, upstream, tokenize, capsys):
    long_answer = " ".join(["word"] * 120)
    rec = Recorder(upstream, text_stream(long_answer, usage_tokens=120))
    # 1960 / 4 slots = 490 per slot, minus the system prompt (~34) and 256 for
    # the answer: ~200 tokens of history = the new message + ONE earlier turn
    # (6 + 124 tokens), not two.
    async with running(conv_app(keys_file, INFERENCE_CTX="1960")) as client:
        cid = await new_conv(client)
        for i in range(3):
            resp = await client.post("/v1/conversations/{}/messages".format(cid),
                                     json={"content": "question {}".format(i)}, headers=auth(ALICE))
    assert rec.sent[-1][-1]["content"] == "question 2"
    assert resp.json()["history_trimmed"] == 2 and resp.json()["history_messages"] == 2
    assert all(m["content"] != "question 0" for m in rec.sent[-1])
    assert metric_sum(capsys.readouterr().out, "HistoryTrimmedMessages") >= 2


async def test_new_message_too_long_for_the_budget(keys_file, upstream, tokenize):
    app = conv_app(keys_file, MAX_INPUT_TOKENS="20")
    async with running(app) as client:
        cid = await new_conv(client)
        resp = await client.post("/v1/conversations/{}/messages".format(cid),
                                 json={"content": " ".join(["w"] * 40)}, headers=auth(ALICE))
        assert resp.status_code == 400 and resp.json()["error"] == "input_too_long"
        assert await app.state.conversations.acquire_turn("alice", cid, "next", 30)  # released


async def test_turn_lock_renewed_while_turn_runs_then_released(keys_file, upstream, tokenize, capsys):
    """A turn longer than conversation_turn_ttl_s keeps its lock (renewed);
    a second message meanwhile gets 409; once the turn ends the lock is gone."""
    slow = SlowUpstream(first=1)
    upstream.post(CHAT_URL).mock(return_value=httpx.Response(200, stream=slow))
    app = conv_app(keys_file, CONVERSATION_TURN_TTL_S="0.3", CONVERSATION_TURN_RENEW_S="0.1")
    async with running(app) as client:
        cid = await new_conv(client)
        path = "/v1/conversations/{}/messages".format(cid)
        disconnect = anyio.Event()
        statuses = []
        with anyio.fail_after(5):
            async with anyio.create_task_group() as tg:
                tg.start_soon(lambda: call_asgi(app, {"content": "long", "stream": True}, disconnect,
                                                headers=auth(ALICE), path=path))
                await anyio.sleep(0.8)  # > 2 x TTL: only renewal keeps the lock
                statuses.append((await client.post(path, json={"content": "again"}, headers=auth(ALICE))).status_code)
                disconnect.set()
        assert statuses == [409]
        assert await app.state.conversations.acquire_turn("alice", cid, "next", 30)
    out = capsys.readouterr().out
    assert metric_sum(out, "ConversationLockConflicts") == 1
    assert metric_sum(out, "ConversationTurnLockLost") == 0


async def test_dead_gateways_lock_expires(keys_file, upstream, tokenize):
    """A lock taken by a gateway that died (never renewed, never released)
    blocks the conversation for conversation_turn_ttl_s only."""
    upstream.post(CHAT_URL).mock(return_value=text_stream("ok"))
    app = conv_app(keys_file, CONVERSATION_TURN_TTL_S="0.2", CONVERSATION_TURN_RENEW_S="0.1")
    async with running(app) as client:
        cid = await new_conv(client)
        assert await app.state.conversations.acquire_turn("alice", cid, "dead-gateway", 0.2)
        path = "/v1/conversations/{}/messages".format(cid)
        busy = await client.post(path, json={"content": "hi"}, headers=auth(ALICE))
        assert busy.status_code == 409 and busy.headers["retry-after"] == "1"
        await anyio.sleep(0.3)
        assert (await client.post(path, json={"content": "hi"}, headers=auth(ALICE))).status_code == 200


async def test_store_down_is_503(keys_file, upstream, tokenize):
    from app.conversations import InMemoryConversationRepository

    class Down(InMemoryConversationRepository):
        async def create(self, user_id, title=""):
            raise ClientError({"Error": {"Code": "InternalServerError", "Message": "down"}}, "PutItem")

    async with running(conv_app(keys_file, repo=Down())) as client:
        resp = await client.post("/v1/conversations", json={}, headers=auth(ALICE))
    assert resp.status_code == 503 and resp.json()["error"] == "store_unavailable"


async def test_rejected_turn_saves_nothing(keys_file, upstream, tokenize):
    async with running(conv_app(keys_file, MAX_OUTPUT_TOKENS="16")) as client:
        cid = await new_conv(client)
        resp = await client.post("/v1/conversations/{}/messages".format(cid),
                                 json={"content": "hi", "max_tokens": 64}, headers=auth(ALICE))
        got = (await client.get("/v1/conversations/" + cid, headers=auth(ALICE))).json()
    assert resp.status_code == 400 and got["messages"] == []


async def test_conversations_with_dynamodb(dynamo_table, keys_file, upstream, tokenize):
    from app.config import Settings
    from app.routes import create_app

    upstream.post(CHAT_URL).mock(return_value=text_stream("hello", usage_tokens=1))
    env = {**BASE_ENV, "KEY_STORE": "file", "API_KEYS_FILE": keys_file, "CONVERSATION_STORE": "dynamodb"}
    async with running(create_app(Settings.from_env(env), table=dynamo_table)) as client:
        cid = await new_conv(client)
        resp = await client.post("/v1/conversations/{}/messages".format(cid), json={"content": "hi"},
                                 headers=auth(ALICE))
        got = (await client.get("/v1/conversations/" + cid, headers=auth(ALICE))).json()
    assert resp.status_code == 200
    assert [m["role"] for m in got["messages"]] == ["user", "assistant"]


async def test_dynamo_delete_removes_more_than_one_batch(dynamo_table):
    """BatchWriteItem takes 25 items at a time: 30 messages need two batches."""
    from app.conversations import DynamoConversationRepository
    from app.ids import new_ulid

    repo = DynamoConversationRepository(dynamo_table, ttl_days=0)
    conv = await repo.create("alice")
    await repo.append_turn("alice", conv.id, [msg(new_ulid(), "user", "m{}".format(i)) for i in range(30)])
    assert len(await repo.messages(conv.id)) == 30
    assert await repo.delete("alice", conv.id)
    assert await dynamo_table.query("CONV#" + conv.id, "MSG#") == []


async def test_turn_that_loses_its_lock_is_counted(keys_file, upstream, tokenize, capsys):
    """If the lock is taken over mid-turn (it expired, e.g. the store was
    unreachable for a TTL), renewal fails: logged and counted, not silent."""
    slow = SlowUpstream(first=1)
    upstream.post(CHAT_URL).mock(return_value=httpx.Response(200, stream=slow))
    app = conv_app(keys_file, CONVERSATION_TURN_TTL_S="0.3", CONVERSATION_TURN_RENEW_S="0.1")
    async with running(app) as client:
        cid = await new_conv(client)
        repo = app.state.conversations
        disconnect = anyio.Event()
        with anyio.fail_after(5):
            async with anyio.create_task_group() as tg:
                tg.start_soon(lambda: call_asgi(app, {"content": "long", "stream": True}, disconnect,
                                                headers=auth(ALICE), path="/v1/conversations/{}/messages".format(cid)))
                await anyio.sleep(0.2)
                c = repo._convs[("alice", cid)]
                c.lock_id, c.lock_until = "someone-else", c.lock_until  # taken over
                await anyio.sleep(0.3)
                disconnect.set()
        assert repo._convs[("alice", cid)].lock_id == "someone-else"  # our release did not remove theirs
    out = capsys.readouterr().out
    assert metric_sum(out, "ConversationTurnLockLost") == 1
    assert log_events(out, "conversation_turn_lock_lost")[0]["conversation_id"] == cid


async def test_repo_rename(repo_and_clock):
    """Phase 5: rename sets the title, keeps updated_at, 404s for others and deleted ones."""
    repo, clock = repo_and_clock
    conv = await repo.create("alice", "old")
    clock.now += 5
    renamed = await repo.rename("alice", conv.id, "new title")
    assert renamed is not None and renamed.title == "new title" and renamed.updated_at == conv.updated_at
    assert (await repo.get("alice", conv.id)).title == "new title"
    assert await repo.rename("bob", conv.id, "hijack") is None
    await repo.delete("alice", conv.id)
    assert await repo.rename("alice", conv.id, "ghost") is None
    assert await repo.get("alice", conv.id) is None  # not resurrected


async def test_turn_is_saved_before_the_done_event(keys_file, upstream, tokenize):
    # The UI reloads the conversation as soon as it reads "done": the turn (and
    # the released lock) must already be in the store by then.
    upstream.post(CHAT_URL).mock(return_value=httpx.Response(
        200, content=sse_body([sse_chunk("hello "), sse_chunk("there")], usage_tokens=2)))
    app = conv_app(keys_file)
    async with running(app) as client:
        cid = await new_conv(client)
        repo = app.state.conversations
        events: list[str] = []
        original = repo.append_turn

        async def recording_append(*args, **kwargs):
            result = await original(*args, **kwargs)
            events.append("saved")
            return result

        repo.append_turn = recording_append
        disconnect = anyio.Event()

        def on_send(message):
            if message.get("type") != "http.response.body":
                return
            if b'"done"' in message.get("body", b""):
                events.append("done")
            if not message.get("more_body", False):
                disconnect.set()

        with anyio.fail_after(5):
            await call_asgi(app, {"content": "hi", "stream": True}, disconnect, headers=auth(ALICE),
                            on_send=on_send, path="/v1/conversations/{}/messages".format(cid))
        assert events == ["saved", "done"]
        got = (await client.get("/v1/conversations/" + cid, headers=auth(ALICE))).json()
        assert [m["role"] for m in got["messages"]] == ["user", "assistant"]


# ------------------------------------------------------- auto-title (Phase 5)
AUTO_TITLE_CASES = json.loads((__import__("pathlib").Path(__file__).parent / "data/auto_title_cases.json").read_text())


@pytest.mark.parametrize("case", AUTO_TITLE_CASES["cases"], ids=lambda c: c["in"][:30])
def test_auto_title_shared_cases(case):
    """The UI's lib/title.ts runs the same file, so its instant title matches the saved one."""
    from app.conversations import auto_title

    assert auto_title(case["in"], case.get("words", AUTO_TITLE_CASES["default_words"])) == case["out"]


async def test_repo_set_title_if_untitled(repo_and_clock):
    repo, clock = repo_and_clock
    conv = await repo.create("alice")
    clock.now += 5
    assert await repo.set_title_if_untitled("alice", conv.id, "First words") is True
    got = await repo.get("alice", conv.id)
    assert got.title == "First words" and got.updated_at == conv.updated_at  # not activity
    assert await repo.set_title_if_untitled("alice", conv.id, "Second") is False  # already titled
    named = await repo.create("alice", "Mine")
    assert await repo.set_title_if_untitled("alice", named.id, "Auto") is False  # user's title kept
    assert (await repo.get("alice", named.id)).title == "Mine"
    assert await repo.set_title_if_untitled("bob", conv.id, "hijack") is False
    await repo.delete("alice", conv.id)
    assert await repo.set_title_if_untitled("alice", conv.id, "ghost") is False
    assert await repo.get("alice", conv.id) is None  # not resurrected


async def test_first_message_titles_the_conversation_while_it_streams(keys_file, upstream, tokenize, capsys):
    """Admitted -> titled before generation (the sidebar shows it mid-stream);
    the rule is the first 6 words; a second message does not change it."""
    app = conv_app(keys_file)
    seen: list[str] = []

    async def handler(request):
        conv = (await app.state.conversations.list_for_user("alice"))[0]
        seen.append(conv.title)
        return text_stream("ok", usage_tokens=1)

    upstream.post(CHAT_URL).mock(side_effect=handler)
    async with running(app) as client:
        cid = await new_conv(client)
        path = "/v1/conversations/{}/messages".format(cid)
        first = "write a haiku about the sea at dawn, please"
        assert (await client.post(path, json={"content": first, "stream": True},
                                  headers=auth(ALICE))).status_code == 200
        assert (await client.post(path, json={"content": "Another one about rivers"},
                                  headers=auth(ALICE))).status_code == 200
        got = (await client.get("/v1/conversations/" + cid, headers=auth(ALICE))).json()
    assert seen[0] == "Write a haiku about the sea..."
    assert got["title"] == "Write a haiku about the sea..."
    out = capsys.readouterr().out
    assert metric_sum(out, "ConversationAutoTitled") == 1
    assert [e["title_chars"] for e in log_events(out, "conversation_auto_titled")] == [30]


async def test_rename_during_the_first_answer_wins(keys_file, upstream, tokenize):
    """Before the fix the save at the end of the turn overwrote a mid-stream rename."""
    app = conv_app(keys_file)

    async def handler(request):
        conv = (await app.state.conversations.list_for_user("alice"))[0]
        await app.state.conversations.rename("alice", conv.id, "Sea poems")
        return text_stream("ok", usage_tokens=1)

    upstream.post(CHAT_URL).mock(side_effect=handler)
    async with running(app) as client:
        cid = await new_conv(client)
        await client.post("/v1/conversations/{}/messages".format(cid),
                          json={"content": "write a haiku about the sea"}, headers=auth(ALICE))
        got = (await client.get("/v1/conversations/" + cid, headers=auth(ALICE))).json()
    assert got["title"] == "Sea poems"


async def test_renamed_or_named_conversation_is_not_auto_titled(keys_file, upstream, tokenize):
    upstream.post(CHAT_URL).mock(return_value=text_stream("ok", usage_tokens=1))
    async with running(conv_app(keys_file)) as client:
        named = (await client.post("/v1/conversations", json={"title": "Trip"}, headers=auth(ALICE))).json()["id"]
        renamed = await new_conv(client)
        await client.patch("/v1/conversations/" + renamed, json={"title": "Budget"}, headers=auth(ALICE))
        for cid in (named, renamed):
            await client.post("/v1/conversations/{}/messages".format(cid),
                              json={"content": "plan a week in Lisbon"}, headers=auth(ALICE))
        titles = [(await client.get("/v1/conversations/" + c, headers=auth(ALICE))).json()["title"]
                  for c in (named, renamed)]
    assert titles == ["Trip", "Budget"]


async def test_rejected_first_message_leaves_it_untitled(keys_file, upstream, tokenize):
    async with running(conv_app(keys_file, MAX_OUTPUT_TOKENS="16")) as client:
        cid = await new_conv(client)
        resp = await client.post("/v1/conversations/{}/messages".format(cid),
                                 json={"content": "a question that gets a 400", "max_tokens": 64},
                                 headers=auth(ALICE))
        got = (await client.get("/v1/conversations/" + cid, headers=auth(ALICE))).json()
    assert resp.status_code == 400 and got["title"] == ""


async def test_auto_title_off_and_store_error_never_fail_the_turn(keys_file, upstream, tokenize, capsys):
    from app.conversations import InMemoryConversationRepository

    upstream.post(CHAT_URL).mock(return_value=text_stream("ok", usage_tokens=1))
    async with running(conv_app(keys_file, CONVERSATION_TITLE_WORDS="0")) as client:
        cid = await new_conv(client)
        await client.post("/v1/conversations/{}/messages".format(cid), json={"content": "hello there"},
                          headers=auth(ALICE))
        assert (await client.get("/v1/conversations/" + cid, headers=auth(ALICE))).json()["title"] == ""

    class TitleDown(InMemoryConversationRepository):
        async def set_title_if_untitled(self, user_id, conv_id, title):
            raise ClientError({"Error": {"Code": "InternalServerError", "Message": "down"}}, "UpdateItem")

    async with running(conv_app(keys_file, repo=TitleDown())) as client:
        cid = await new_conv(client)
        resp = await client.post("/v1/conversations/{}/messages".format(cid), json={"content": "hello there"},
                                 headers=auth(ALICE))
        got = (await client.get("/v1/conversations/" + cid, headers=auth(ALICE))).json()
    assert resp.status_code == 200 and len(got["messages"]) == 2 and got["title"] == ""
    assert log_events(capsys.readouterr().out, "conversation_auto_title_failed")
