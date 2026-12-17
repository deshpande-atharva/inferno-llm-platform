"""Conversation endpoints (Phase 3c). A key is required in every auth_mode.

  POST   /v1/conversations                 {title?}                    201
  GET    /v1/conversations                 ?limit=50 (newest first)
  GET    /v1/conversations/{id}            metadata + messages
  PATCH  /v1/conversations/{id}            {title}  (Phase 5: rename)
  DELETE /v1/conversations/{id}                                        204
  POST   /v1/conversations/{id}/messages   {content, max_tokens, stream}

Someone else's conversation is 404, never 403 (a caller cannot learn that an
id exists). A store failure is 503 store_unavailable.

One turn (POST .../messages):
  1. take the conversation's turn lock (409 conversation_busy if another turn
     is running), renewed every conversation_turn_renew_s while this one runs;
  2. the SERVER builds the history from the store, trimmed oldest turn first
     to history_budget() (the input cap, and one slot's context minus the
     system prompt and the answer);
  3. the shared ChatPipeline runs it (the input safety filter sees only the
     NEW message; the history was checked when it was new);
  4. on_finish (exactly once, shielded): save the user message and what the
     client saw of the answer, truncated=true with the reason when it was cut
     (length, client_disconnect, otpm_cut, upstream_error) and the placeholder,
     never the leaked text, when it was blocked; release the lock.
     Nothing is saved when the request was rejected before generation (the
     client retries) or failed upstream before any text.
"""

import asyncio
import math
import time

import anyio
import httpx
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, Response

from app.admission import lease_id
from app.auth import Authenticator, AuthError, Identity
from app.config import Settings
from app.conversations import (
    ConversationRepository,
    Message,
    auto_title,
    build_history,
    history_budget,
    title_from,
)
from app.dynamo import DYNAMO_ERRORS
from app.ids import is_ulid, new_ulid
from app.metrics import Metrics, log
from app.pipeline import ChatPipeline, TurnHooks, TurnResult, error
from app.pools import PoolUnavailable
from app.schemas import CreateConversation, PostMessage, RenameConversation
from app.tokens import TEMPLATE_TOKENS_PER_MESSAGE, TokenCount, estimate_tokens


