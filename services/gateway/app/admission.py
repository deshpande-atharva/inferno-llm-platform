"""Global admission control (Phase 3a).

The gateway admits at most `limit` requests at once, where
limit = inference_slots x inference_count + admission_queue_buffer.
Anything over the limit gets an immediate 429 instead of joining an invisible
queue inside llama-server (Break Scenario A: requests did not get slower, they
waited longer to start, until the ALB returned 504 at 60 s).

The counter sits behind an interface: in-memory per gateway task now (correct
with gateway_count=1), Redis leases with expiry in Phase 3b.
"""

import itertools
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class Lease:
    lease_id: str
    released: bool = field(default=False)


class AdmissionCounter(ABC):
    """try_acquire() returns a Lease or None (over the limit). release() is
    idempotent, so every exit path can call it from a finally block."""

    limit: int

    @abstractmethod
    async def try_acquire(self) -> Lease | None: ...

    @abstractmethod
    async def release(self, lease: Lease) -> None: ...

    @abstractmethod
    async def in_flight(self) -> int: ...


class InMemoryAdmissionCounter(AdmissionCounter):
    """Single-process counter. One uvicorn worker per task (course convention)
    and a single event loop, so no lock is needed: there is no await between
    the check and the increment."""

    def __init__(self, limit: int):
        if limit < 1:
            raise ValueError("admission limit must be >= 1, got {}".format(limit))
        self.limit = limit
        self._active: set[str] = set()
        self._ids = itertools.count(1)

    async def try_acquire(self) -> Lease | None:
        if len(self._active) >= self.limit:
            return None
        lease = Lease("local-{}".format(next(self._ids)))
        self._active.add(lease.lease_id)
        return lease

    async def release(self, lease: Lease) -> None:
        if lease.released:
            return
        lease.released = True
        self._active.discard(lease.lease_id)

    async def in_flight(self) -> int:
        return len(self._active)
