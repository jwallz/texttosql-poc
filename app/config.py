"""Environment configuration. Loaded once, imported everywhere.

Two connection strings. They differ in BOTH host and role, and both
differences matter:

  NEON_DATABASE_URL        texttosql_ro @ the POOLED host (contains "-pooler").
                           What the tool server and the agent use. Pooled
                           because the tool server keeps several connections
                           open and Neon's free tier is not generous with
                           direct connections. Read-only role because this is
                           the credential sitting behind a public URL.

  NEON_DIRECT_DATABASE_URL owner role @ the DIRECT host (no pooler).
                           Used only by scripts/load_data.py. DDL and COPY
                           need session state that PgBouncer's transaction
                           mode will not carry between statements, and they
                           need write privileges the runtime role must not
                           have.

If NEON_DATABASE_URL is unset, the pooled host is derived from the direct URL
as a convenience -- but that keeps the owner role, so it is a local-development
shortcut only. Never deploy that way.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# python-dotenv is a dev convenience and is deliberately not in
# server/requirements.txt; on Render the values arrive as real environment
# variables set in the dashboard.
try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:  # pragma: no cover
    pass


def _pooled(url: str) -> str:
    """Neon's pooled host is the direct host with '-pooler' inserted before
    the first dot. Derive it rather than making the user paste two URLs that
    can silently disagree."""
    if not url or "-pooler." in url:
        return url
    if "@" not in url:
        return url
    prefix, _, hostpart = url.partition("@")
    host, sep, rest = hostpart.partition("/")
    if "." not in host:
        return url
    first, _, remainder = host.partition(".")
    return f"{prefix}@{first}-pooler.{remainder}{sep}{rest}"


@dataclass(frozen=True)
class Settings:
    anthropic_api_key: str = os.getenv("ANTHROPIC_API_KEY", "")
    model: str = os.getenv("MODEL", "claude-sonnet-5")

    # Direct URL is the one you copy out of the Neon console.
    direct_database_url: str = os.getenv("NEON_DIRECT_DATABASE_URL", "")
    _pooled_override: str = os.getenv("NEON_DATABASE_URL", "")

    # Shared secret n8n presents to the tool server. The Function URL is
    # public, so this is the only thing standing between the internet and the
    # contact database.
    api_token: str = os.getenv("TOOL_SERVER_TOKEN", "")

    max_rows: int = int(os.getenv("MAX_ROWS", "500"))
    statement_timeout_ms: int = int(os.getenv("STATEMENT_TIMEOUT_MS", "10000"))

    @property
    def pooled_database_url(self) -> str:
        return self._pooled_override or _pooled(self.direct_database_url)

    def require_direct(self) -> str:
        if not self.direct_database_url:
            raise RuntimeError(
                "NEON_DIRECT_DATABASE_URL is not set. Copy the direct (non-pooled) "
                "connection string from the Neon console into .env."
            )
        return self.direct_database_url

    def require_pooled(self) -> str:
        url = self.pooled_database_url
        if not url:
            raise RuntimeError(
                "No database URL configured. Set NEON_DIRECT_DATABASE_URL (the "
                "pooled URL is derived from it) or NEON_DATABASE_URL explicitly."
            )
        return url


settings = Settings()
