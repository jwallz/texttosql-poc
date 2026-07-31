#!/usr/bin/env python3
"""Create the schema on Neon and bulk-load the generated CSV.

    python scripts/load_data.py --csv data/contacts.csv --recreate

Connects on NEON_DIRECT_DATABASE_URL -- the unpooled endpoint with the owner
role. Both halves matter: PgBouncer's transaction mode cannot carry the
session state COPY needs, and the runtime role deliberately has no write
privileges.

Uses COPY rather than row-by-row INSERT. seniority_level and
company_size_band are omitted from the column list on purpose -- they are
GENERATED columns and Postgres will reject any attempt to write them, which is
precisely the guarantee we want.
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import ROOT, settings  # noqa: E402
from app.db import direct_conn  # noqa: E402

LOAD_COLUMNS = [
    "first_name", "last_name", "email", "phone", "job_title", "job_function",
    "company_name", "company_address", "city", "state", "country",
    "postal_code", "industry", "employee_count", "last_verified_at",
]


def _database_name(conn) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT current_database()")
        return cur.fetchone()[0]


def apply_schema(conn) -> None:
    ddl = (ROOT / "db" / "01_schema.sql").read_text(encoding="utf-8")
    ddl = ddl.replace("CURRENT_CATALOG", f'"{_database_name(conn)}"')

    ro_password = os.getenv("PG_RO_PASSWORD", "")
    if not ro_password:
        raise SystemExit(
            "PG_RO_PASSWORD is not set. Choose a password for the read-only role "
            "and put it in .env - it also has to appear in NEON_DATABASE_URL."
        )
    ddl = ddl.replace("change_me_before_use", ro_password)

    with conn.cursor() as cur:
        cur.execute(ddl)
    conn.commit()
    print("schema applied")


def copy_csv(conn, csv_path: Path) -> int:
    buf = io.StringIO()
    writer = csv.writer(buf)
    count = 0
    with csv_path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            writer.writerow([row[c] if row[c] != "" else None for c in LOAD_COLUMNS])
            count += 1
    buf.seek(0)

    with conn.cursor() as cur:
        cur.copy_expert(
            f"COPY marketing.contacts ({', '.join(LOAD_COLUMNS)}) "
            f"FROM STDIN WITH (FORMAT csv, NULL '')",
            buf,
        )
        cur.execute("ANALYZE marketing.contacts")
    conn.commit()
    return count


def summarise(conn) -> None:
    with conn.cursor() as cur:
        for dim in ("seniority_level", "company_size_band"):
            cur.execute(
                f"SELECT {dim}, COUNT(*) FROM marketing.contacts "
                f"GROUP BY {dim} ORDER BY 2 DESC"
            )
            print(f"\n{dim}:")
            for value, n in cur.fetchall():
                print(f"  {value:<24} {n:>6,}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default="data/contacts.csv")
    ap.add_argument("--recreate", action="store_true", help="Apply db/01_schema.sql first (drops contacts).")
    args = ap.parse_args()

    csv_path = Path(args.csv)
    if not csv_path.exists():
        raise SystemExit(f"{csv_path} not found - run scripts/generate_data.py first")

    with direct_conn() as conn:
        if args.recreate:
            apply_schema(conn)
        n = copy_csv(conn, csv_path)
        print(f"loaded {n:,} rows")
        summarise(conn)


if __name__ == "__main__":
    main()
