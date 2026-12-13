"""Server-side conversation store (Phase 3c, repository pattern from Week 6).

Why the server holds the history: on POST /v1/chat the client sends the whole
history, assistant turns included, and nothing stops it from inventing them
(the fake-history injection, course notes "Storing Humanity's AI
conversations" and Lecture 2 Appendix A point 3). On
POST /v1/conversations/{id}/messages the client sends ONE new user message;
every earlier turn, and every assistant turn, comes from this store.

ConversationRepository (SPEC conversation_store):
  memory    InMemoryConversationRepository: one task only (tests, gateway alone)
  dynamodb  DynamoConversationRepository, in the gateway's single table:
              PK=USER#<user_id>  SK=CONV#<ulid>  conversation metadata + turn lock
              PK=CONV#<ulid>     SK=MSG#<ulid>   one message (with its token count)
            Listing a user's conversations is one Query on USER#<id>; a
            conversation's messages are one Query on CONV#<id>, already in
            order (ULIDs sort by time). Ownership: a conversation is only ever
            looked up under the caller's own USER# partition.

Turn lock: one turn at a time per conversation (two concurrent turns would
both build history without the other's answer, then interleave). A lease on
the metadata item, like the Phase 3b admission leases: SPEC
conversation_turn_ttl_s (30 s), renewed every conversation_turn_renew_s
(10 s) while the turn runs. A gateway that dies mid-turn stops renewing and
the conversation is free again within the TTL, with no operator.

Retention: SPEC conversation_ttl_days (DynamoDB TTL attribute expires_at).
Each message expires that long after it was written; the metadata that long
after the conversation's last turn. 0 = keep forever.
"""

import re
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace

from app.dynamo import TTL_ATTRIBUTE, DynamoTable, is_conditional_failure
from app.ids import new_ulid

MAX_TITLE_CHARS = 80


