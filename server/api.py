"""FastAPI tool server -- the thing n8n's AI Agent node calls.

Design intent: this service holds no conversation state and does no reasoning.
It exposes the same three tools the Python agent uses, backed by the same
validated filter compiler, so whichever brain is driving (n8n's Agent node in
production, agent_dsl.py in the eval harness) they hit identical logic.

GET /prompt is the piece that keeps the two honest. n8n fetches the system
prompt from here at runtime instead of storing its own copy in the workflow
UI, so app/semantic_layer.py in Git stays the single source of truth and your
eval scores describe the prompt that is actually serving Slack.

Local:
    uvicorn server.api:app --reload --port 8000
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import Field, ValidationError

from app.config import settings
from app.db import close_pool, healthcheck, run_readonly
from app.filters import (
    ContactFilter,
    compile_breakdown,
    compile_count,
    compile_select,
)
from app.semantic_layer import system_prompt_dsl

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("toolserver")

app = FastAPI(
    title="Contact audience tools",
    version="1.0.0",
    description="Validated, read-only query tools over the marketing contact database.",
)


@app.on_event("shutdown")
def _shutdown() -> None:
    """Render does rolling deploys: the old container keeps serving until the
    new one is healthy. Handing connections back on the way out avoids leaving
    Neon holding sockets that have to time out on their own."""
    close_pool()


# -----------------------------------------------------------------------------
# Auth
# -----------------------------------------------------------------------------


def require_token(authorization: str = Header(default="")) -> None:
    """The Render service is on a public HTTPS URL with no network-level
    restriction, so this check is the only thing between the open internet and
    the contact database. It is applied to every data endpoint without
    exception.

    Compared in constant time -- a plain == leaks length and prefix
    information through timing, which is a silly way to lose a token.
    """
    import hmac

    if not settings.api_token:
        raise HTTPException(500, "TOOL_SERVER_TOKEN is not configured on the server.")
    expected = f"Bearer {settings.api_token}"
    if not hmac.compare_digest(authorization, expected):
        raise HTTPException(401, "Invalid or missing bearer token.")


# -----------------------------------------------------------------------------
# Request models
# -----------------------------------------------------------------------------


class CountRequest(ContactFilter):
    pass


class PreviewRequest(ContactFilter):
    limit: int = Field(default=10, ge=1, le=100, description="How many sample rows to return.")


class BreakdownRequest(ContactFilter):
    dimension: str = Field(description="Column to group by.")


def _as_filter(payload: ContactFilter, *drop: str) -> ContactFilter:
    data = payload.model_dump(exclude_none=True)
    for key in drop:
        data.pop(key, None)
    return ContactFilter(**data)


def _reject_empty(flt: ContactFilter) -> None:
    if flt.is_empty():
        raise HTTPException(
            422,
            "No filters supplied, which would match every contact. Ask the user what "
            "audience they are targeting before querying.",
        )


# -----------------------------------------------------------------------------
# Endpoints
# -----------------------------------------------------------------------------


@app.get("/health/live")
def liveness() -> dict:
    """Liveness: is the web process running? Deliberately does NOT touch the
    database.

    This is what Render's health checker polls. If it hit the database
    instead, then a Neon outage -- or simply exhausting the free tier's
    compute hours -- would look to Render like a crashed web service, and it
    would restart the container in a loop while the actual fault sat
    elsewhere. Liveness and readiness answer different questions and want
    different endpoints.
    """
    return {"ok": True, "service": "texttosql-tools"}


@app.get("/health")
def health() -> dict:
    """Readiness: can we actually reach Neon and see data?

    Unauthenticated on purpose -- it is the keep-warm target for the n8n cron
    and reveals nothing but a row count. Hitting it every few minutes keeps
    Neon's compute from scaling to zero, which is where the real cold-start
    latency lives now that the web service is always on.
    """
    return healthcheck()


@app.get("/prompt", dependencies=[Depends(require_token)])
def prompt() -> dict:
    """The system prompt for the n8n AI Agent node. Fetch it, do not paste it."""
    text = system_prompt_dsl()
    return {"system_prompt": text, "chars": len(text)}


@app.post("/tools/count_contacts", dependencies=[Depends(require_token)])
def count_contacts(body: CountRequest) -> dict:
    flt = _as_filter(body)
    _reject_empty(flt)
    q = compile_count(flt)
    rows = run_readonly(q.sql, q.params)
    count = rows[0]["match_count"] if rows else 0
    log.info("count_contacts -> %s | %s", count, flt.model_dump(exclude_none=True))
    return {"match_count": count, "filter_applied": flt.describe()}


@app.post("/tools/preview_contacts", dependencies=[Depends(require_token)])
def preview_contacts(body: PreviewRequest) -> dict:
    flt = _as_filter(body, "limit")
    _reject_empty(flt)
    q = compile_select(flt, limit=min(body.limit, 100))
    rows = run_readonly(q.sql, q.params)
    return {
        "returned": len(rows),
        "contacts": rows,
        "note": "Email and phone are withheld until purchase.",
    }


@app.post("/tools/breakdown_contacts", dependencies=[Depends(require_token)])
def breakdown_contacts(body: BreakdownRequest) -> dict:
    flt = _as_filter(body, "dimension")
    try:
        q = compile_breakdown(flt, body.dimension)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    rows = run_readonly(q.sql, q.params)
    return {"dimension": body.dimension, "groups": rows}


# -----------------------------------------------------------------------------
# Error shaping
# -----------------------------------------------------------------------------


def _explain(errors: list[dict]) -> str:
    parts = []
    for err in errors:
        loc = [str(p) for p in err.get("loc", ()) if p not in ("body",) and not isinstance(p, int)]
        field = ".".join(loc) or "(root)"
        parts.append(f"{field}: {err.get('msg', '')}")
    return " | ".join(parts)


@app.exception_handler(RequestValidationError)
def request_validation_handler(_request: Request, exc: RequestValidationError):
    """Return the offending field and why it was rejected, rather than a
    generic 422. A vague error sends the agent into blind retry loops; a
    specific one usually gets a correct call on the next attempt.

    Pydantic already lists the permitted values for a Literal mismatch, so the
    agent sees the legal enum members in the error text and can self-correct
    without another round trip to fetch the schema.
    """
    return JSONResponse(
        status_code=422,
        content={
            "error": "invalid_filter",
            "detail": _explain(exc.errors()),
            "hint": "Only the values listed in the system prompt are accepted.",
        },
    )


@app.exception_handler(ValidationError)
def pydantic_validation_handler(_request: Request, exc: ValidationError):
    return JSONResponse(
        status_code=422,
        content={"error": "invalid_filter", "detail": _explain(exc.errors())},
    )


@app.exception_handler(Exception)
def unhandled_handler(_request: Request, exc: Exception):
    """Never leak a connection string or stack trace to a public URL. The
    detail goes to CloudWatch; the caller gets a generic message."""
    log.exception("unhandled error")
    return JSONResponse(
        status_code=500,
        content={"error": "internal_error", "detail": "The query could not be completed."},
    )
