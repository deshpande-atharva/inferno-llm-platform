"""scripts/seed_demo.py: the demo account's conversations (screenshots, demos)."""

import re
import time

import anyio
import pytest
from _load import load

seed_demo = load("seed_demo")


@pytest.fixture
def repo(monkeypatch):
    from moto import mock_aws

    for key, value in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                       "AWS_SESSION_TOKEN": "testing", "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(key, value)
    with mock_aws():
        from app.conversations import DynamoConversationRepository
        from app.dynamo import DynamoTable, create_table, make_client

        client = make_client("us-east-1")
        create_table(client, "inferno-test")
        clock = seed_demo.Clock(time.time())
        yield DynamoConversationRepository(DynamoTable(client, "inferno-test"), ttl_days=30, clock=clock), clock


def run(fn, *args):
    return anyio.run(fn, *args)


def test_wipe_touches_only_the_demo_user_and_seed_is_repeatable(repo):
    from app.conversations import Message

    repo, clock = repo

    async def leftovers():
        for user in ("dev-demo", "dev-demo", "dev-bob"):
            c = await repo.create(user, "")
            await repo.append_turn(user, c.id, [Message("m" + c.id, "user", "e2e leftover", 5, 1.0)])

    run(leftovers)
    assert run(seed_demo.wipe, repo, "dev-demo") == 2
    ids = run(seed_demo.seed, repo, clock, time.time())
    assert run(seed_demo.wipe, repo, "dev-demo") == len(ids) == 7  # a re-run starts clean
    ids = run(seed_demo.seed, repo, clock, time.time())

    async def state():
        demo = await repo.list_for_user("dev-demo")
        bob = await repo.list_for_user("dev-bob")
        msgs = {c.id: await repo.messages(c.id) for c in demo}
        return demo, bob, msgs

    demo, bob, msgs = run(state)
    assert len(bob) == 1  # other users untouched
    assert sorted(c.id for c in demo) == sorted(ids.values())
    by_key = {k: next(c for c in demo if c.id == v) for k, v in ids.items()}
    # Varied: code, a long answer, one truncated at max_tokens, a table, a renamed one.
    assert any("```python" in m.content for m in msgs[ids["code"]])
    assert len(msgs[ids["code"]]) == 4 and len(msgs[ids["cap"]]) == 4  # two-turn conversations
    assert max(len(m.content) for m in msgs[ids["long"]]) > 2000
    cut = [m for m in msgs[ids["truncated"]] if m.role == "assistant"]
    assert cut[0].truncated and cut[0].truncated_reason == "length"
    assert any("|---|" in m.content for m in msgs[ids["table"]])
    # Phase 6: one answer per model badge state; older conversations have none.
    answers = [m for m in msgs[ids["models"]] if m.role == "assistant"]
    assert [(m.model, m.fallback_reason) for m in answers] == [("fast", None), ("smart", None), ("fast", "full")]
    assert all(m.model is None for m in msgs[ids["code"]])
    assert by_key["long"].title == "Lisbon in March"
    # The rest are titled by the gateway's own auto_title rule.
    assert by_key["code"].title == "How do I retry an HTTP..."
    # Backdated: today, yesterday and earlier this week, newest created last.
    now = time.time()
    ages = {k: now - c.updated_at for k, c in by_key.items()}
    assert ages["models"] < ages["code"] < ages["cap"] < ages["long"] < 6 * 3600
    assert 86400 < ages["email"] < 2 * 86400 and ages["table"] > 5 * 86400
    assert [c.id for c in demo][0] == ids["models"]  # Phase 6: newest, top of the sidebar


def test_refuses_anything_but_a_local_endpoint():
    seed_demo.check_local("http://127.0.0.1:8002")
    seed_demo.check_local("http://dynamodb-local:8000")
    for bad in ("https://dynamodb.us-east-1.amazonaws.com", "http://10.0.0.5:8000"):
        with pytest.raises(SystemExit, match="local dynamodb-local only"):
            seed_demo.check_local(bad)


def test_demo_content_is_ascii_and_has_no_product_names():
    for conv in seed_demo.CONVERSATIONS:
        for question, answer, *_ in conv["turns"]:
            for text in (question, answer):
                text.encode("ascii")
                assert not re.search(r"\b" + "Cla" + "ude" + r"\b", text)