@dataclass(frozen=True)
class Message:
    id: str
    role: str  # user | assistant
    content: str
    tokens: int  # content + chat-template overhead, as counted when saved
    created_at: float
    truncated: bool = False
    truncated_reason: str | None = None
    blocked: bool = False
    model: str | None = None  # Phase 6: the pool that answered (assistant messages); None before Phase 6
    # Phase 6: set when a smart request was answered by fast (not_configured | down | full | upstream_error)
    fallback_reason: str | None = None

    def public(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Conversation:
    id: str
    user_id: str
    title: str
    created_at: float
    updated_at: float
    message_count: int = 0

    def public(self) -> dict:
        return {"id": self.id, "title": self.title, "created_at": self.created_at,
                "updated_at": self.updated_at, "message_count": self.message_count}


def title_from(content: str) -> str:
    text = " ".join(content.split())
    return text if len(text) <= MAX_TITLE_CHARS else text[:MAX_TITLE_CHARS - 3] + "..."


# Markdown and quoting that make a poor title start: "# Heading", "> quote",
# "- item", "```py", "**bold**".
_TITLE_NOISE = re.compile(r"[`*_#>~\[\]]+")
_TRAILING_PUNCT = ",;:.-([{\"'"


def auto_title(content: str, words: int = 6) -> str:
    """A title from the first `words` words of a message, no model call.

    Markdown marks are dropped, trailing punctuation trimmed, and "..." marks a
    cut. Empty when nothing usable is left (the conversation stays untitled)."""
    if words <= 0:
        return ""
    tokens = _TITLE_NOISE.sub(" ", content).split()
    kept = tokens[:words]
    if not kept:
        return ""
    cut = len(tokens) > words
    kept[-1] = kept[-1].rstrip(_TRAILING_PUNCT) or kept[-1]
    title = " ".join(kept).strip()
    if title and title[0].islower():
        title = title[0].upper() + title[1:]
    if cut and not title.endswith(("?", "!")):
        title += "..."
    return title_from(title)


class ConversationRepository(ABC):
    """Every method raises DYNAMO_ERRORS (or nothing, in memory) when the
    store fails; the routes turn that into 503 store_unavailable."""

    def __init__(self, ttl_days: float, clock: Callable[[], float] = time.time):
        self.ttl_days = ttl_days
        self.clock = clock

    def expires_at(self, now: float) -> int | None:
        return int(now + self.ttl_days * 86400) if self.ttl_days > 0 else None

    @abstractmethod
    async def create(self, user_id: str, title: str = "") -> Conversation: ...

    @abstractmethod
    async def list_for_user(self, user_id: str, limit: int = 50) -> list[Conversation]:
        """Newest first (by creation time)."""

    @abstractmethod
    async def get(self, user_id: str, conv_id: str) -> Conversation | None:
        """None when it does not exist OR belongs to someone else."""

    @abstractmethod
    async def messages(self, conv_id: str) -> list[Message]:
        """Oldest first. Call get() first: this does not check ownership."""

    @abstractmethod
    async def append_turn(self, user_id: str, conv_id: str, messages: list[Message],
                          title: str | None = None) -> bool:
        """Save the messages of one turn (and set the title when given).
        False when the conversation no longer exists (deleted mid-turn)."""

    @abstractmethod
    async def delete(self, user_id: str, conv_id: str) -> bool: ...

    @abstractmethod
    async def rename(self, user_id: str, conv_id: str, title: str) -> Conversation | None:
        """Set the title (Phase 5, the UI's rename). None when it does not exist."""

    @abstractmethod
    async def set_title_if_untitled(self, user_id: str, conv_id: str, title: str) -> bool:
        """Auto-title: set the title only while it is still empty, atomically,
        so a rename (before or during the first answer) always wins. True if set."""

    @abstractmethod
    async def acquire_turn(self, user_id: str, conv_id: str, lock_id: str, ttl_s: float) -> bool:
        """Take the turn lock: True if free, expired, or already ours."""

    @abstractmethod
    async def renew_turn(self, user_id: str, conv_id: str, lock_id: str, ttl_s: float) -> bool:
        """Push our lock's expiry out. False when we no longer hold it."""

    @abstractmethod
    async def release_turn(self, user_id: str, conv_id: str, lock_id: str) -> None: ...


# ----------------------------------------------------------------- in memory
@dataclass
class _MemConv:
    conv: Conversation
    messages: list[Message] = field(default_factory=list)
    lock_id: str | None = None
    lock_until: float = 0.0


class InMemoryConversationRepository(ConversationRepository):
    def __init__(self, ttl_days: float = 0, clock: Callable[[], float] = time.time):
        super().__init__(ttl_days, clock)
        self._convs: dict[tuple[str, str], _MemConv] = {}

    async def create(self, user_id: str, title: str = "") -> Conversation:
        now = self.clock()
        conv = Conversation(new_ulid(), user_id, title, now, now)
        self._convs[(user_id, conv.id)] = _MemConv(conv)
        return conv

    async def list_for_user(self, user_id: str, limit: int = 50) -> list[Conversation]:
        mine = [c.conv for (uid, _), c in self._convs.items() if uid == user_id]
        return sorted(mine, key=lambda c: c.id, reverse=True)[:limit]

    async def get(self, user_id: str, conv_id: str) -> Conversation | None:
        c = self._convs.get((user_id, conv_id))
        return c.conv if c else None

    async def messages(self, conv_id: str) -> list[Message]:
        for (_, cid), c in self._convs.items():
            if cid == conv_id:
                return list(c.messages)
        return []

    async def append_turn(self, user_id: str, conv_id: str, messages: list[Message],
                          title: str | None = None) -> bool:
        c = self._convs.get((user_id, conv_id))
        if c is None:
            return False
        c.messages.extend(messages)
        c.conv = replace(c.conv, updated_at=self.clock(), message_count=c.conv.message_count + len(messages),
                         title=title if title is not None else c.conv.title)
        return True

    async def delete(self, user_id: str, conv_id: str) -> bool:
        return self._convs.pop((user_id, conv_id), None) is not None

    async def rename(self, user_id: str, conv_id: str, title: str) -> Conversation | None:
        c = self._convs.get((user_id, conv_id))
        if c is None:
            return None
        c.conv = replace(c.conv, title=title)
        return c.conv

    async def set_title_if_untitled(self, user_id: str, conv_id: str, title: str) -> bool:
        c = self._convs.get((user_id, conv_id))
        if c is None or c.conv.title or not title:
            return False
        c.conv = replace(c.conv, title=title)
        return True

    async def acquire_turn(self, user_id: str, conv_id: str, lock_id: str, ttl_s: float) -> bool:
        c = self._convs.get((user_id, conv_id))
        now = self.clock()
        if c is None or (c.lock_id not in (None, lock_id) and c.lock_until > now):
            return False
        c.lock_id, c.lock_until = lock_id, now + ttl_s
        return True

    async def renew_turn(self, user_id: str, conv_id: str, lock_id: str, ttl_s: float) -> bool:
        c = self._convs.get((user_id, conv_id))
        if c is None or c.lock_id != lock_id:
            return False
        c.lock_until = self.clock() + ttl_s
        return True

    async def release_turn(self, user_id: str, conv_id: str, lock_id: str) -> None:
        c = self._convs.get((user_id, conv_id))
        if c is not None and c.lock_id == lock_id:
            c.lock_id, c.lock_until = None, 0.0


# ------------------------------------------------------------------ DynamoDB
def user_pk(user_id: str) -> str:
    return "USER#" + user_id


def conv_sk(conv_id: str) -> str:
    return "CONV#" + conv_id


def conv_pk(conv_id: str) -> str:
    return "CONV#" + conv_id


def msg_sk(msg_id: str) -> str:
    return "MSG#" + msg_id


class DynamoConversationRepository(ConversationRepository):
    def __init__(self, table: DynamoTable, ttl_days: float = 30, clock: Callable[[], float] = time.time):
        super().__init__(ttl_days, clock)
        self.table = table

    @staticmethod
    def _conv(item: dict) -> Conversation:
        return Conversation(id=item["SK"][len("CONV#"):], user_id=item["PK"][len("USER#"):],
                            title=item.get("title", ""), created_at=float(item["created_at"]),
                            updated_at=float(item["updated_at"]), message_count=int(item.get("message_count", 0)))

    @staticmethod
    def _msg(item: dict) -> Message:
        return Message(id=item["SK"][len("MSG#"):], role=item["role"], content=item.get("content", ""),
                       tokens=int(item.get("tokens", 0)), created_at=float(item["created_at"]),
                       truncated=bool(item.get("truncated", False)),
                       truncated_reason=item.get("truncated_reason"), blocked=bool(item.get("blocked", False)),
                       model=item.get("model"), fallback_reason=item.get("fallback_reason"))

    async def create(self, user_id: str, title: str = "") -> Conversation:
        now = self.clock()
        conv = Conversation(new_ulid(), user_id, title, now, now)
        await self.table.put({"PK": user_pk(user_id), "SK": conv_sk(conv.id), "title": title,
                              "created_at": now, "updated_at": now, "message_count": 0,
                              TTL_ATTRIBUTE: self.expires_at(now)})
        return conv

    async def list_for_user(self, user_id: str, limit: int = 50) -> list[Conversation]:
        items = await self.table.query(user_pk(user_id), "CONV#", newest_first=True, limit=limit)
        return [self._conv(i) for i in items]

    async def get(self, user_id: str, conv_id: str) -> Conversation | None:
        item = await self.table.get(user_pk(user_id), conv_sk(conv_id), consistent=True)
        return self._conv(item) if item else None

    async def messages(self, conv_id: str) -> list[Message]:
        items = await self.table.query(conv_pk(conv_id), "MSG#", consistent=True)
        return [self._msg(i) for i in items]

    async def append_turn(self, user_id: str, conv_id: str, messages: list[Message],
                          title: str | None = None) -> bool:
        now = self.clock()
        expires = self.expires_at(now)
        expr = "SET updated_at = :now, message_count = if_not_exists(message_count, :zero) + :n"
        values: dict = {":now": now, ":zero": 0, ":n": len(messages)}
        if expires is not None:
            expr += ", #ttl = :exp"
            values[":exp"] = expires
        if title is not None:
            expr += ", title = :title"
            values[":title"] = title
        try:
            # Metadata first, conditional on existence: a conversation deleted
            # mid-turn is not resurrected and gets no orphan messages.
            await self.table.update(user_pk(user_id), conv_sk(conv_id), expr, values,
                                    condition="attribute_exists(PK)",
                                    names={"#ttl": TTL_ATTRIBUTE} if expires is not None else None)
        except Exception as exc:
            if is_conditional_failure(exc):
                return False
            raise
        for m in messages:
            await self.table.put({"PK": conv_pk(conv_id), "SK": msg_sk(m.id), "role": m.role,
                                  "content": m.content, "tokens": m.tokens, "created_at": m.created_at,
                                  "truncated": m.truncated, "truncated_reason": m.truncated_reason,
                                  "blocked": m.blocked, "model": m.model,
                                  "fallback_reason": m.fallback_reason, TTL_ATTRIBUTE: expires})
        return True

    async def delete(self, user_id: str, conv_id: str) -> bool:
        """Metadata first (the conversation 404s at once), then the messages.
        If the batch delete fails half-way the leftovers are unreachable
        (every read checks the metadata) and expire by TTL."""
        try:
            await self.table.delete(user_pk(user_id), conv_sk(conv_id), condition="attribute_exists(PK)")
        except Exception as exc:
            if is_conditional_failure(exc):
                return False
            raise
        items = await self.table.query(conv_pk(conv_id), "MSG#")
        await self.table.batch_delete([(i["PK"], i["SK"]) for i in items])
        return True

    async def rename(self, user_id: str, conv_id: str, title: str) -> Conversation | None:
        """Conditional on existence (a deleted conversation is not resurrected).
        updated_at is NOT touched: renaming is not activity."""
        try:
            await self.table.update(user_pk(user_id), conv_sk(conv_id), "SET title = :title",
                                    {":title": title}, condition="attribute_exists(PK)")
        except Exception as exc:
            if is_conditional_failure(exc):
                return None
            raise
        return await self.get(user_id, conv_id)

    async def set_title_if_untitled(self, user_id: str, conv_id: str, title: str) -> bool:
        """One conditional write: exists AND (no title OR title = ""). updated_at untouched."""
        if not title:
            return False
        try:
            await self.table.update(
                user_pk(user_id), conv_sk(conv_id), "SET title = :title", {":title": title, ":empty": ""},
                condition="attribute_exists(PK) AND (attribute_not_exists(title) OR title = :empty)")
        except Exception as exc:
            if is_conditional_failure(exc):
                return False
            raise
        return True

    async def acquire_turn(self, user_id: str, conv_id: str, lock_id: str, ttl_s: float) -> bool:
        now = self.clock()
        try:
            await self.table.update(
                user_pk(user_id), conv_sk(conv_id),
                "SET turn_lock_id = :id, turn_lock_until = :until",
                {":id": lock_id, ":until": now + ttl_s, ":now": now},
                condition="attribute_exists(PK) AND (attribute_not_exists(turn_lock_until)"
                          " OR turn_lock_until < :now OR turn_lock_id = :id)")
        except Exception as exc:
            if is_conditional_failure(exc):
                return False
            raise
        return True

    async def renew_turn(self, user_id: str, conv_id: str, lock_id: str, ttl_s: float) -> bool:
        try:
            await self.table.update(user_pk(user_id), conv_sk(conv_id), "SET turn_lock_until = :until",
                                    {":id": lock_id, ":until": self.clock() + ttl_s},
                                    condition="turn_lock_id = :id")
        except Exception as exc:
            if is_conditional_failure(exc):
                return False
            raise
        return True

    async def release_turn(self, user_id: str, conv_id: str, lock_id: str) -> None:
        try:
            await self.table.update(user_pk(user_id), conv_sk(conv_id), "REMOVE turn_lock_id, turn_lock_until",
                                    {":id": lock_id}, condition="turn_lock_id = :id")
        except Exception as exc:
            if not is_conditional_failure(exc):
                raise


# ------------------------------------------------------------ history trim
@dataclass(frozen=True)
class History:
    messages: list[dict]  # what goes to llama-server after the system prompt, new message last
    used: int  # stored messages included
    dropped: int  # stored messages left out (oldest first)
    tokens: int  # stored-count total of `messages`


def history_budget(max_input_tokens: int, ctx_per_slot: int, system_tokens: int, max_tokens: int) -> int:
    """Tokens the history (new message included) may use: the input cap, and
    what is left of one slot's context after the system prompt and the
    answer. Locally: min(1024, 2048 - 41 - max_tokens)."""
    return max(0, min(max_input_tokens, ctx_per_slot - system_tokens - max_tokens))


def build_history(stored: list[Message], new_message: dict, new_tokens: int, budget: int) -> History | None:
    """Newest turns that fit in `budget`, dropping OLDEST turns first.

    A turn is one user message and the assistant message(s) after it; turns
    are kept or dropped whole, so the history never opens with an assistant
    message that answers a question the model cannot see.
    None when the new message alone does not fit."""
    if new_tokens > budget:
        return None
    turns: list[list[Message]] = []
    for m in stored:
        if m.role == "user" or not turns:
            turns.append([m])
        else:
            turns[-1].append(m)
    kept: list[list[Message]] = []
    total = new_tokens
    for turn in reversed(turns):
        cost = sum(m.tokens for m in turn)
        if total + cost > budget:
            break
        kept.append(turn)
        total += cost
    kept.reverse()
    msgs = [m for turn in kept for m in turn]
    return History(
        messages=[{"role": m.role, "content": m.content} for m in msgs] + [new_message],
        used=len(msgs),
        dropped=len(stored) - len(msgs),
        tokens=total,
    )
