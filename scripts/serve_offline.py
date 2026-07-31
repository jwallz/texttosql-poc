#!/usr/bin/env python3
"""Run the tool server with no Neon, no Render and no AWS.

Loads data/contacts.csv into an in-memory SQLite mirror and redirects
app.db.run_readonly at it, so every endpoint behaves normally. Point
scripts/try_tools.py at this and you can watch the whole request/response cycle
before you have created a database account.

    python scripts/generate_data.py
    python scripts/serve_offline.py            # terminal 1
    python scripts/try_tools.py                # terminal 2

WHAT THIS IS NOT: a substitute for testing against Neon. SQLite is standing in
for Postgres, so the translation below rewrites a handful of Postgres-isms that
the filter compiler emits. It is faithful enough to exercise routing, auth,
validation and result shaping -- which is everything except the SQL dialect
itself. Run scripts/try_tools.py against the real thing before you trust it.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("TOOL_SERVER_TOKEN", "offline-dev-token")
os.environ.setdefault("NEON_DATABASE_URL", "postgresql://offline@localhost/none")

from scripts.verify_offline import build_sqlite  # noqa: E402

_conn: sqlite3.Connection | None = None
_lock = threading.Lock()


def _translate(sql: str) -> str:
    """Rewrite the Postgres the compiler emits into SQLite's dialect.

    Only four differences show up, because build_where() deliberately sticks to
    a narrow subset of SQL. That narrowness is what makes an offline mirror
    practical at all.
    """
    sql = sql.replace("marketing.contacts", "contacts")
    # SQLite's LIKE is already case-insensitive for ASCII.
    sql = re.sub(r"\bNOT ILIKE\b", "NOT LIKE", sql)
    sql = re.sub(r"\bILIKE\b", "LIKE", sql)
    # last_verified_at >= CURRENT_DATE - (%s * INTERVAL '1 day')
    sql = re.sub(
        r"CURRENT_DATE - \(%s \* INTERVAL '1 day'\)",
        "DATE('now', '-' || ? || ' days')",
        sql,
    )
    return sql.replace("%s", "?")


def run_readonly_sqlite(sql: str, params: list[Any] | None = None) -> list[dict]:
    with _lock:
        cur = _conn.execute(_translate(sql), params or [])
        return [dict(r) for r in cur.fetchall()]


def healthcheck_sqlite() -> dict:
    n = run_readonly_sqlite("SELECT COUNT(*) AS c FROM marketing.contacts")[0]["c"]
    return {"ok": True, "contacts": n, "latency_ms": 0.0, "backend": "sqlite-offline"}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()

    csv_path = Path(__file__).resolve().parents[1] / "data" / "contacts.csv"
    if not csv_path.exists():
        raise SystemExit("data/contacts.csv not found - run scripts/generate_data.py first")

    global _conn
    _conn = build_sqlite()
    _conn.row_factory = sqlite3.Row

    # Patch before importing the app, so the endpoints close over the SQLite
    # versions rather than the psycopg2 ones.
    import app.db as db

    db.run_readonly = run_readonly_sqlite
    db.healthcheck = healthcheck_sqlite
    db.close_pool = lambda: None

    import server.api as api

    api.run_readonly = run_readonly_sqlite
    api.healthcheck = healthcheck_sqlite

    import uvicorn

    n = healthcheck_sqlite()["contacts"]
    print(f"\noffline tool server: {n:,} contacts in SQLite")
    print(f"token: {os.environ['TOOL_SERVER_TOKEN']}")
    print(f"docs:  http://localhost:{args.port}/docs")
    print(f"\n  python scripts/try_tools.py --base http://localhost:{args.port} "
          f"--token {os.environ['TOOL_SERVER_TOKEN']}\n")

    uvicorn.run(api.app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