def add_conversation_routes(app: FastAPI, *, settings: Settings, authenticator: Authenticator,
                            pipeline: ChatPipeline, repo: ConversationRepository, metrics: Metrics,
                            auth_failure) -> None:

    async def who(authorization: str | None, path: str) -> Identity | JSONResponse:
        try:
            return await authenticator.require_key(authorization)
        except AuthError as exc:
            return auth_failure(exc, path)

    def store_unavailable(op: str, exc: BaseException) -> JSONResponse:
        metrics.emit(ConversationStoreErrors=1)
        log(event="conversation_store_error", op=op, error=type(exc).__name__)
        return error(503, {"error": "store_unavailable", "detail": "the conversation store is unavailable"},
                     {"Retry-After": "5"})

    def not_found() -> JSONResponse:
        return error(404, {"error": "not_found", "detail": "no such conversation"})

    async def count_message(msg: dict, pool: str) -> int:
        """Exact count from the pool's /tokenize (one cheap call per turn, no slot);
        the conservative estimate x tokenize_fallback_multiplier if it fails."""
        try:
            return await pipeline.tokens(pool).tokenize([msg])
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return math.ceil(estimate_tokens([msg]) * settings.tokenize_fallback_multiplier)

    @app.post("/v1/conversations", status_code=201)
    async def create_conversation(body: CreateConversation | None = None,
                                  authorization: str | None = Header(default=None)):
        identity = await who(authorization, "/v1/conversations")
        if isinstance(identity, JSONResponse):
            return identity
        try:
            conv = await repo.create(identity.user_id, title_from(body.title) if body else "")
        except DYNAMO_ERRORS as exc:
            return store_unavailable("create", exc)
        log(event="conversation_created", user_id=identity.user_id, conversation_id=conv.id)
        return JSONResponse(conv.public(), status_code=201)

    @app.get("/v1/conversations")
    async def list_conversations(limit: int = 50, authorization: str | None = Header(default=None)):
        identity = await who(authorization, "/v1/conversations")
        if isinstance(identity, JSONResponse):
            return identity
        try:
            convs = await repo.list_for_user(identity.user_id, max(1, min(limit, 100)))
        except DYNAMO_ERRORS as exc:
            return store_unavailable("list", exc)
        return {"conversations": [c.public() for c in convs]}

    @app.get("/v1/conversations/{conv_id}")
    async def get_conversation(conv_id: str, authorization: str | None = Header(default=None)):
        identity = await who(authorization, "/v1/conversations/{id}")
        if isinstance(identity, JSONResponse):
            return identity
        if not is_ulid(conv_id):
            return not_found()
        try:
            conv = await repo.get(identity.user_id, conv_id)
            if conv is None:
                return not_found()
            messages = await repo.messages(conv_id)
        except DYNAMO_ERRORS as exc:
            return store_unavailable("get", exc)
        return {**conv.public(), "messages": [m.public() for m in messages]}

    @app.patch("/v1/conversations/{conv_id}")
    async def rename_conversation(conv_id: str, body: RenameConversation,
                                  authorization: str | None = Header(default=None)):
        identity = await who(authorization, "/v1/conversations/{id}")
        if isinstance(identity, JSONResponse):
            return identity
        if not is_ulid(conv_id):
            return not_found()
        title = title_from(body.title)
        if not title:
            return error(422, {"error": "invalid_title", "detail": "the title is empty"})
        try:
            conv = await repo.rename(identity.user_id, conv_id, title)
        except DYNAMO_ERRORS as exc:
            return store_unavailable("rename", exc)
        if conv is None:
            return not_found()
        metrics.emit(ConversationRenames=1)
        log(event="conversation_renamed", user_id=identity.user_id, conversation_id=conv_id)
        return conv.public()

    @app.delete("/v1/conversations/{conv_id}", status_code=204)
    async def delete_conversation(conv_id: str, authorization: str | None = Header(default=None)):
        identity = await who(authorization, "/v1/conversations/{id}")
        if isinstance(identity, JSONResponse):
            return identity
        if not is_ulid(conv_id):
            return not_found()
        try:
            deleted = await repo.delete(identity.user_id, conv_id)
        except DYNAMO_ERRORS as exc:
            return store_unavailable("delete", exc)
        if not deleted:
            return not_found()
        log(event="conversation_deleted", user_id=identity.user_id, conversation_id=conv_id)
        return Response(status_code=204)

    @app.post("/v1/conversations/{conv_id}/messages")
    async def post_message(conv_id: str, body: PostMessage, request: Request,
                           authorization: str | None = Header(default=None)):
        identity = await who(authorization, "/v1/conversations/{id}/messages")
        if isinstance(identity, JSONResponse):
            return identity
        if not is_ulid(conv_id):
            return not_found()
        uid = identity.user_id
        # SPEC ui_models: which pools the chat UI path may use (first = default). Refused
        # before anything is charged or locked, so a refused model costs no slot.
        model = body.model or settings.ui_models[0]
        if model not in settings.ui_models:
            metrics.emit(ModelNotOffered=1)
            log(event="model_not_offered", user_id=uid, model=model, offered=list(settings.ui_models))
            return JSONResponse(status_code=403, content={
                "error": "model_not_offered", "model": model, "offered": list(settings.ui_models),
                "detail": "this deployment's chat offers only: {}".format(", ".join(settings.ui_models))})
        try:
            conv = await repo.get(uid, conv_id)
            if conv is None:
                return not_found()
            lock = lease_id()
            if not await repo.acquire_turn(uid, conv_id, lock, settings.conversation_turn_ttl_s):
                metrics.emit(ConversationLockConflicts=1)
                log(event="conversation_busy", user_id=uid, conversation_id=conv_id)
                return error(409, {"error": "conversation_busy",
                                   "detail": "another message in this conversation is still being answered"},
                             {"Retry-After": str(math.ceil(settings.conversation_turn_renew_s))})
        except DYNAMO_ERRORS as exc:
            return store_unavailable("acquire_turn", exc)

        async def renew_loop() -> None:
            while True:
                await asyncio.sleep(settings.conversation_turn_renew_s)
                try:
                    if not await repo.renew_turn(uid, conv_id, lock, settings.conversation_turn_ttl_s):
                        metrics.emit(ConversationTurnLockLost=1)
                        log(event="conversation_turn_lock_lost", user_id=uid, conversation_id=conv_id)
                        return
                except DYNAMO_ERRORS as exc:
                    log(event="conversation_turn_renew_failed", user_id=uid, conversation_id=conv_id,
                        error=type(exc).__name__)

        renewer = asyncio.create_task(renew_loop())
        done = False

        async def release() -> None:
            nonlocal done
            if done:
                return
            done = True
            renewer.cancel()
            try:
                await repo.release_turn(uid, conv_id, lock)
            except DYNAMO_ERRORS as exc:
                # The lock expires by itself within conversation_turn_ttl_s.
                log(event="conversation_turn_release_failed", user_id=uid, conversation_id=conv_id,
                    error=type(exc).__name__)

        try:
            # Phase 6: the pool first; its context size sets the history budget.
            try:
                route = pipeline.route(model)
            except PoolUnavailable as exc:
                with anyio.CancelScope(shield=True):
                    await release()
                return pipeline.pool_unavailable(identity, exc)
            pool = route.served
            t0 = time.perf_counter()
            stored = await repo.messages(conv_id)
            load_ms = (time.perf_counter() - t0) * 1000
            new_msg = {"role": "user", "content": body.content}
            new_tokens = await count_message(new_msg, pool)
            answer_tokens = min(body.max_tokens, settings.max_output_tokens)
            # gpu_fallback=cpu may move a smart turn to fast after this point
            # (smart full or failing): the history must fit either pool.
            ctx_per_slot = route.pool.spec.ctx_per_slot
            if pipeline.pools.can_fall_back(route):
                ctx_per_slot = min(ctx_per_slot, pipeline.pools["fast"].spec.ctx_per_slot)
            # The input cap in force (conformance F4) and what one slot leaves
            # after the system prompt and THIS answer (may be under max_output_tokens).
            budget = history_budget(pipeline.input_limit(route), ctx_per_slot,
                                    await pipeline.system_prompt_tokens(pool), answer_tokens)
            history = build_history(stored, new_msg, new_tokens, budget)
            if history is None:
                with anyio.CancelScope(shield=True):
                    await release()
                return pipeline.input_too_long(
                    identity, TokenCount(estimate_tokens([new_msg]), new_tokens, "tokenize", new_tokens),
                    "conversation", budget)
            if history.dropped:
                metrics.emit(HistoryTrimmedMessages=history.dropped)
            user_msg_id, answer_id = new_ulid(), new_ulid()

            async def on_finish(result: TurnResult) -> None:
                try:
                    if not result.admitted:
                        return
                    if not result.text and result.truncated_reason in ("upstream_error", "client_disconnect"):
                        return  # nothing was generated: the client retries the same message
                    now = time.time()
                    turn = [Message(user_msg_id, "user", body.content, new_tokens, now)]
                    if result.text:
                        tokens = (estimate_tokens([{"content": result.text}]) if result.blocked
                                  else result.output_tokens + TEMPLATE_TOKENS_PER_MESSAGE)
                        turn.append(Message(answer_id, "assistant", result.text, tokens, now,
                                            truncated=result.truncated, truncated_reason=result.truncated_reason,
                                            blocked=result.blocked, model=result.model,
                                            fallback_reason=result.fallback_reason))
                    t1 = time.perf_counter()
                    saved = await repo.append_turn(uid, conv_id, turn)
                    metrics.emit(ConversationTurns=1)
                    log(event="conversation_turn", user_id=uid, conversation_id=conv_id, saved=saved,
                        message_id=answer_id, history_messages=history.used, history_dropped=history.dropped,
                        history_tokens=history.tokens, budget=budget, truncated_reason=result.truncated_reason,
                        blocked=result.blocked, load_ms=round(load_ms, 1),
                        save_ms=round((time.perf_counter() - t1) * 1000, 1))
                except DYNAMO_ERRORS as exc:
                    metrics.emit(ConversationStoreErrors=1)
                    log(event="conversation_save_failed", user_id=uid, conversation_id=conv_id,
                        error=type(exc).__name__)
                finally:
                    await release()

            async def on_admitted() -> None:
                """Auto-title once the first message is admitted (a 429 or 400
                leaves it untitled). Conditional on an empty title, so a rename
                always wins; a store error here never fails the turn."""
                title = "" if conv.title else auto_title(body.content, settings.conversation_title_words)
                if not title:
                    return
                try:
                    if await repo.set_title_if_untitled(uid, conv_id, title):
                        metrics.emit(ConversationAutoTitled=1)
                        log(event="conversation_auto_titled", user_id=uid, conversation_id=conv_id,
                            title_chars=len(title))
                except DYNAMO_ERRORS as exc:
                    log(event="conversation_auto_title_failed", user_id=uid, conversation_id=conv_id,
                        error=type(exc).__name__)

            hooks = TurnHooks(on_admitted=on_admitted, on_finish=on_finish, report_truncation=True, extra={
                "conversation_id": conv_id, "message_id": answer_id,
                "history_messages": history.used, "history_trimmed": history.dropped})
            return await pipeline.run(identity, history.messages, body.max_tokens, body.stream, request, hooks,
                                      safety_messages=[new_msg], model=model, route=route)
        except DYNAMO_ERRORS as exc:
            with anyio.CancelScope(shield=True):
                await release()
            return store_unavailable("turn", exc)
        except BaseException:
            with anyio.CancelScope(shield=True):
                await release()
            raise
