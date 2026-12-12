"""ULIDs: 26-character, time-sortable ids (48-bit milliseconds + 80 random
bits, Crockford base32). Used for conversation and message ids, so a
DynamoDB Query on the sort key returns them in creation order with no index.

Monotonic within one process: two ids made in the same millisecond still
sort in the order they were made (the random part is incremented), so a user
turn and the assistant turn saved right after it never swap places.
"""

import os
import threading
import time

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_RANDOM_BITS = 80


def _encode(value: int, length: int) -> str:
    out = []
    for _ in range(length):
        out.append(ALPHABET[value & 31])
        value >>= 5
    return "".join(reversed(out))


class UlidGenerator:
    def __init__(self, clock=time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._last_ms = -1
        self._last_rand = 0

    def new(self) -> str:
        with self._lock:
            ms = int(self._clock() * 1000)
            if ms <= self._last_ms:
                ms = self._last_ms
                rand = self._last_rand + 1
                if rand >= 1 << _RANDOM_BITS:  # pragma: no cover (2^80 ids in one ms)
                    ms, rand = ms + 1, int.from_bytes(os.urandom(10), "big")
            else:
                rand = int.from_bytes(os.urandom(10), "big")
            self._last_ms, self._last_rand = ms, rand
        return _encode(ms, 10) + _encode(rand, 16)


_default = UlidGenerator()


def new_ulid() -> str:
    return _default.new()


def is_ulid(value: str) -> bool:
    return len(value) == 26 and all(c in ALPHABET for c in value)
