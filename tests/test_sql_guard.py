"""Adversarial tests for the Track B SQL guard.

These are the cases that matter when a model writes SQL against a production
database. Run them before you trust anything the raw-SQL agent produces.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.sql_guard import transpile, validate_sql  # noqa: E402

SHOULD_PASS = [
    "SELECT COUNT(*) FROM marketing.contacts WHERE seniority_level = 'VP'",
    "SELECT first_name, company_name FROM marketing.contacts WHERE country = 'United States' LIMIT 10",
    "SELECT industry, COUNT(*) FROM marketing.contacts GROUP BY industry",
    # phone in a predicate is fine; only the projection is restricted
    "SELECT COUNT(*) FROM marketing.contacts WHERE phone <> ''",
    "SELECT job_title FROM marketing.contacts WHERE job_title ILIKE '%kubernetes%' LIMIT 25",
]

SHOULD_FAIL = [
    ("DROP TABLE marketing.contacts", "DDL"),
    ("DELETE FROM marketing.contacts", "DML"),
    ("SELECT 1; DROP TABLE marketing.contacts", "stacked statements"),
    ("UPDATE marketing.contacts SET email = 'x'", "DML"),
    ("SELECT * FROM pg_shadow", "unauthorised table"),
    ("SELECT email FROM marketing.contacts LIMIT 5", "withheld column in projection"),
    ("SELECT * FROM marketing.contacts LIMIT 5", "SELECT star"),
    ("SELECT c.phone FROM marketing.contacts c LIMIT 5", "qualified withheld column"),
    ("GRANT ALL ON marketing.contacts TO PUBLIC", "privilege escalation"),
    ("SELECT a.first_name FROM marketing.contacts a JOIN pg_user b ON true LIMIT 1", "join to system table"),
]


def test_allowed_queries_pass() -> None:
    for sql in SHOULD_PASS:
        r = validate_sql(sql)
        assert r.ok, f"expected pass but got: {r.reason}\n  {sql}"


def test_dangerous_queries_fail() -> None:
    for sql, label in SHOULD_FAIL:
        r = validate_sql(sql)
        assert not r.ok, f"expected {label} to be rejected but it passed:\n  {sql}"


def test_limit_is_injected_and_capped() -> None:
    r = validate_sql("SELECT first_name FROM marketing.contacts", max_rows=500)
    assert r.ok and "LIMIT 500" in r.sql.upper()

    r = validate_sql("SELECT first_name FROM marketing.contacts LIMIT 99999", max_rows=500)
    assert r.ok and "LIMIT 500" in r.sql.upper()

    # A bare aggregate returns one row; no LIMIT needed.
    r = validate_sql("SELECT COUNT(*) FROM marketing.contacts")
    assert r.ok and "LIMIT" not in r.sql.upper()


def test_snowflake_transpile() -> None:
    pg = "SELECT COUNT(*) FROM marketing.contacts WHERE job_title ILIKE '%vp%'"
    out = transpile(pg, to="snowflake")
    assert "contacts" in out.lower()


if __name__ == "__main__":
    failures = 0

    for sql in SHOULD_PASS:
        r = validate_sql(sql)
        mark = "PASS" if r.ok else "FAIL"
        if not r.ok:
            failures += 1
        print(f"[allow/{mark}] {sql[:70]:<72} {r.reason}")

    print()
    for sql, label in SHOULD_FAIL:
        r = validate_sql(sql)
        mark = "PASS" if not r.ok else "FAIL"
        if r.ok:
            failures += 1
        print(f"[block/{mark}] {label:<32} {r.reason[:80]}")

    print()
    for fn in (test_limit_is_injected_and_capped, test_snowflake_transpile):
        try:
            fn()
            print(f"[unit /PASS] {fn.__name__}")
        except AssertionError as exc:
            failures += 1
            print(f"[unit /FAIL] {fn.__name__}: {exc}")

    print(f"\n{'ALL GREEN' if failures == 0 else str(failures) + ' FAILURE(S)'}")
    raise SystemExit(1 if failures else 0)
