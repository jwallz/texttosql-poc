#!/usr/bin/env python3
"""Walk through every tool endpoint and show exactly what the agent sees.

This is the "watch each step" script. It sends the same JSON bodies n8n's AI
Agent node would send, and prints both the request and the response. Run it
against your local server first, then against Render, and confirm you get
identical behaviour before wiring up Slack.

    make serve                       # in one terminal
    python scripts/try_tools.py      # in another

    # against the deployed service
    python scripts/try_tools.py --base https://texttosql-tools.onrender.com \
                                --token "$TOOL_SERVER_TOKEN"

The failure cases are not filler. Steps 7-10 are the paths that decide whether
the agent recovers gracefully or spirals, and they are the ones you cannot
observe once everything is working.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
except ImportError:
    pass


BOLD, DIM, GREEN, RED, YELLOW, RESET = (
    "\033[1m", "\033[2m", "\033[32m", "\033[31m", "\033[33m", "\033[0m"
)


def show(step: int, title: str, why: str) -> None:
    print(f"\n{BOLD}{'─' * 74}{RESET}")
    print(f"{BOLD}{step}. {title}{RESET}")
    print(f"{DIM}{why}{RESET}")


FAILURES: list[str] = []


def call(
    client: httpx.Client,
    method: str,
    path: str,
    body: dict | None = None,
    expect: int = 200,
    auth: bool = True,
) -> httpx.Response:
    headers = {} if auth else {"Authorization": ""}
    print(f"\n  {method} {path}")
    if body is not None:
        for line in json.dumps(body, indent=2).splitlines():
            print(f"  {DIM}> {line}{RESET}")

    started = time.perf_counter()
    resp = client.request(method, path, json=body, headers=headers or None)
    elapsed = (time.perf_counter() - started) * 1000

    ok = resp.status_code == expect
    colour = GREEN if ok else RED
    flag = "as expected" if ok else f"EXPECTED {expect}"
    print(f"\n  {colour}{resp.status_code}{RESET} {DIM}({flag}, {elapsed:.0f}ms){RESET}")
    if not ok:
        FAILURES.append(f"{method} {path} returned {resp.status_code}, expected {expect}")

    try:
        payload = resp.json()
        rendered = json.dumps(payload, indent=2, default=str)
    except Exception:  # noqa: BLE001
        rendered = resp.text

    if len(rendered) > 1400:
        rendered = rendered[:1400] + f"\n  ... [{len(rendered) - 1400} more chars]"
    for line in rendered.splitlines():
        print(f"  {line}")

    return resp


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8000")
    ap.add_argument("--token", default=os.getenv("TOOL_SERVER_TOKEN", ""))
    args = ap.parse_args()

    if not args.token:
        raise SystemExit(
            "No token. Set TOOL_SERVER_TOKEN in .env, or pass --token.\n"
            "On Render, read it from the service's Environment tab."
        )

    # Ignore proxy environment variables when talking to localhost. On a
    # machine with a corporate HTTP_PROXY or ALL_PROXY set, httpx would
    # otherwise try to route a loopback request through it and fail with a
    # confusing connection error.
    local = any(h in args.base for h in ("localhost", "127.0.0.1", "0.0.0.0"))

    client = httpx.Client(
        base_url=args.base.rstrip("/"),
        headers={"Authorization": f"Bearer {args.token}", "content-type": "application/json"},
        timeout=30,
        trust_env=not local,
    )

    print(f"{BOLD}Tool server walkthrough{RESET}  ->  {args.base}")

    # ---------------------------------------------------------------- happy path

    show(1, "Liveness probe", "What Render polls. No database involved, so it stays green even if Neon is down.")
    call(client, "GET", "/health/live")

    show(2, "Readiness probe", "Proves Neon is reachable. This is the n8n keep-warm target.")
    r = call(client, "GET", "/health")
    # /health deliberately returns 200 even when the database is down -- it
    # reports status in the body so that a Neon outage does not look like a
    # crashed web service. That means the status code alone proves nothing, and
    # checking only the code let a completely unreachable database sail past
    # this step and fail four steps later as an opaque 500.
    if r.status_code == 200 and not r.json().get("ok"):
        FAILURES.append("GET /health returned ok=false: " + str(r.json().get("error"))[:200])
        print(f"\n  {RED}The service is up but cannot reach Neon.{RESET}")
        print(f"  {DIM}Everything below that touches the database will fail. The error above")
        print(f"  is the real one -- the 500s are just downstream of it.{RESET}")

    show(3, "System prompt", "n8n fetches this instead of storing a copy. Truncated below; it is ~7,000 chars.")
    r = call(client, "GET", "/prompt")
    if r.status_code == 200:
        text = r.json()["system_prompt"]
        print(f"\n  {DIM}first 300 chars:{RESET}")
        for line in text[:300].splitlines():
            print(f"  {DIM}| {line}{RESET}")

    show(4, "Simple count", "'How many C-suite contacts in the US?' after the model has parsed it.")
    call(client, "POST", "/tools/count_contacts",
         {"seniority_level": ["C-Suite"], "country": ["United States"]})

    show(5, "The full combination",
         "'VPs and directors of security at US financial services companies with more than 1000 employees.'")
    call(client, "POST", "/tools/count_contacts", {
        "seniority_level": ["VP", "Director"],
        "job_function": ["Information Security"],
        "industry": ["Financial Services"],
        "country": ["United States"],
        "employee_count_min": 1001,
    })

    show(6, "Preview rows", "Note what comes back: no email, no phone. Those are withheld until purchase.")
    call(client, "POST", "/tools/preview_contacts",
         {"seniority_level": ["C-Suite"], "industry": ["Software & Technology"], "limit": 3})

    show(7, "Breakdown", "Powers 'how does that split by industry?' without a second trip to the model.")
    call(client, "POST", "/tools/breakdown_contacts",
         {"seniority_level": ["Director"], "dimension": "industry"})

    # ------------------------------------------------------------- failure paths

    print(f"\n\n{BOLD}{'═' * 74}{RESET}")
    print(f"{BOLD}Failure paths - how the agent is meant to recover{RESET}")
    print(f"{BOLD}{'═' * 74}{RESET}")

    show(8, "Hallucinated enum value",
         "The model guesses 'Fintech'. Read the response: it names the legal values, "
         "which is what lets the agent self-correct on the next call instead of looping.")
    call(client, "POST", "/tools/count_contacts", {"industry": ["Fintech"]}, expect=422)

    show(9, "Empty filter",
         "A vague request like 'give me some contacts'. Refused rather than returning "
         "the whole table - the agent is told to ask the user instead.")
    call(client, "POST", "/tools/count_contacts", {}, expect=422)

    show(10, "Grouping by a withheld column",
         "Even if the prompt were poisoned, the dimension is checked against an allowlist.")
    call(client, "POST", "/tools/breakdown_contacts",
         {"seniority_level": ["VP"], "dimension": "email"}, expect=422)

    show(11, "Unknown field",
         "The filter model forbids extra keys, so invented parameters are rejected outright.")
    call(client, "POST", "/tools/count_contacts",
         {"seniority_level": ["VP"], "sort_by": "salary"}, expect=422)

    show(12, "Missing credentials",
         "The public URL is protected by one bearer token. This is what an unauthenticated "
         "caller gets.")
    call(client, "POST", "/tools/count_contacts",
         {"seniority_level": ["VP"]}, expect=401, auth=False)

    print(f"\n{BOLD}{'─' * 74}{RESET}")

    if FAILURES:
        print(f"{RED}{len(FAILURES)} step(s) did not behave as expected:{RESET}")
        for f in FAILURES:
            print(f"  - {f}")
        print()
        sys.exit(1)

    print(f"{GREEN}All 12 steps behaved as expected.{RESET}")
    print(f"{YELLOW}Next:{RESET} point n8n's HTTP Request Tool nodes at these same paths.")
    print("Anything that works here will work there; anything that fails here will fail there too.\n")


if __name__ == "__main__":
    main()
