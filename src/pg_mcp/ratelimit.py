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
# At most one audit record per key in this many seconds; the record counts the 429s since the last one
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
    record: int  # when > 0, write one audit record covering this many 429s


ALLOWED = Decision(0, 0)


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

    def check(self, key: str) -> Decision:
        """Take one request from the key's bucket. Runs without awaiting, so one event loop needs no lock."""
        now = self._clock()
        bucket = self._buckets.pop(key, None) or _Bucket(tokens=float(self.per_minute), updated=now)
        bucket.tokens = min(float(self.per_minute), bucket.tokens + (now - bucket.updated) * self._rate)
        bucket.updated = now
        self._buckets[key] = bucket  # most recently seen goes last
        if len(self._buckets) > self._max_keys:
            self._buckets.popitem(last=False)

        if bucket.tokens >= 1:
            bucket.tokens -= 1
            return ALLOWED

        retry_after = max(1, math.ceil((1 - bucket.tokens) / self._rate))
        bucket.rejected += 1
        record = 0
        if now - bucket.recorded >= RECORD_INTERVAL_S:
            record, bucket.rejected, bucket.recorded = bucket.rejected, 0, now
        return Decision(retry_after, record)

    def __len__(self) -> int:
        return len(self._buckets)


@dataclass(frozen=True)
class RateLimits:
    """What BearerAuthMiddleware checks: one limiter per token ID, one per client address
    for requests without a valid token, and where 429 records go."""

    per_token: RateLimiter
    per_client: RateLimiter
    audit: Callable[[dict], None]
