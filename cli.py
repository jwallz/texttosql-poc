#!/usr/bin/env python3
"""Terminal chat loop -- the development interface.

Slack is served by n8n in the deployed architecture, not by this file. What
this gives you is a loop with no deploy and no n8n execution in the middle,
which is where you want to be while iterating on the prompt.
It talks to the same Neon database and the same filter compiler the tool
server uses, so behaviour here predicts behaviour in Slack.

    python cli.py                 # Track A, the filter DSL
    python cli.py --track sql     # Track B, model-authored SQL

In-session commands:
    /sql      show the SQL behind the last answer
    /trace    show every query run this turn
    /track    switch between the DSL and SQL agents
    /export   write the current audience to exports/*.csv
    /cost     token usage so far
    /reset    clear the conversation
    /quit
"""

from __future__ import annotations

import argparse
import csv
import sys
from datetime import datetime
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table

from app.agent_dsl import DslAgent
from app.agent_sql import SqlAgent
from app.config import ROOT
from app.db import healthcheck, run_readonly
from app.filters import SELECTABLE_COLUMNS, compile_select
from app.llm import LLMClient

console = Console()

BANNER = """[bold]Contact audience builder[/bold]
Describe the audience you want. For example:
  "CIOs and CTOs at US financial services companies with over 1000 employees"
  "security managers in EMEA, exclude Germany"
  "how does that split by industry?"
Type /help for commands."""


def render_answer(text: str) -> None:
    console.print(Panel(text, border_style="cyan", padding=(0, 1)))


def show_sql(sql: str | None, params: list | None = None) -> None:
    if not sql:
        console.print("[yellow]No query has been run yet.[/yellow]")
        return
    display = sql
    if params:
        for p in params:
            literal = f"'{p}'" if isinstance(p, str) else str(p)
            display = display.replace("%s", literal, 1)
    console.print(Syntax(display, "sql", theme="ansi_dark", word_wrap=True))


def show_trace(agent) -> None:
    if not agent.trace:
        console.print("[yellow]Nothing traced yet.[/yellow]")
        return
    for i, entry in enumerate(agent.trace, 1):
        if entry.get("rejected"):
            console.print(f"[red]{i}. REJECTED[/red] {entry['rejected']}")
            show_sql(entry.get("sql"))
            continue
        label = entry.get("tool") or entry.get("intent") or "query"
        console.print(f"[green]{i}.[/green] {label}")
        show_sql(entry.get("sql"), entry.get("params"))


def export_csv(agent, track: str) -> None:
    """Write the full audience to disk. This is the 'purchase' step -- it is
    the only place email and phone are released."""
    if track != "dsl" or getattr(agent, "last_filter", None) is None:
        console.print("[yellow]/export needs a filter from the DSL track. Run a search first.[/yellow]")
        return

    q = compile_select(
        agent.last_filter, limit=100_000, offset=0, columns=SELECTABLE_COLUMNS
    )
    rows = run_readonly(q.sql, q.params)
    if not rows:
        console.print("[yellow]Nothing to export - the current filter matches 0 contacts.[/yellow]")
        return

    out_dir = ROOT / "exports"
    out_dir.mkdir(exist_ok=True)
    path = out_dir / f"audience_{datetime.now():%Y%m%d_%H%M%S}.csv"
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    console.print(f"[green]Exported {len(rows):,} contacts to {path}[/green]")


def show_cost(llm: LLMClient) -> None:
    u = llm.usage
    t = Table(show_header=False, box=None)
    t.add_row("model", llm.model)
    t.add_row("api calls", str(u.calls))
    t.add_row("input tokens", f"{u.input_tokens:,}")
    t.add_row("cached input", f"{u.cache_read_tokens:,}")
    t.add_row("output tokens", f"{u.output_tokens:,}")
    console.print(t)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--track", choices=["dsl", "sql"], default="dsl")
    args = ap.parse_args()

    status = healthcheck()
    if not status.get("ok"):
        console.print(f"[red]Not connected to Neon:[/red] {status.get('error')}")
        console.print("Check NEON_DATABASE_URL in .env, then: make data")
        sys.exit(1)
    banner_status = f"{status['contacts']:,} contacts | {status['latency_ms']}ms"

    llm = LLMClient()
    agents = {"dsl": DslAgent(llm, run_readonly), "sql": SqlAgent(llm, run_readonly)}
    track = args.track

    console.print(Panel(BANNER, border_style="blue"))
    console.print(f"[dim]{banner_status} | track: {track}[/dim]\n")

    while True:
        try:
            user = console.input("[bold green]you >[/bold green] ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not user:
            continue

        if user.startswith("/"):
            cmd = user.split()[0].lower()
            agent = agents[track]
            if cmd in ("/quit", "/exit", "/q"):
                break
            elif cmd == "/help":
                console.print(__doc__)
            elif cmd == "/sql":
                if track == "sql":
                    show_sql(agent.last_sql)
                else:
                    last = agent.trace[-1] if agent.trace else {}
                    show_sql(last.get("sql"), last.get("params"))
            elif cmd == "/trace":
                show_trace(agent)
            elif cmd == "/track":
                track = "sql" if track == "dsl" else "dsl"
                console.print(f"[blue]switched to track: {track}[/blue]")
            elif cmd == "/export":
                export_csv(agent, track)
            elif cmd == "/cost":
                show_cost(llm)
            elif cmd == "/reset":
                agent.reset()
                console.print("[blue]conversation cleared[/blue]")
            else:
                console.print(f"[yellow]unknown command {cmd}[/yellow]")
            continue

        agent = agents[track]
        agent.trace.clear()
        try:
            with console.status("thinking..."):
                answer = agent.ask(user)
            render_answer(answer)
        except Exception as exc:  # noqa: BLE001
            console.print(f"[red]error:[/red] {exc}")

    console.print("\nbye")


if __name__ == "__main__":
    main()
