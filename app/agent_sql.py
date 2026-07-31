"""Track B -- the raw SQL agent.

The model writes PostgreSQL directly. Same system knowledge as Track A, same
database, different output contract. Everything it emits goes through
sql_guard.validate_sql() before it reaches a connection.

Run this side by side with Track A on the same eval set. The interesting
result is not which one wins overall, but where they differ: Track B tends to
be more flexible on questions the DSL cannot express (aggregations, "top 5
companies by contact count") and less reliable on the ones it can.
"""

from __future__ import annotations

import json
from typing import Callable

from app.config import settings
from app.llm import LLMClient
from app.semantic_layer import system_prompt_sql
from app.sql_guard import validate_sql

MAX_TOOL_ROUNDS = 8

TOOLS = [
    {
        "name": "run_sql",
        "description": (
            "Execute a single read-only PostgreSQL SELECT against "
            "marketing.contacts and return the rows. Start with a COUNT(*) "
            "before returning any list of contacts."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": "One PostgreSQL SELECT statement. No trailing semicolon needed.",
                },
                "intent": {
                    "type": "string",
                    "description": "One line describing what this query is meant to answer.",
                },
            },
            "required": ["sql"],
            "additionalProperties": False,
        },
    }
]


class SqlAgent:
    def __init__(self, llm: LLMClient, runner: Callable[[str, list], list[dict]]):
        self.llm = llm
        self.runner = runner
        self.messages: list[dict] = []
        self.trace: list[dict] = []
        self.rejections = 0

    def execute_tool(self, payload: dict) -> dict:
        raw = payload.get("sql", "")
        guard = validate_sql(raw, max_rows=settings.max_rows)

        if not guard.ok:
            self.rejections += 1
            self.trace.append({"sql": raw, "rejected": guard.reason})
            # Return the reason verbatim. A vague "invalid query" pushes the
            # model into blind retries; a specific one usually gets a correct
            # rewrite on the next call.
            return {"error": "query_rejected", "detail": guard.reason}

        try:
            rows = self.runner(guard.sql, [])
        except Exception as exc:  # noqa: BLE001
            self.trace.append({"sql": guard.sql, "db_error": str(exc)})
            return {"error": "database_error", "detail": str(exc)}

        self.trace.append({"sql": guard.sql, "rows": len(rows), "intent": payload.get("intent", "")})
        # Cap what goes back into context. 500 rows of JSON will blow the
        # window and teaches the model nothing it cannot get from 20.
        return {"row_count": len(rows), "rows": rows[:20], "truncated": len(rows) > 20}

    def ask(self, user_message: str) -> str:
        self.messages.append({"role": "user", "content": user_message})

        for _ in range(MAX_TOOL_ROUNDS):
            response = self.llm.complete(
                system=system_prompt_sql(), messages=self.messages, tools=TOOLS
            )
            self.messages.append({"role": "assistant", "content": response.content})

            tool_uses = [b for b in response.content if getattr(b, "type", None) == "tool_use"]
            if not tool_uses:
                return "".join(b.text for b in response.content if getattr(b, "type", None) == "text")

            results = []
            for block in tool_uses:
                out = self.execute_tool(dict(block.input))
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": json.dumps(out, default=str),
                        "is_error": "error" in out,
                    }
                )
            self.messages.append({"role": "user", "content": results})

        return "I hit the tool-call limit without settling on an answer."

    @property
    def last_sql(self) -> str | None:
        for entry in reversed(self.trace):
            if "rejected" not in entry:
                return entry.get("sql")
        return None

    def reset(self) -> None:
        self.messages.clear()
        self.trace.clear()
        self.rejections = 0
