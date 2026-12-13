"""Seed the local demo account for screenshots and demos.

The dev issuer's "demo" user (sub dev-demo, Pro tier, password inferno-dev)
gets six realistic conversations: varied topics, one with code (two turns),
one long, one truncated at max_tokens, one with a table, one renamed. Runs
wipe ONLY dev-demo's conversations first, so e2e leftovers never show up;
other users are untouched.

Writes through the gateway's own DynamoConversationRepository (same schema,
same auto_title rule), backdating each conversation so the sidebar shows
Today / Yesterday / Previous 7 days.

LOCAL ONLY: refuses any endpoint that is not localhost (dynamodb-local).

  python3 scripts/seed_demo.py               # wipe dev-demo, write the demo set
  python3 scripts/seed_demo.py --wipe-only   # just remove dev-demo's conversations
  make demo-seed                              # the same, via make
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "services" / "gateway"))

DEMO_USER = "dev-demo"
DEFAULT_ENDPOINT = "http://127.0.0.1:8002"  # dynamodb-local's host port (docker-compose.yml)
DEFAULT_TABLE = "inferno"
DEFAULT_IDS_OUT = REPO_ROOT / "frontend" / ".cache" / "demo-conversations.json"  # git-ignored
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "dynamodb-local"}
MIN, HOUR, DAY = 60, 3600, 86400

# --------------------------------------------------------------------- content
# Each conversation: key (for the screenshot spec), age of its last message,
# optional explicit title (None = the gateway's auto_title of the first
# message), and its turns as (user, assistant, truncated_reason or None[, meta]).
# meta (Phase 6, optional): {"model": fast | smart, "fallback_reason": ...} as the
# gateway stores them; turns without it predate Phase 6 and show no model badge.

CODE_1 = '''Wrap the call in a loop that waits a little longer after each failure, and add
jitter so many clients don't retry in lockstep. Retry only what can succeed on a
second try: timeouts, connection errors and 5xx. A 4xx means the request itself
is wrong, so retrying it only adds load.

```python
import random
import time

import httpx

RETRYABLE = {500, 502, 503, 504}


def get_with_backoff(url: str, attempts: int = 5, base: float = 0.5, cap: float = 8.0) -> httpx.Response:
    for attempt in range(attempts):
        last = attempt == attempts - 1
        try:
            resp = httpx.get(url, timeout=5.0)
        except (httpx.TimeoutException, httpx.ConnectError):
            if last:
                raise
        else:
            if resp.status_code not in RETRYABLE or last:
                return resp
        # Full jitter: a random wait between 0 and the exponential ceiling.
        time.sleep(random.uniform(0, min(cap, base * 2**attempt)))
    raise AssertionError("unreachable")
```

A few notes:

- **Full jitter** (`uniform(0, ceiling)`) spreads retries out better than a fixed
  delay plus a small random offset.
- **Cap the delay** so a long outage doesn't leave a request sleeping for minutes.
- If the server sends `Retry-After`, prefer it to your own schedule: it knows when
  capacity frees up.

For async code the same loop works with `httpx.AsyncClient` and
`await asyncio.sleep(...)`.'''

CODE_2 = '''Use the header when the response is a 429 or 503, still capped, and fall back to
the exponential wait otherwise:

```python
def wait_for(resp: httpx.Response | None, attempt: int, base: float, cap: float) -> float:
    if resp is not None and resp.status_code in (429, 503):
        header = resp.headers.get("retry-after", "")
        if header.isdigit():
            return min(cap, float(header))
    return random.uniform(0, min(cap, base * 2**attempt))
```

Then add `429` to `RETRYABLE`, set `resp = None` at the top of each attempt, and
replace the `time.sleep(...)` line with `time.sleep(wait_for(resp, attempt, base, cap))`.
A timeout has no response, so it keeps the jittered backoff.'''

CAP_1 = '''The CAP theorem says that when a network partition splits a distributed system,
each side has to choose between **consistency** (every read sees the latest
write) and **availability** (every request gets an answer). You can't have both
while the partition lasts. Partitions do happen, so the real question is what
you give up when one occurs.

**Example: a shopping cart stored in two data centers.** The link between them
fails. A customer adds an item through the east site while their phone reads
the cart from the west.

- A **CP** system refuses the west read (or the east write) until the link is
  back. The cart is never wrong, but the customer sees an error.
- An **AP** system serves both sides. The west shows the cart without the new
  item, and the two copies are merged when the link returns.

Amazon's original Dynamo chose AP for carts: a briefly stale cart is better than
a failed checkout. A bank ledger usually chooses CP: a refused transfer is better
than spending the same money twice.'''

CAP_2 = '''Both, chosen per request. DynamoDB keeps every item in three availability zones
and lets you pick the kind of read:

- **Eventually consistent** (the default): may return a value a moment old, stays
  available, and costs half as much.
- **Strongly consistent**: returns the latest acknowledged write, and fails with
  an error rather than answer stale if it can't confirm one.

Writes are acknowledged once a majority of the replicas has them. Global tables,
which span regions, lean AP: every region accepts writes and conflicts resolve
by last writer wins.'''

LISBON = '''Here's a relaxed plan that keeps the walking in neighborhoods where people
actually live and saves the famous sights for early mornings. March is mild
(around 15 to 18 C) with some rain, so pack a light waterproof layer and shoes
with grip: the limestone pavements get slippery.

### Day 1: Alfama and Graca

- **Morning:** start at the Miradouro da Senhora do Monte before 9 for the view
  without the crowds, then walk downhill through Graca.
- **Lunch:** a tasca in Alfama. Order the day's grilled fish and a jug of house
  wine; it's rarely written on a menu.
- **Afternoon:** wander the lanes below the castle rather than paying to go in.
  The Feira da Ladra flea market runs on Tuesday and Saturday mornings.
- **Evening:** fado in a small Alfama house where the singers are neighbors.
  Book ahead and expect a minimum spend instead of a ticket.

### Day 2: Campo de Ourique and Estrela

- **Morning:** coffee and a pastel de nata at a neighborhood bakery, then the
  Mercado de Campo de Ourique for a slow look at the stalls.
- **Midday:** Jardim da Estrela and the basilica across the street.
- **Afternoon:** walk down to the river through Madragoa, then along the water
  to the LX Factory if you want shops, or to Cais do Sodre if you want a drink.
- **Dinner:** petiscos (small plates) in Principe Real. Share five or six:
  octopus salad, pica-pau beef, peixinhos da horta, clams with garlic and
  coriander.

### Day 3: Belem, then the other bank

- **Morning:** be at the Jeronimos Monastery when it opens; the cloister is the
  part worth the ticket. Pasteis de Belem is busy, but the takeaway line moves
  fast.
- **Afternoon:** take the ferry from Cais do Sodre to Cacilhas (about 10
  minutes), then walk the riverside path to the restaurants under the cliff.
- **Evening:** back across for a last dinner in Mouraria, the city's most mixed
  neighborhood, where Portuguese, Cape Verdean and South Asian kitchens sit side
  by side.

**Tips**

- A Viva Viagem card covers the metro, trams, buses and the Cacilhas ferry; top
  it up with zapping credit.
- Tram 28 is charming but packed. Walking the same route is faster and you'll
  see more.
- Many good tascas close on Sundays and between lunch and dinner, so plan meals
  around 13:00 and after 19:30.'''

EMAIL = '''**Subject:** Thursday's planning meeting

Hi Priya,

Thanks for the invite. I won't be able to join on Thursday, but I don't want to
hold anything up. I'll send my notes on the open questions by Wednesday
afternoon, and I'm happy to follow up in the doc or on a short call next week if
anything needs a decision from me.

Best,
Sam'''

PRESS = '''Printing developed over more than a thousand years, in several places, before
it reshaped Europe in the fifteenth century.

**Woodblocks in East Asia.** By the 600s, Chinese printers were carving a whole
page in reverse on a wooden block, inking it, and pressing paper onto it. The
oldest dated printed book that survives, a copy of the Diamond Sutra, was
printed in 868. Block printing suited Chinese well: one block per page, no need
to manage thousands of separate characters.

**Movable type.** Around 1040, Bi Sheng made individual characters from baked
clay, set them in an iron frame, and reused them. Korean printers later cast
type in bronze, and the Jikji, printed in 1377, is the oldest surviving book made
with movable metal type. Even so, with thousands of characters to cast and sort,
woodblocks stayed common.

**Gutenberg in Mainz.** In Europe, an alphabet of a few dozen letters changed the
economics. Johannes Gutenberg, a goldsmith, combined several inventions: a hand
mold that cast identical letters quickly from a tin and lead alloy, an oil-based
ink that stuck to metal, and a screw press adapted from wine making. Around 1450
he borrowed heavily from the merchant Johann Fust to set up a workshop, and the
famous 42-line Bible followed a few years later. When Fust sued to recover his
loan in 1455, the court awarded him'''

DB_CHOICE = '''For conversations specifically, DynamoDB fits the access pattern better, but
Postgres is the safer choice if you also need rich queries. The deciding question
is how you read the data.

| | Postgres | DynamoDB |
|---|---|---|
| Main read | `WHERE user_id = ? ORDER BY updated_at` with an index | one Query on `PK = USER#id` |
| Messages | table joined by `conversation_id` | items under `PK = CONV#id`, sorted by ULID |
| Scaling | vertical, then read replicas | automatic, per partition |
| Search, analytics | SQL, full text, joins | needs a second store (OpenSearch, S3 + Athena) |
| Expiry | a scheduled job | built-in TTL attribute |
| Cost at low traffic | an always-on instance | pay per request |

**My recommendation:** if the app only lists a user's conversations and loads one
at a time, use DynamoDB with one table: the two queries above are its sweet spot,
and TTL handles retention for free. Choose Postgres if you expect to search
message text, report across users, or change access patterns often, since
DynamoDB makes you design the keys around queries you know in advance.'''

# Phase 6: one answer per badge state. Answers adapted from the real side by side
# run (results/local-pools/side-by-side/answers.txt).
LITTLE = '''Little's law says the average number of items in a system equals the arrival
rate times the average time each item spends there. It holds for any stable
system, whatever the distribution of arrivals.'''
FEATHERS = '''They weigh the same: both are one kilogram. The feathers just take up far
more space.'''
SLOTS = '''With 4 slots and about 30 seconds per request, Little's law gives
4 / 30 = 0.13 requests per second, or about 8 a minute. Above that, requests wait
for a slot, so time to first token grows while each answer streams at the same
speed once it starts.'''

CONVERSATIONS: list[dict] = [
    # Oldest first: the store lists by creation order (ULID), newest on top.
    {"key": "table", "age": 5 * DAY + 3 * HOUR, "title": None, "turns": [
        ("For a chat app, should conversations go in Postgres or DynamoDB?", DB_CHOICE, None)]},
    {"key": "truncated", "age": 3 * DAY + 2 * HOUR, "title": None, "turns": [
        ("Give me a detailed history of the printing press, from woodblocks to Gutenberg and beyond.",
         PRESS, "length")]},
    {"key": "email", "age": DAY + 2 * HOUR, "title": None, "turns": [
        ("Draft a short, polite email declining a meeting on Thursday. I'm happy to share notes "
         "async instead.", EMAIL, None)]},
    {"key": "long", "age": 3 * HOUR, "title": "Lisbon in March", "turns": [
        ("Plan three days in Lisbon in March for two people who like food and walking. "
         "Not too touristy, please.", LISBON, None)]},
    {"key": "cap", "age": 95 * MIN, "title": None, "turns": [
        ("Explain the CAP theorem with a concrete example.", CAP_1, None),
        ("So which one is DynamoDB?", CAP_2, None)]},
    {"key": "code", "age": 25 * MIN, "title": None, "turns": [
        ("How do I retry an HTTP call with exponential backoff in Python? Only on timeouts and 5xx.",
         CODE_1, None),
        ("Can it honor Retry-After when the server sends one?", CODE_2, None)]},
    {"key": "models", "age": 10 * MIN, "title": "Fast vs Smart", "turns": [
        ("Summarize Little's law in two sentences.", LITTLE, None, {"model": "fast"}),
        ("Which is heavier, a kilogram of feathers or a kilogram of steel?", FEATHERS, None,
         {"model": "smart"}),
        ("So how many requests a minute can 4 slots take at 30 seconds each?", SLOTS, None,
         {"model": "fast", "fallback_reason": "full"})]},
]


def tokens_of(text: str) -> int:
    """Rough count (about 4 characters a token, plus the template overhead)."""
    return len(text) // 4 + 4


def check_local(endpoint: str) -> None:
    host = urlparse(endpoint).hostname or ""
    if host not in LOCAL_HOSTS:
        sys.exit(f"seed_demo: refusing {endpoint}: local dynamodb-local only ({', '.join(sorted(LOCAL_HOSTS))})")


class Clock:
    def __init__(self, now: float):
        self.now = now

    def __call__(self) -> float:
        return self.now


async def wipe(repo, user_id: str) -> int:
    removed = 0
    while True:
        convs = await repo.list_for_user(user_id, limit=50)
        if not convs:
            return removed
        for c in convs:
            removed += bool(await repo.delete(user_id, c.id))


async def seed(repo, clock: Clock, now: float) -> dict[str, str]:
    from app.conversations import Message, auto_title
    from app.ids import new_ulid

    ids: dict[str, str] = {}
    for conv in CONVERSATIONS:
        turns = conv["turns"]
        # Turns two minutes apart, the last one `age` seconds ago.
        start = now - conv["age"] - 2 * MIN * (len(turns) - 1)
        clock.now = start
        title = conv["title"] or auto_title(turns[0][0])
        created = await repo.create(DEMO_USER, title)
        for i, (question, answer, cut, *meta) in enumerate(turns):
            pool = meta[0] if meta else {}
            clock.now = start + 2 * MIN * i
            messages = [
                Message(new_ulid(), "user", question, tokens_of(question), clock.now - 20),
                Message(new_ulid(), "assistant", answer, tokens_of(answer), clock.now,
                        truncated=cut is not None, truncated_reason=cut,
                        model=pool.get("model"), fallback_reason=pool.get("fallback_reason")),
            ]
            if not await repo.append_turn(DEMO_USER, created.id, messages):
                raise RuntimeError(f"conversation {created.id} vanished while seeding")
        ids[conv["key"]] = created.id
        print(f"  {conv['key']:<10} {created.id}  {title}")
    return ids


async def main_async(args: argparse.Namespace) -> None:
    from app.conversations import DynamoConversationRepository
    from app.dynamo import DynamoTable, make_client

    if not os.environ.get("AWS_ACCESS_KEY_ID"):
        os.environ.update(AWS_ACCESS_KEY_ID="local", AWS_SECRET_ACCESS_KEY="local")
    now = time.time()
    clock = Clock(now)
    table = DynamoTable(make_client(args.region, args.endpoint, timeout_ms=5000), args.table)
    repo = DynamoConversationRepository(table, ttl_days=args.ttl_days, clock=clock)

    removed = await wipe(repo, DEMO_USER)
    print(f"seed_demo: removed {removed} conversation(s) of {DEMO_USER} (other users untouched)")
    if args.wipe_only:
        return
    ids = await seed(repo, clock, now)
    args.ids_out.parent.mkdir(parents=True, exist_ok=True)
    args.ids_out.write_text(json.dumps(ids, indent=1) + "\n")
    print(f"seed_demo: {len(ids)} conversations for {DEMO_USER}; ids in {args.ids_out}")
    print("seed_demo: log in as demo / inferno-dev")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help="dynamodb-local endpoint (default: %(default)s)")
    ap.add_argument("--table", default=DEFAULT_TABLE)
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--ttl-days", type=float, default=30.0, help="matches the SPEC conversation_ttl_days")
    ap.add_argument("--ids-out", type=Path, default=DEFAULT_IDS_OUT, help="where the screenshot spec reads ids")
    ap.add_argument("--wipe-only", action="store_true", help="remove dev-demo's conversations and stop")
    args = ap.parse_args(argv)
    check_local(args.endpoint)

    import anyio

    anyio.run(main_async, args)


if __name__ == "__main__":
    main()
