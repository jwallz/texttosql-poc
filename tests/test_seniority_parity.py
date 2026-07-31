"""Guard against drift between the three places seniority is defined:

    1. TITLE_TEMPLATES        -- the seniority a title was generated under
    2. python_derive_seniority -- the Python mirror used by the offline harness
    3. derive_seniority()      -- the SQL function the generated column uses

(1) vs (2) is checked here with no database. (2) vs (3) is checked by
tests/test_sql_parity.py, which needs a live Postgres connection.

If this test fails, a title template has been added whose wording the rules
classify differently from the bucket it was filed under. Fix the template or
fix the rule -- do not paper over it in the loader, or the agent's enum filters
will quietly disagree with the titles users see in their results.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.vocabulary import TITLE_TEMPLATES, python_derive_seniority  # noqa: E402


def collect_mismatches() -> list[tuple[str, str, str]]:
    bad = []
    for function, by_level in TITLE_TEMPLATES.items():
        for intended, titles in by_level.items():
            for title in titles:
                derived = python_derive_seniority(title)
                if derived != intended:
                    bad.append((f"{function} / {title}", intended, derived))
    return bad


def test_every_template_title_derives_to_its_bucket() -> None:
    mismatches = collect_mismatches()
    assert not mismatches, "\n".join(
        f"  {where}: filed as {intended!r} but derives to {derived!r}"
        for where, intended, derived in mismatches
    )


if __name__ == "__main__":
    rows = collect_mismatches()
    if rows:
        print(f"{len(rows)} mismatch(es):")
        for where, intended, derived in rows:
            print(f"  {where:<60} filed={intended:<24} derived={derived}")
        raise SystemExit(1)
    total = sum(len(t) for f in TITLE_TEMPLATES.values() for t in f.values())
    print(f"OK - all {total} title templates derive to their filed seniority.")
