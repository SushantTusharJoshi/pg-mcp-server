"""Start the server in HTTP mode for the load harness, optionally with another pool size.

The pool size is fixed at 5 in server.get_pool(). LOAD_POOL_MAX overrides it
here (harness only) so the harness can compare pool sizes without a code change.
"""

from __future__ import annotations

import os

import asyncpg

pool_max = int(os.getenv("LOAD_POOL_MAX") or 0)
if pool_max:
    _create_pool = asyncpg.create_pool

    def _sized_pool(*args, **kwargs):
        kwargs["max_size"] = pool_max
        kwargs["min_size"] = min(kwargs.get("min_size", 1), pool_max)
        return _create_pool(*args, **kwargs)

    asyncpg.create_pool = _sized_pool

from pg_mcp.server import main  # noqa: E402

if __name__ == "__main__":
    main()
