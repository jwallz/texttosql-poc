"""Track A -- the structured filter agent.

The model's only lever on the database is a JSON object that must validate
against ContactFilter. Python compiles that object into parameterised SQL.

This is the shape a real product would ship: injection-proof, cheap to test,
and every failure is legible (either the filter was wrong, or the compiler
was wrong, and you can tell which).
"""

from __future__ import annotations

import json
from typing import Any, Callable

from pydantic import ValidationError

from app.filters import (
    ContactFilter,
    compile_breakdown,
    compile_count,
    compile_select,
    filter_json_schema,
)
from app.llm import LLMClient
from app.semantic_layer import system_prompt_dsl

MAX_TOOL_ROUNDS = 8


def build_tools() -> list[dict]:
    filter_schema = filter_json_schema()
    filter_props = filter_schema["properties"]

    return [
        {
            "name": "count_contacts",
            "description": (
                "Count contacts matching a filter. Call this FIRST for any audience "
                "request. Cheap; safe to call repeatedly while refining."
            ),
            "input_schema": {
                "type": "object",
                "properties": filter_props,
                "additionalProperties": False,
            },
        },
        {
            "name": "preview_contacts",
            "description": (
                "Return a sample of matching contacts (name, title, company, location). "
                "Email and phone are withheld until purchase. Call only after counting."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    **filter_props,
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 100,
                        "default": 10,
                        "description": "How many sample rows to return.",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "breakdown_contacts",
            "description": (
                "Group the matching contacts by one dimension and count each group. "
                "Use when the user asks how an audience splits, or to suggest ways "
                "to narrow a large result."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    **filter_props,
                    "dimension": {
                        "type": "string",
                        "enum": [
                            "seniority_level",
                            "job_function",
                            "industry",
                            "company_size_band",
                            "country",
                            "state",
                        ],
                        "description": "Column to group by.",
                    },
                },
                "required": ["dimension"],
                "additionalProperties": False,
            },
        },
    ]


class DslAgent:
    """Conversational agent. Holds message history and the last filter it built,
    so 'now narrow that to Germany' works without re-deriving everything."""

    def __init__(self, llm: LLMClient, runner: Callable[[str, list], list[dict]]):
        self.llm = llm
        self.runner = runner
        self.messages: list[dict] = []
        self.last_filter: ContactFilter | None = None
        self.trace: list[dict] = []

    # -- tool execution --------------------------------------------------------

    def _parse_filter(self, payload: dict) -> ContactFilter:
        """Strip non-filter keys, then validate. Pydantic rejecting a
        hallucinated enum value here is a feature: the error text names the
        allowed values, so the model can self-correct on the next turn."""
        reserved = {"limit", "dimension"}
        cleaned = {k: v for k, v in payload.items() if k not in reserved and v is not None}
        flt = ContactFilter(**cleaned)
        self.last_filter = flt
        return flt

    def execute_tool(self, name: str, payload: dict) -> dict:
        try:
            flt = self._parse_filter(payload)
        except ValidationError as exc:
            return {"error": "invalid_filter", "detail": _explain_validation_error(exc)}

        if flt.is_empty() and name != "breakdown_contacts":
            return {
                "error": "empty_filter",
                "detail": (
                    "No filters supplied, which would match every contact. Ask the "
                    "user what audience they are targeting."
                ),
            }

        try:
            if name == "count_contacts":
                q = compile_count(flt)
                rows = self.runner(q.sql, q.params)
                count = rows[0]["match_count"] if rows else 0
                self._trace(name, flt, q.sql, q.params)
                return {"match_count": count, "filter_applied": flt.describe()}

            if name == "preview_contacts":
                limit = min(int(payload.get("limit", 10)), 100)
                q = compile_select(flt, limit=limit)
                rows = self.runner(q.sql, q.params)
                self._trace(name, flt, q.sql, q.params)
                return {"returned": len(rows), "contacts": rows}

            if name == "breakdown_contacts":
                q = compile_breakdown(flt, payload["dimension"])
                rows = self.runner(q.sql, q.params)
                self._trace(name, flt, q.sql, q.params)
                return {"dimension": payload["dimension"], "groups": rows}

            return {"error": "unknown_tool", "detail": name}

        except Exception as exc:  # noqa: BLE001
            return {"error": "database_error", "detail": str(exc)}

    def _trace(self, tool: str, flt: ContactFilter, sql: str, params: list) -> None:
        self.trace.append(
            {"tool": tool, "filter": flt.model_dump(exclude_none=True), "sql": sql, "params": params}
        )

    # -- conversation loop -----------------------------------------------------

    def ask(self, user_message: str) -> str:
        self.messages.append({"role": "user", "content": user_message})
        tools = build_tools()

        for _ in range(MAX_TOOL_ROUNDS):
            response = self.llm.complete(
                system=system_prompt_dsl(), messages=self.messages, tools=tools
            )
            self.messages.append({"role": "assistant", "content": response.content})

            tool_uses = [b for b in response.content if getattr(b, "type", None) == "tool_use"]
            if not tool_uses:
                return "".join(b.text for b in response.content if getattr(b, "type", None) == "text")

            results = []
            for block in tool_uses:
                out = self.execute_tool(block.name, dict(block.input))
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": json.dumps(out, default=str),
                        "is_error": "error" in out,
                    }
                )
            self.messages.append({"role": "user", "content": results})

        return "I hit the tool-call limit without settling on an answer. Try narrowing the request."

    def reset(self) -> None:
        self.messages.clear()
        self.trace.clear()
        self.last_filter = None


def _explain_validation_error(exc: ValidationError) -> str:
    """Turn Pydantic's output into something the model can act on. Generic
    'validation failed' text sends it into retry loops; naming the field and
    the legal values gets a correct retry on the first attempt."""
    lines = []
    for err in exc.errors():
        field = ".".join(str(p) for p in err["loc"] if not isinstance(p, int)) or "(root)"
        lines.append(f"{field}: {err['msg']}")
    schema = filter_json_schema()["properties"]
    hints = []
    for line in lines:
        field = line.split(":")[0]
        prop = schema.get(field, {})
        enum_vals: list[str] = []
        for variant in prop.get("anyOf", []):
            items = variant.get("items", {})
            if "enum" in items:
                enum_vals = items["enum"]
        if enum_vals:
            hints.append(f"{field} must be one of: {', '.join(enum_vals)}")
    return " | ".join(lines + hints)


def resolve_tool_payload_to_sql(payload: dict) -> tuple[str, list[Any]]:
    """Convenience used by the eval harness to compile a raw tool payload
    without running a conversation."""
    flt = ContactFilter(**{k: v for k, v in payload.items() if k not in {"limit", "dimension"}})
    q = compile_count(flt)
    return q.sql, q.params
