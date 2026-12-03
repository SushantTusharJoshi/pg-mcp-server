"""In-process rate limits for the HTTP transport: one token bucket per key.

Keys are bearer token IDs for authenticated requests and client IP addresses
for requests without a valid token. The buckets live in this process's
memory, so the limit holds for one server process only: several processes or
hosts behind a load balancer each allow the full rate, and a restart resets
every bucket. No network service is involved.
"""

from __future__ import annotations

import math
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field

# Upper bound on tracked keys; the least recently seen key is dropped first,
# so a flood from many addresses cannot grow memory without bound
MAX_KEYS = 10_000
# 429s are written as counts: at most one audit record per key in this many seconds while it stays
# over the limit. Counts not yet written are flushed on the key's next allowed request, by a sweep of
# all keys at most once per interval, when a key is evicted, and at shutdown (drain), so none are lost
# while the process runs.
RECORD_INTERVAL_S = 60.0


@dataclass
class _Bucket:
    tokens: float
    updated: float
    rejected: int = 0  # 429s not yet in an audit record
    recorded: float = field(default=-math.inf)  # when the last audit record for this key was written


@dataclass(frozen=True)
class Decision:
    retry_after: int  # 0 when allowed, else whole seconds until one request fits again (at least 1)
    # audit records to write now, whether or not this request is allowed: (key, 429s covered)
    flush: tuple[tuple[str, int], ...] = ()


class RateLimiter:
    """`per_minute` requests per key, refilled continuously, with bursts up to `per_minute`."""

    def __init__(self, per_minute: int, clock: Callable[[], float] = time.monotonic, max_keys: int = MAX_KEYS):
        if per_minute < 1:
            raise ValueError("per_minute must be at least 1")
        self.per_minute = per_minute
        self._rate = per_minute / 60.0
        self._clock = clock
        self._max_keys = max_keys
        self._buckets: OrderedDict[str, _Bucket] = OrderedDict()
        self._swept = self._clock()

    @staticmethod
    def _take(key: str, bucket: _Bucket, now: float, out: list[tuple[str, int]]) -> None:
        """Move the bucket's unwritten 429 count into `out`."""
        if bucket.rejected:
            out.append((key, bucket.rejected))
            bucket.rejected, bucket.recorded = 0, now

    def check(self, key: str) -> Decision:
        """Take one request from the key's bucket. Runs without awaiting, so one event loop needs no lock."""
        now = self._clock()
        flush: list[tuple[str, int]] = []
        bucket = self._buckets.pop(key, None) or _Bucket(tokens=float(self.per_minute), updated=now)
        bucket.tokens = min(float(self.per_minute), bucket.tokens + (now - bucket.updated) * self._rate)
        bucket.updated = now
        self._buckets[key] = bucket  # most recently seen goes last
        if len(self._buckets) > self._max_keys:
            old_key, old = self._buckets.popitem(last=False)
            self._take(old_key, old, now, flush)

        if bucket.tokens >= 1:
            bucket.tokens -= 1
            retry_after = 0
            # back under the limit: write what was counted while it was over
            self._take(key, bucket, now, flush)
        else:
            retry_after = max(1, math.ceil((1 - bucket.tokens) / self._rate))
            bucket.rejected += 1
            if now - bucket.recorded >= RECORD_INTERVAL_S:
                self._take(key, bucket, now, flush)

        # at most once per interval: write counts of keys that went quiet while over the limit
        if now - self._swept >= RECORD_INTERVAL_S:
            self._swept = now
            for other, b in self._buckets.items():
                if now - b.recorded >= RECORD_INTERVAL_S:
                    self._take(other, b, now, flush)
        return Decision(retry_after, tuple(flush))

    def drain(self) -> list[tuple[str, int]]:
        """Every unwritten 429 count (at shutdown)."""
        now = self._clock()
        out: list[tuple[str, int]] = []
        for key, bucket in self._buckets.items():
            self._take(key, bucket, now, out)
        return out

    def __len__(self) -> int:
        return len(self._buckets)


@dataclass(frozen=True)
class RateLimits:
    """What BearerAuthMiddleware checks: one limiter per token ID, one per client address
    for requests without a valid token, and where 429 records go."""

    per_token: RateLimiter
    per_client: RateLimiter
    audit: Callable[[dict], None]
