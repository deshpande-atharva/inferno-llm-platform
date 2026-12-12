"""Hook: per-user rate limiting. Allows everything until Phase 3b (Redis token buckets)."""

from fastapi.responses import JSONResponse

from app.schemas import ChatRequest


class RateLimiter:
    async def check(self, req: ChatRequest) -> JSONResponse | None:
        """Return None to allow the request, or a response to send instead."""
        raise NotImplementedError


class NoopRateLimiter(RateLimiter):
    async def check(self, req: ChatRequest) -> JSONResponse | None:
        return None
