"""Database access.

The tool server is a long-lived uvicorn process on Render, so this uses a real
connection pool. FastAPI runs synchronous endpoint functions in a threadpool,
which means several requests can be in flight at once -- a single shared
connection behind a mutex would quietly serialise every query in the service.

One thing carries over from the serverless design and is worth keeping:
connections are checked for liveness before use. Neon scales its compute to
zero when idle and closes connections on the way down, so a pooled connection
that has been sitting unused since yesterday is very likely dead. Without the
check, the first request after an idle period fails with a confusing
"server closed the connection unexpectedly" and the next one succeeds --
an intermittent error that is genuinely unpleasant to diagnose from logs.

statement_timeout is set with SET LOCAL inside each transaction rather than at
the role level, because Neon's pooled endpoint runs PgBouncer in transaction
mode where server connections are shared and role-level settings are not
dependable.
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg2
import psycopg2.extras
from psycopg2 import pool as pgpool

from app.config import settings

log = logging.getLogger("db")

_pool: pgpool.ThreadedConnectionPool | None = None
_pool_lock = threading.Lock()

POOL_MIN = int(os.getenv("DB_POOL_MIN", "1"))
POOL_MAX = int(os.getenv("DB_POOL_MAX", "5"))


def get_pool() -> pgpool.ThreadedConnectionPool:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = pgpool.ThreadedConnectionPool(
                    POOL_MIN,
                    POOL_MAX,
                    dsn=settings.require_pooled(),
                    sslmode="require",
                    connect_timeout=10,
                    application_name="texttosql-tools",
                )
                log.info("connection pool created (min=%s max=%s)", POOL_MIN, POOL_MAX)
    return _pool


def _usable(conn: psycopg2.extensions.connection) -> bool:
    if conn.closed:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
        conn.rollback()
        return True
    except psycopg2.Error:
        return False


@contextmanager
def borrow() -> Iterator[psycopg2.extensions.connection]:
    """Check out a live, read-only connection and return it to the pool after."""
    p = get_pool()
    conn = p.getconn()

    if not _usable(conn):
        # Discard rather than return it: putconn(close=True) removes the dead
        # socket from the pool instead of handing it to the next caller.
        p.putconn(conn, close=True)
        conn = p.getconn()

    try:
        conn.set_session(readonly=True, autocommit=False)
        yield conn
    finally:
        try:
            conn.rollback()
        except psycopg2.Error:
            pass
        p.putconn(conn)


@contextmanager
def direct_conn() -> Iterator[psycopg2.extensions.connection]:
    """Unpooled, writable connection for DDL and COPY. Deliberately outside the
    pool: it uses the owner role and the direct endpoint, neither of which the
    runtime path should ever touch."""
    conn = psycopg2.connect(settings.require_direct(), sslmode="require", connect_timeout=15)
    try:
        yield conn
    finally:
        conn.close()


def run_readonly(sql: str, params: list[Any] | None = None) -> list[dict]:
    """Execute a SELECT and return rows as dicts."""
    with borrow() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(f"SET LOCAL statement_timeout = {int(settings.statement_timeout_ms)}")
            cur.execute(sql, params or [])
            return [dict(r) for r in cur.fetchall()]


def scalar(sql: str, params: list[Any] | None = None) -> Any:
    rows = run_readonly(sql, params)
    if not rows:
        return None
    return next(iter(rows[0].values()))


def healthcheck() -> dict:
    """Deep check: proves the database is actually reachable. Used by the n8n
    keep-warm cron and for diagnostics -- NOT by Render's health checker, which
    must not restart the web service because Neon is having a bad day."""
    import time

    started = time.perf_counter()
    try:
        n = scalar("SELECT COUNT(*) FROM marketing.contacts")
        return {
            "ok": True,
            "contacts": n,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def close_pool() -> None:
    """Called on shutdown so Render's rolling deploys hand connections back to
    Neon instead of leaving them to time out."""
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.closeall()
            _pool = None
