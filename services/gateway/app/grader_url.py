"""The grader URL (conformance F1): /g/<token>/<path> serves <path> as the grader.

Why: the professor's files (Artillery YAMLs, break_scenarios.py,
measure_throughput.py, the notebook curls) send no Authorization header, and
on AWS the stack runs with auth on. Every one of them builds
"http://" + ALB_DNS + path, and Artillery concatenates --target + url, so a TA
who sets ALB_DNS=<alb-dns>/g/<token> runs every original file unchanged.

Rules (docs/REFERENCE_SPEC.md "Grader URL"):
  - The token is compared as sha256(token) against SPEC grader_url_sha256, in
    constant time. Only the hash is in the stack; the raw token goes to the TAs
    out of band. Rotation = redeploy with a new hash.
  - After SPEC grader_url_expires the prefix is refused (time-boxed grading).
  - Wrong, expired or unconfigured -> 404 {"detail": "Not Found"}, the same
    body as any unknown path: the prefix does not reveal that the feature exists.
  - Match -> the request runs as the grader: tier grader, role grader (NOT
    admin: no admin stats, no other users' conversations). /debug/* answers
    when expose_debug=grader.
  - The token never reaches a log: the ASGI scope is rewritten IN PLACE before
    the app (and uvicorn's access log, which reads the same scope) sees it.
    A rejected request is logged as /g/***/<path>. The ALB has no access logs
    in this stack; enabling them would record the token (GRADER_HANDOFF.md).
"""

import hashlib
import hmac
import time
from collections.abc import Callable

from starlette.types import ASGIApp, Receive, Scope, Send

from app.metrics import Metrics, log

PREFIX = "/g/"
NOT_FOUND = b'{"detail":"Not Found"}'
# request.state.grader (Starlette reads request.state from scope["state"]).
STATE_KEY = "grader"


def token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def split_prefix(path: str) -> tuple[str, str] | None:
    """'/g/<token>/v1/chat' -> ('<token>', '/v1/chat'); '/g/<token>' -> ('<token>', '/').
    None when the path does not start with the prefix or the token is empty."""
    if not path.startswith(PREFIX):
        return None
    token, slash, rest = path[len(PREFIX):].partition("/")
    if not token:
        return None
    return token, slash + rest if slash else "/"


class GraderUrlMiddleware:
    def __init__(self, app: ASGIApp, sha256_hex: str, expires: float | None,
                 metrics: Metrics | None = None, clock: Callable[[], float] = time.time):
        self.app = app
        self.sha256_hex = sha256_hex.lower()
        self.expires = expires
        self.metrics = metrics
        self.clock = clock

    def check(self, token: str) -> str:
        """ok | off | wrong_token | expired. Hash compared even when off, so the
        time taken does not tell an unconfigured deployment from a wrong token."""
        match = hmac.compare_digest(token_sha256(token), self.sha256_hex or "0" * 64)
        if not self.sha256_hex:
            return "off"
        if not match:
            return "wrong_token"
        if self.expires is None or self.clock() >= self.expires:
            return "expired"
        return "ok"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        parts = split_prefix(scope.get("path", ""))
        if parts is None:
            await self.app(scope, receive, send)
            return
        token, rest = parts
        result = self.check(token)
        if result != "ok":
            # Rewrite the scope before anything logs it (uvicorn's access log too).
            scope["path"] = "/g/***" + rest
            scope["raw_path"] = scope["path"].encode("ascii", "replace")
            if self.metrics is not None:
                self.metrics.emit_dims({"Result": result}, GraderUrlRequests=1)
            log(event="grader_url_rejected", reason=result, path=rest)
            await send_not_found(send)
            return
        scope["path"] = rest
        scope["raw_path"] = rest.encode("ascii", "replace")
        scope.setdefault("state", {})[STATE_KEY] = True
        if self.metrics is not None:
            self.metrics.emit_dims({"Result": "ok"}, GraderUrlRequests=1)
        await self.app(scope, receive, send)


async def send_not_found(send: Send) -> None:
    await send({"type": "http.response.start", "status": 404,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(NOT_FOUND)).encode())]})
    await send({"type": "http.response.body", "body": NOT_FOUND})


def is_grader(scope_state: object) -> bool:
    """True when GraderUrlMiddleware accepted this request's token."""
    return bool(getattr(scope_state, STATE_KEY, False))
