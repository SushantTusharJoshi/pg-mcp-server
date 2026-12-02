"""A fake asyncpg pool that serves canned rows for every tool."""

from __future__ import annotations


class Txn:
    def __init__(self, conn=None):
        self.conn = conn

    async def __aenter__(self):
        if self.conn is not None:
            self.conn.events.append("BEGIN READ ONLY")
        return self

    async def __aexit__(self, *exc):
        if self.conn is not None:
            self.conn.events.append("END")
        return False


class Cursor:
    def __init__(self, rows):
        self._rows = iter(rows)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._rows)
        except StopIteration:
            raise StopAsyncIteration from None


class Conn:
    def __init__(self, rows=None, fetch_rows=None, error=None):
        self.rows = rows or []
        self.fetch_rows = fetch_rows or {}
        self.error = error
        self.calls: list[tuple[str, tuple]] = []
        # transaction boundaries, SET statements and statements, in order
        self.events: list[str] = []

    def transaction(self, readonly=False):
        assert readonly is True
        return Txn(self)

    async def execute(self, sql):
        self.events.append(sql)
        return None

    def cursor(self, sql, *args, prefetch=None):
        self.calls.append((sql, args))
        self.events.append("STATEMENT")
        if self.error:
            raise self.error
        return Cursor(self.rows)

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        self.events.append("STATEMENT")
        if self.error:
            raise self.error
        for key, rows in self.fetch_rows.items():
            if key in sql:
                return rows
        return []


class Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class Pool:
    def __init__(self, conn):
        self.conn = conn
        self.acquire_timeouts: list[float | None] = []

    def acquire(self, timeout=None):
        self.acquire_timeouts.append(timeout)
        return Acquire(self.conn)


def install(monkeypatch, server, conn):
    async def fake_get_pool():
        return Pool(conn)

    monkeypatch.setattr(server, "get_pool", fake_get_pool)
    return conn


BOOK = {
    "title": "Kindred",
    "author": "Octavia Butler",
    "genre": "Science Fiction",
    "published_year": 1979,
    "pages": 264,
    "price": "14.99",
    "rating": "4.6",
    "in_stock": True,
    "isbn": "978-0807083697",
}
