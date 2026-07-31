#!/usr/bin/env python3
"""Exercise the whole query path with no Postgres and no API key.

Builds an in-memory SQLite mirror of the generated CSV -- applying the Python
mirrors of the two derivation functions -- then, for every gold filter in
evals/cases.yaml:

    1. compiles it in qmark style and actually runs it, so a broken filter or a
       typo'd enum value fails here rather than during a live eval run;
    2. compiles it again in pyformat style and parses the result as PostgreSQL
       with sqlglot, so dialect errors surface without a database.

This is the check to run after editing app/filters.py or evals/cases.yaml.
It costs nothing and catches the boring class of bug that otherwise shows up
as a mysterious eval failure you blame on the model.

    python scripts/verify_offline.py
"""

from __future__ import annotations

import csv
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sqlglot  # noqa: E402
import yaml  # noqa: E402

from app.filters import ContactFilter, build_where, compile_count, compile_select  # noqa: E402
from app.vocabulary import python_derive_seniority, python_derive_size_band  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CSV_PATH = ROOT / "data" / "contacts.csv"
CASES_PATH = ROOT / "evals" / "cases.yaml"

COLUMNS = [
    "contact_id", "first_name", "last_name", "email", "phone", "job_title",
    "job_function", "seniority_level", "company_name", "company_address",
    "city", "state", "country", "postal_code", "industry", "employee_count",
    "company_size_band", "last_verified_at",
]


def build_sqlite() -> sqlite3.Connection:
    # check_same_thread=False because scripts/serve_offline.py shares this
    # connection across uvicorn's threadpool. Safe here only because every
    # caller holds a lock and the database is read-only after loading.
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE contacts (
            contact_id INTEGER PRIMARY KEY,
            first_name TEXT, last_name TEXT, email TEXT, phone TEXT,
            job_title TEXT, job_function TEXT, seniority_level TEXT,
            company_name TEXT, company_address TEXT, city TEXT, state TEXT,
            country TEXT, postal_code TEXT, industry TEXT,
            employee_count INTEGER, company_size_band TEXT, last_verified_at TEXT
        )
        """
    )

    with CSV_PATH.open(newline="", encoding="utf-8") as fh:
        rows = []
        for i, r in enumerate(csv.DictReader(fh), start=1):
            headcount = int(r["employee_count"])
            rows.append(
                (
                    i, r["first_name"], r["last_name"], r["email"], r["phone"],
                    r["job_title"], r["job_function"],
                    python_derive_seniority(r["job_title"]),
                    r["company_name"], r["company_address"], r["city"], r["state"],
                    r["country"], r["postal_code"], r["industry"], headcount,
                    python_derive_size_band(headcount), r["last_verified_at"],
                )
            )
    conn.executemany(
        f"INSERT INTO contacts ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})",
        rows,
    )
    conn.commit()
    return conn


def main() -> None:
    if not CSV_PATH.exists():
        raise SystemExit(f"{CSV_PATH} not found - run scripts/generate_data.py first")

    conn = build_sqlite()
    total = conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
    print(f"sqlite mirror: {total:,} contacts\n")

    cases = yaml.safe_load(CASES_PATH.read_text(encoding="utf-8"))
    failures = 0
    empties: list[str] = []

    print(f"{'case':<34} {'rows':>7}  {'sample':<7} status")
    print("-" * 78)

    for case in cases:
        gold = case.get("gold")
        if gold is None:
            print(f"{case['id']:<34} {'-':>7}  {'-':<7} no gold filter (narrative case)")
            continue

        try:
            flt = ContactFilter(**gold)
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"{case['id']:<34} {'-':>7}  {'-':<7} INVALID FILTER: {exc}")
            continue

        # 1. run it for real against sqlite
        where, params = build_where(flt, style="qmark")
        try:
            n = conn.execute(f"SELECT COUNT(*) FROM contacts WHERE {where}", params).fetchone()[0]
            sample = conn.execute(
                f"SELECT job_title FROM contacts WHERE {where} LIMIT 1", params
            ).fetchone()
        except sqlite3.Error as exc:
            failures += 1
            print(f"{case['id']:<34} {'-':>7}  {'-':<7} SQLITE ERROR: {exc}")
            continue

        # 2. confirm the Postgres rendering parses
        pg = compile_count(flt)
        try:
            sqlglot.parse_one(pg.sql, dialect="postgres")
            compile_select(flt, limit=10)
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"{case['id']:<34} {n:>7,}  {'-':<7} PG PARSE ERROR: {exc}")
            continue

        expect_zero = case.get("expect_zero", False)
        if n == 0 and not expect_zero:
            empties.append(case["id"])
            status = "ZERO MATCHES - case is unusable"
        elif n > 0 and expect_zero:
            status = "ok (note: expected zero, got rows)"
        else:
            status = "ok"

        title = (sample["job_title"][:6] if sample else "-")
        print(f"{case['id']:<34} {n:>7,}  {title:<7} {status}")

    print("-" * 78)
    print(f"\ncases checked: {len(cases)}")
    if empties:
        print(f"\n{len(empties)} gold filter(s) match zero rows and cannot discriminate:")
        for cid in empties:
            print(f"  - {cid}")
        print("Either loosen the filter or generate more data.")

    if failures:
        print(f"\n{failures} hard failure(s).")
        raise SystemExit(1)
    print("\nOK - every gold filter compiles, runs, and parses as PostgreSQL.")


if __name__ == "__main__":
    main()
