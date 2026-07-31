"""Tool server contract tests. No database and no AWS required.

These run against a deliberately unreachable Neon URL, which is fine: every
behaviour worth asserting here -- auth, validation, error shaping, secret
leakage -- happens before a connection is attempted.

    python tests/test_api.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

TOKEN = "t" * 40
os.environ.setdefault(
    "NEON_DATABASE_URL", "postgresql://u:p@ep-unreachable-pooler.us-east-1.aws.neon.tech/db"
)
os.environ.setdefault("TOOL_SERVER_TOKEN", TOKEN)

from fastapi.testclient import TestClient  # noqa: E402

from server.api import app  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_data_endpoints_require_a_token() -> None:
    for path in ("/tools/count_contacts", "/tools/preview_contacts", "/tools/breakdown_contacts"):
        assert client.post(path, json={"seniority_level": ["VP"]}).status_code == 401
    assert client.get("/prompt").status_code == 401


def test_wrong_token_is_rejected() -> None:
    bad = {"Authorization": "Bearer " + "x" * 40}
    assert client.post("/tools/count_contacts", json={"seniority_level": ["VP"]}, headers=bad).status_code == 401


def test_prompt_is_served_and_non_trivial() -> None:
    r = client.get("/prompt", headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    # If this ever collapses, n8n is running on an empty system prompt and the
    # agent will look mysteriously stupid in Slack.
    assert body["chars"] > 3000
    assert "seniority_level" in body["system_prompt"]
    assert "C-Suite" in body["system_prompt"]


def test_hallucinated_enum_returns_the_legal_values() -> None:
    r = client.post("/tools/count_contacts", json={"industry": ["Fintech"]}, headers=AUTH)
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert "industry" in detail
    # The agent recovers from this without another round trip only because the
    # allowed values are in the error text.
    assert "Financial Services" in detail


def test_empty_filter_is_refused() -> None:
    r = client.post("/tools/count_contacts", json={}, headers=AUTH)
    assert r.status_code == 422
    assert "every contact" in str(r.json())


def test_breakdown_dimension_is_allowlisted() -> None:
    r = client.post(
        "/tools/breakdown_contacts",
        json={"seniority_level": ["VP"], "dimension": "email"},
        headers=AUTH,
    )
    assert r.status_code == 422


def test_unknown_field_is_rejected() -> None:
    r = client.post(
        "/tools/count_contacts", json={"seniority_level": ["VP"], "drop_table": "x"}, headers=AUTH
    )
    assert r.status_code == 422


def test_database_errors_do_not_leak_the_connection_string() -> None:
    r = client.post("/tools/count_contacts", json={"seniority_level": ["VP"]}, headers=AUTH)
    assert r.status_code == 500
    body = str(r.json())
    for secret in ("postgresql://", "password", "neon.tech", "Traceback"):
        assert secret not in body, f"{secret!r} leaked in an error response"


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failures = 0
    for fn in tests:
        try:
            fn()
            print(f"[PASS] {fn.__name__}")
        except AssertionError as exc:
            failures += 1
            print(f"[FAIL] {fn.__name__}: {exc}")
    print(f"\n{'ALL GREEN' if not failures else f'{failures} FAILURE(S)'}")
    raise SystemExit(1 if failures else 0)
