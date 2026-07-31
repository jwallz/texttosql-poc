"""Confirm the SQL derivation functions agree with their Python mirrors.

Requires a live connection (it calls derive_seniority() and derive_size_band()
in the database), so run it once after loading data on EC2:

    python tests/test_sql_parity.py

If this fails, db/01_schema.sql and app/vocabulary.py have drifted. The offline
harness in scripts/verify_offline.py uses the Python versions, so drift here
means your eval results are measured against a different dataset from the one
the agent actually queries -- a genuinely confusing failure to debug later.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import run_readonly  # noqa: E402
from app.vocabulary import (  # noqa: E402
    SIZE_BAND_RANGES,
    TITLE_TEMPLATES,
    python_derive_seniority,
    python_derive_size_band,
)


def check_seniority() -> list[str]:
    titles = sorted({t for f in TITLE_TEMPLATES.values() for lst in f.values() for t in lst})
    placeholders = ", ".join(["(%s)"] * len(titles))
    rows = run_readonly(
        f"SELECT t AS title, marketing.derive_seniority(t) AS sql_result "
        f"FROM (VALUES {placeholders}) AS v(t)",
        titles,
    )
    bad = []
    for row in rows:
        expected = python_derive_seniority(row["title"])
        if row["sql_result"] != expected:
            bad.append(f"  {row['title']!r}: sql={row['sql_result']!r} python={expected!r}")
    return bad


def check_size_bands() -> list[str]:
    probes: list[int] = []
    for lo, hi in SIZE_BAND_RANGES.values():
        probes.extend([lo, hi, max(lo, (lo + hi) // 2)])
    probes = sorted(set(probes))

    placeholders = ", ".join(["(%s)"] * len(probes))
    rows = run_readonly(
        f"SELECT n, marketing.derive_size_band(n) AS sql_result "
        f"FROM (VALUES {placeholders}) AS v(n)",
        probes,
    )
    bad = []
    for row in rows:
        expected = python_derive_size_band(int(row["n"]))
        if row["sql_result"] != expected:
            bad.append(f"  headcount {row['n']}: sql={row['sql_result']!r} python={expected!r}")
    return bad


def check_generated_columns_are_consistent() -> list[str]:
    """Spot-check live rows rather than synthetic inputs, in case the loader
    ever manages to write a value the functions would not produce."""
    rows = run_readonly(
        "SELECT job_title, seniority_level, employee_count, company_size_band "
        "FROM marketing.contacts ORDER BY random() LIMIT 500"
    )
    bad = []
    for r in rows:
        if r["seniority_level"] != python_derive_seniority(r["job_title"]):
            bad.append(f"  {r['job_title']!r} stored={r['seniority_level']!r}")
        if r["company_size_band"] != python_derive_size_band(r["employee_count"]):
            bad.append(f"  headcount {r['employee_count']} stored={r['company_size_band']!r}")
    return bad


def test_parity() -> None:
    problems = check_seniority() + check_size_bands() + check_generated_columns_are_consistent()
    assert not problems, "SQL/Python drift:\n" + "\n".join(problems)


if __name__ == "__main__":
    checks = [
        ("seniority function", check_seniority),
        ("size band function", check_size_bands),
        ("stored generated columns", check_generated_columns_are_consistent),
    ]
    failed = 0
    for label, fn in checks:
        try:
            problems = fn()
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] {label}: {exc}")
            failed += 1
            continue
        if problems:
            failed += 1
            print(f"[FAIL] {label} ({len(problems)} mismatches)")
            for line in problems[:15]:
                print(line)
        else:
            print(f"[PASS] {label}")

    raise SystemExit(1 if failed else 0)
