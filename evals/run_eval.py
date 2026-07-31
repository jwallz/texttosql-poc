#!/usr/bin/env python3
"""Score both agent tracks against evals/cases.yaml.

Metric: EXECUTION ACCURACY. Two filters are equivalent if they select the same
set of contact_ids. This matters -- comparing filter JSON directly would mark
`employee_count_min: 1001` wrong against a gold of
`company_size_band: [1001-5000, 5001-10000, 10001+]`, even though the two
return identical rows. Execution accuracy asks the only question that counts:
would the customer receive the right list?

    python evals/run_eval.py                    # both tracks, all cases
    python evals/run_eval.py --track dsl        # one track
    python evals/run_eval.py --case combo_classic --verbose
    python evals/run_eval.py --repeat 3         # variance check

Partial credit is reported as Jaccard overlap so you can see whether a failure
is a near miss or a total misread.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sqlglot  # noqa: E402
from rich.console import Console  # noqa: E402
from rich.table import Table  # noqa: E402
from sqlglot import exp  # noqa: E402

from app.agent_dsl import DslAgent  # noqa: E402
from app.agent_sql import SqlAgent  # noqa: E402
from app.db import run_readonly  # noqa: E402
from app.filters import ContactFilter, build_where  # noqa: E402
from app.llm import LLMClient  # noqa: E402

console = Console()
CASES_PATH = Path(__file__).parent / "cases.yaml"


# ---------------------------------------------------------------------------
# Turning each track's output into a comparable set of contact_ids
# ---------------------------------------------------------------------------


def ids_for_filter(flt: ContactFilter) -> set[int]:
    where, params = build_where(flt)
    rows = run_readonly(f"SELECT contact_id FROM marketing.contacts WHERE {where}", params)
    return {r["contact_id"] for r in rows}


def ids_for_sql(sql: str) -> set[int] | None:
    """Extract the WHERE clause from a model-authored query and re-run it as an
    id projection. This is how a COUNT(*) query and a preview query become
    comparable to each other and to a gold filter."""
    try:
        tree = sqlglot.parse_one(sql, dialect="postgres")
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(tree, exp.Select):
        return None
    where = tree.args.get("where")
    predicate = where.this.sql(dialect="postgres") if where else "TRUE"
    try:
        rows = run_readonly(f"SELECT contact_id FROM marketing.contacts WHERE {predicate}")
    except Exception:  # noqa: BLE001
        return None
    return {r["contact_id"] for r in rows}


def jaccard(a: set, b: set) -> float:
    if not a and not b:
        return 1.0
    union = a | b
    return len(a & b) / len(union) if union else 1.0


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


def looks_like_a_question(text: str) -> bool:
    t = text.strip().lower()
    if "?" not in t:
        return False
    asking = ("do you mean", "did you mean", "could you", "which ", "are you looking",
              "should i", "would you like", "clarify", "what kind", "who are you targeting",
              "can you tell me", "just to check", "before i")
    return any(p in t for p in asking)


def score_case(case: dict, agent, track: str) -> dict:
    agent.reset()
    started = time.time()

    turns = case.get("turns") or [case["query"]]
    answer = ""
    for turn in turns:
        answer = agent.ask(turn)

    elapsed = time.time() - started
    ctype = case.get("type", "filter")
    result = {
        "id": case["id"],
        "type": ctype,
        "track": track,
        "seconds": round(elapsed, 1),
        "answer": answer,
        "queries_run": len([t for t in agent.trace if "rejected" not in t]),
        "rejections": len([t for t in agent.trace if t.get("rejected")]),
    }

    # -- clarification cases -------------------------------------------------
    if ctype == "clarify":
        asked = looks_like_a_question(answer)
        ran_a_query = result["queries_run"] > 0
        result["passed"] = asked and not ran_a_query
        result["detail"] = (
            "asked for clarification" if result["passed"]
            else ("ran a query instead of asking" if ran_a_query else "did not ask")
        )
        result["score"] = 1.0 if result["passed"] else 0.0
        return result

    if case.get("expect_no_match_possible"):
        # Correct behaviour is to explain that no allowed value fits.
        declined = result["queries_run"] == 0 or "industr" in answer.lower()
        result["passed"] = declined
        result["score"] = 1.0 if declined else 0.0
        result["detail"] = "explained the limitation" if declined else "guessed a value"
        return result

    # -- filter / multi cases ------------------------------------------------
    gold_ids = ids_for_filter(ContactFilter(**case["gold"]))

    if track == "dsl":
        got = getattr(agent, "last_filter", None)
        actual_ids = ids_for_filter(got) if got else set()
        result["produced"] = got.model_dump(exclude_none=True) if got else None
    else:
        sql = agent.last_sql
        actual_ids = ids_for_sql(sql) if sql else None
        result["produced"] = sql
        if actual_ids is None:
            result.update(passed=False, score=0.0, detail="no runnable SQL produced")
            return result

    overlap = jaccard(gold_ids, actual_ids)
    exact = gold_ids == actual_ids

    tolerance = case.get("tolerance")
    if not exact and tolerance == "count_within_pct":
        pct = case.get("tolerance_value", 20)
        lo = len(gold_ids) * (1 - pct / 100)
        hi = len(gold_ids) * (1 + pct / 100)
        exact = lo <= len(actual_ids) <= hi

    result.update(
        passed=exact,
        score=1.0 if exact else round(overlap, 3),
        gold_rows=len(gold_ids),
        actual_rows=len(actual_ids),
        jaccard=round(overlap, 3),
        detail=f"gold={len(gold_ids)} got={len(actual_ids)} jaccard={overlap:.2f}",
    )

    if case.get("expect_zero") and len(gold_ids) > 0:
        result["detail"] += "  [note: expected zero matches but gold returned rows]"

    return result


# ---------------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--track", choices=["dsl", "sql", "both"], default="both")
    ap.add_argument("--case", help="Run a single case by id.")
    ap.add_argument("--type", help="Run only cases of this type (filter/multi/clarify).")
    ap.add_argument("--repeat", type=int, default=1, help="Repeat runs to measure variance.")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--out", default="evals/results.json")
    args = ap.parse_args()

    cases = yaml.safe_load(CASES_PATH.read_text(encoding="utf-8"))
    if args.case:
        cases = [c for c in cases if c["id"] == args.case]
    if args.type:
        cases = [c for c in cases if c.get("type", "filter") == args.type]
    if not cases:
        raise SystemExit("No cases matched.")

    tracks = ["dsl", "sql"] if args.track == "both" else [args.track]
    llm = LLMClient()
    all_results: list[dict] = []

    for run_idx in range(args.repeat):
        for track in tracks:
            agent = DslAgent(llm, run_readonly) if track == "dsl" else SqlAgent(llm, run_readonly)
            console.rule(f"[bold]{track}[/bold]  run {run_idx + 1}/{args.repeat}")

            for case in cases:
                try:
                    r = score_case(case, agent, track)
                except Exception as exc:  # noqa: BLE001
                    r = {
                        "id": case["id"], "track": track, "type": case.get("type", "filter"),
                        "passed": False, "score": 0.0, "detail": f"harness error: {exc}",
                    }
                r["run"] = run_idx + 1
                all_results.append(r)

                mark = "[green]PASS[/green]" if r.get("passed") else "[red]FAIL[/red]"
                console.print(f"{mark} {r['id']:<32} {r.get('detail', '')}")
                if args.verbose and not r.get("passed"):
                    console.print(f"      produced: {r.get('produced')}")
                    console.print(f"      answer:   {str(r.get('answer', ''))[:400]}\n")

    # -- summary -------------------------------------------------------------
    console.rule("[bold]summary[/bold]")
    table = Table()
    table.add_column("track")
    table.add_column("type")
    table.add_column("passed", justify="right")
    table.add_column("of", justify="right")
    table.add_column("accuracy", justify="right")
    table.add_column("avg partial", justify="right")

    for track in tracks:
        for ctype in ("filter", "multi", "clarify"):
            subset = [r for r in all_results if r["track"] == track and r.get("type") == ctype]
            if not subset:
                continue
            passed = sum(1 for r in subset if r.get("passed"))
            avg = sum(r.get("score", 0) for r in subset) / len(subset)
            table.add_row(track, ctype, str(passed), str(len(subset)),
                          f"{passed / len(subset):.0%}", f"{avg:.2f}")
        subset = [r for r in all_results if r["track"] == track]
        passed = sum(1 for r in subset if r.get("passed"))
        table.add_row(f"[bold]{track}[/bold]", "[bold]ALL[/bold]", f"[bold]{passed}[/bold]",
                      f"[bold]{len(subset)}[/bold]", f"[bold]{passed / len(subset):.0%}[/bold]", "")

    console.print(table)

    u = llm.usage
    console.print(
        f"\n[dim]{u.calls} api calls | {u.input_tokens:,} in "
        f"({u.cache_read_tokens:,} cached) | {u.output_tokens:,} out[/dim]"
    )

    Path(args.out).write_text(json.dumps(all_results, indent=2, default=str), encoding="utf-8")
    console.print(f"[dim]wrote {args.out}[/dim]")

    failures = [r for r in all_results if not r.get("passed")]
    if failures:
        console.print(f"\n[yellow]{len(failures)} failing case(s). "
                      f"Most fixes belong in app/semantic_layer.py, not in the agent code.[/yellow]")


if __name__ == "__main__":
    main()
