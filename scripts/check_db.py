#!/usr/bin/env python3
"""Diagnose which layer is rejecting a database connection.

"password authentication failed" has several distinct causes on Neon and they
need different fixes. Rather than guessing, this tries each combination of
role and endpoint and reports which ones work:

    owner @ direct    baseline - proves the project and password are fine
    ro    @ direct    proves the role exists with the password you think
    ro    @ pooled    proves the pooler will accept that role
    ro    @ pooled, no channel binding

Reading across those four tells you exactly where the failure is.

    python scripts/check_db.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg2  # noqa: E402

from app.config import settings  # noqa: E402

GREEN, RED, DIM, BOLD, RESET = "\033[32m", "\033[31m", "\033[2m", "\033[1m", "\033[0m"


def unpool(url: str) -> str:
    return url.replace("-pooler.", ".", 1)


def strip_channel_binding(url: str) -> str:
    url = re.sub(r"[?&]channel_binding=\w+", "", url)
    return url


def redact(url: str) -> str:
    return re.sub(r"://([^:]+):[^@]+@", r"://\1:****@", url)


def password_in(url: str) -> str | None:
    m = re.search(r"://[^:]+:([^@]+)@", url or "")
    return m.group(1) if m else None


def fingerprint(value: str | None) -> str:
    """Enough to compare two secrets without printing either of them."""
    if not value:
        return "(empty)"
    import hashlib

    digest = hashlib.sha256(value.encode()).hexdigest()[:8]
    return f"len={len(value)} sha={digest}"


def check_consistency() -> bool:
    """The password lives in two places in .env and they have to agree.

    PG_RO_PASSWORD is what db/01_schema.sql gives the role; the password inside
    NEON_DATABASE_URL is what the app presents. Nothing keeps them in sync, and
    when they drift the error is 'password authentication failed' from a
    connection string that looks perfectly correct -- which sends you looking at
    hostnames and TLS settings instead of at the two strings.
    """
    from app.config import settings

    env_pw = settings_env_password()
    url_pw = password_in(settings.pooled_database_url)

    print(f"\n{BOLD}Credential consistency{RESET}")
    print(f"  PG_RO_PASSWORD           {fingerprint(env_pw)}")
    print(f"  password in NEON_DATABASE_URL  {fingerprint(url_pw)}")

    if env_pw and url_pw and env_pw == url_pw:
        print(f"  {GREEN}match{RESET}")
        return True

    print(f"  {RED}MISMATCH{RESET} - these must be identical")
    if env_pw and url_pw:
        if env_pw.strip() == url_pw.strip():
            print(f"  {DIM}(they differ only in surrounding whitespace){RESET}")
        elif env_pw.lower() == url_pw.lower():
            print(f"  {DIM}(they differ only in letter case){RESET}")
    return False


def settings_env_password() -> str:
    import os

    return os.getenv("PG_RO_PASSWORD", "")


def attempt(label: str, url: str) -> tuple[bool, str]:
    if not url:
        return False, "not configured"
    try:
        conn = psycopg2.connect(url, connect_timeout=15)
        with conn.cursor() as cur:
            cur.execute("SELECT current_user, current_database()")
            user, db = cur.fetchone()
        conn.close()
        return True, f"connected as {user} to {db}"
    except psycopg2.OperationalError as exc:
        return False, str(exc).strip().splitlines()[0]
    except Exception as exc:  # noqa: BLE001
        return False, str(exc).strip().splitlines()[0]


def inspect_role() -> None:
    """Ask the owner connection what it actually knows about the role."""
    print(f"\n{BOLD}What the database says about texttosql_ro{RESET}")
    try:
        conn = psycopg2.connect(settings.require_direct(), connect_timeout=15)
    except Exception as exc:  # noqa: BLE001
        print(f"  {RED}cannot connect as owner:{RESET} {exc}")
        return

    with conn.cursor() as cur:
        cur.execute(
            "SELECT rolcanlogin, rolvaliduntil, "
            "       (SELECT COUNT(*) FROM pg_auth_members m "
            "         WHERE m.member = r.oid) AS memberships "
            "FROM pg_roles r WHERE rolname = 'texttosql_ro'"
        )
        row = cur.fetchone()
        if not row:
            print(f"  {RED}role does not exist{RESET} - db/01_schema.sql did not run")
            conn.close()
            return

        canlogin, valid_until, _ = row
        print(f"  exists:      yes")
        print(f"  can login:   {GREEN if canlogin else RED}{canlogin}{RESET}")
        print(f"  valid until: {valid_until or 'no expiry'}")

        cur.execute(
            "SELECT LEFT(rolpassword, 14) FROM pg_authid WHERE rolname = 'texttosql_ro'"
        )
        try:
            secret = cur.fetchone()
            kind = (secret[0] if secret and secret[0] else "") or "(none)"
            print(f"  password:    {kind}...  {DIM}(SCRAM-SHA-256 expected){RESET}")
        except psycopg2.Error:
            print(f"  password:    {DIM}not readable (needs superuser){RESET}")
            conn.rollback()

        cur.execute(
            "SELECT has_table_privilege('texttosql_ro', 'marketing.contacts', 'SELECT')"
        )
        can_select = cur.fetchone()[0]
        print(f"  SELECT on contacts: {GREEN if can_select else RED}{can_select}{RESET}")

    conn.close()


def reset_ro_password() -> None:
    """Make the database agree with NEON_DATABASE_URL.

    The URL is treated as the source of truth rather than PG_RO_PASSWORD,
    because the URL is what the app and Render actually use. Connects as owner,
    which is the only role permitted to ALTER another role.
    """
    from psycopg2 import sql

    pw = password_in(settings.pooled_database_url)
    if not pw:
        raise SystemExit("Could not find a password in NEON_DATABASE_URL.")

    conn = psycopg2.connect(settings.require_direct(), connect_timeout=15)
    try:
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(
                    sql.Identifier("texttosql_ro"), sql.Literal(pw)
                )
            )
        conn.commit()
    finally:
        conn.close()

    print(f"{GREEN}Reset texttosql_ro to the password in NEON_DATABASE_URL.{RESET}")
    print(f"{DIM}Update PG_RO_PASSWORD in .env to match, so the next loader run agrees.{RESET}\n")


def main() -> None:
    if "--fix" in sys.argv:
        reset_ro_password()

    direct_owner = settings.direct_database_url
    pooled_ro = settings.pooled_database_url

    checks = [
        ("owner @ direct", direct_owner),
        ("ro    @ direct", unpool(pooled_ro)),
        ("ro    @ pooled", pooled_ro),
        ("ro    @ pooled, no channel binding", strip_channel_binding(pooled_ro)),
    ]

    print(f"{BOLD}Connection matrix{RESET}")
    results = {}
    for label, url in checks:
        ok, detail = attempt(label, url)
        results[label] = ok
        mark = f"{GREEN}OK  {RESET}" if ok else f"{RED}FAIL{RESET}"
        print(f"\n  {mark} {label}")
        print(f"       {DIM}{redact(url) if url else '-'}{RESET}")
        print(f"       {detail}")

    consistent = check_consistency()
    inspect_role()

    # -- diagnosis ------------------------------------------------------------
    print(f"\n{BOLD}Diagnosis{RESET}")
    owner_ok = results.get("owner @ direct")
    ro_direct = results.get("ro    @ direct")
    ro_pooled = results.get("ro    @ pooled")
    ro_nocb = results.get("ro    @ pooled, no channel binding")

    if not ro_pooled and not consistent:
        print("  PG_RO_PASSWORD and the password inside NEON_DATABASE_URL are")
        print("  different strings, so whichever one the role was created with,")
        print("  the app is presenting the other. Fix .env so both are identical,")
        print("  then make the database agree:")
        print("      python scripts/check_db.py --fix")
    elif not owner_ok:
        print("  The OWNER connection fails, so this is not about the read-only role.")
        print("  Re-copy NEON_DIRECT_DATABASE_URL from the Neon dashboard.")
    elif ro_pooled:
        print(f"  {GREEN}Everything works.{RESET} Run: python tests/test_sql_parity.py")
    elif ro_direct and not ro_pooled and ro_nocb:
        print("  The role is fine; channel_binding is what the pooler rejects.")
        print("  Remove '&channel_binding=require' from NEON_DATABASE_URL.")
    elif ro_direct and not ro_pooled:
        print("  The role and password are correct, but Neon's POOLER rejects it.")
        print("  Neon's pooled endpoint authenticates against roles its control")
        print("  plane knows about. A role created purely with SQL is invisible to")
        print("  it. Fix: create the role in the Neon Console (Roles -> New Role,")
        print("  name it texttosql_ro), copy the password Neon generates into")
        print("  PG_RO_PASSWORD and NEON_DATABASE_URL, then re-run:")
        print("      python scripts/load_data.py --csv data/contacts.csv --recreate")
        print("  The schema script grants SELECT to the role whether or not it")
        print("  created it.")
    else:
        print("  The role cannot authenticate on either endpoint, so the password")
        print("  in NEON_DATABASE_URL does not match the one the role was created")
        print("  with. Most likely the role already existed from an earlier run.")
        print("  Fix: re-run the loader, which now resets the password every time:")
        print("      python scripts/load_data.py --csv data/contacts.csv --recreate")


if __name__ == "__main__":
    main()
