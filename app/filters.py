"""Track A: the structured filter DSL and its SQL compiler.

The model never writes SQL here. It emits a JSON object that must validate
against ContactFilter; Python then compiles that object into a parameterised
SELECT. Three things fall out of this design for free:

  1. SQL injection is impossible -- every literal is a bound parameter, and
     every identifier is a hard-coded string in this file.
  2. Hallucinated values are caught before they reach the database. If the
     model invents an industry called "Fintech", Pydantic rejects it and the
     agent gets a precise error message it can recover from.
  3. The compiler is deterministic, so it can be unit-tested without an LLM
     in the loop at all.

Filter semantics, which are also stated verbatim in the system prompt:
    * within a single field, values are ORed   (industry = A OR industry = B)
    * across different fields, clauses are ANDed
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.vocabulary import (
    COMPANY_SIZE_BANDS,
    COUNTRIES,
    INDUSTRIES,
    JOB_FUNCTIONS,
    SENIORITY_LEVELS,
    US_STATES,
)

TABLE = "marketing.contacts"

# Columns the caller is allowed to select. Anything not on this list cannot be
# returned, which keeps the blast radius small if the prompt is ever poisoned.
SELECTABLE_COLUMNS = [
    "contact_id",
    "first_name",
    "last_name",
    "email",
    "phone",
    "job_title",
    "job_function",
    "seniority_level",
    "company_name",
    "company_address",
    "city",
    "state",
    "country",
    "postal_code",
    "industry",
    "employee_count",
    "company_size_band",
    "last_verified_at",
]

# Columns safe to expose before a record is "purchased". Everything else is
# withheld until checkout -- this mirrors how the real product would work and
# keeps the POC honest about the difference between a count and a delivery.
PREVIEW_COLUMNS = [
    "contact_id",
    "first_name",
    "last_name",
    "job_title",
    "seniority_level",
    "job_function",
    "company_name",
    "industry",
    "company_size_band",
    "city",
    "state",
    "country",
]

Seniority = Literal[tuple(SENIORITY_LEVELS)]  # type: ignore[valid-type]
JobFunction = Literal[tuple(JOB_FUNCTIONS)]  # type: ignore[valid-type]
Industry = Literal[tuple(INDUSTRIES)]  # type: ignore[valid-type]
Country = Literal[tuple(COUNTRIES)]  # type: ignore[valid-type]
SizeBand = Literal[tuple(COMPANY_SIZE_BANDS)]  # type: ignore[valid-type]
UsState = Literal[tuple(US_STATES)]  # type: ignore[valid-type]


class ContactFilter(BaseModel):
    """A validated audience definition. Every field is optional; an empty
    filter matches the whole table and the agent is told to avoid that."""

    model_config = {"extra": "forbid"}

    seniority_level: list[Seniority] | None = Field(
        default=None,
        description=(
            "Seniority tier, derived in the database from job_title. Use this "
            "for any request about C-suite, VPs, directors, managers or "
            "individual contributors. Do NOT use job_title_contains for "
            "seniority."
        ),
    )
    job_function: list[JobFunction] | None = Field(
        default=None,
        description="The department or discipline the contact works in.",
    )
    industry: list[Industry] | None = Field(
        default=None,
        description="The industry of the contact's employer.",
    )
    company_size_band: list[SizeBand] | None = Field(
        default=None,
        description=(
            "Canonical headcount band. Prefer this over employee_count_min/max "
            "when the user speaks in qualitative terms such as 'enterprise', "
            "'mid-market' or 'startup'."
        ),
    )
    employee_count_min: int | None = Field(
        default=None, ge=1, description="Inclusive lower bound on raw headcount."
    )
    employee_count_max: int | None = Field(
        default=None, ge=1, description="Inclusive upper bound on raw headcount."
    )
    country: list[Country] | None = Field(default=None, description="Country of the contact.")
    state: list[UsState] | None = Field(
        default=None, description="Two-letter US state code. Only meaningful for US contacts."
    )
    city: list[str] | None = Field(default=None, description="City name, matched exactly (case-insensitive).")

    job_title_contains: list[str] | None = Field(
        default=None,
        description=(
            "ESCAPE HATCH. Substring match against the raw job title, ORed "
            "together. Use only for concepts the enums cannot express, e.g. "
            "'Kubernetes' or 'SAP'. Never use it for seniority or function."
        ),
    )
    exclude_job_title_contains: list[str] | None = Field(
        default=None, description="Substrings that must NOT appear in the job title."
    )
    company_name_contains: list[str] | None = Field(
        default=None, description="Substring match against company name, ORed together."
    )
    exclude_country: list[Country] | None = Field(
        default=None, description="Countries to exclude, applied after all other filters."
    )

    has_phone: bool | None = Field(
        default=None, description="True to require a non-empty phone number."
    )
    has_email: bool | None = Field(
        default=None, description="True to require a non-empty email address."
    )
    verified_within_days: int | None = Field(
        default=None,
        ge=1,
        description="Only contacts verified within this many days. Use for 'recently verified' / 'fresh' requests.",
    )

    @model_validator(mode="after")
    def _check_bounds(self) -> "ContactFilter":
        lo, hi = self.employee_count_min, self.employee_count_max
        if lo is not None and hi is not None and lo > hi:
            raise ValueError("employee_count_min cannot be greater than employee_count_max")
        return self

    # -- introspection ---------------------------------------------------------

    def is_empty(self) -> bool:
        return not any(v is not None for v in self.model_dump().values())

    def describe(self) -> str:
        """Plain-English echo of the filter, shown back to the user so they can
        catch a misinterpretation before spending money on the download."""
        parts: list[str] = []
        d = self.model_dump(exclude_none=True)
        labels = {
            "seniority_level": "Seniority",
            "job_function": "Function",
            "industry": "Industry",
            "company_size_band": "Company size",
            "employee_count_min": "Min headcount",
            "employee_count_max": "Max headcount",
            "country": "Country",
            "state": "State",
            "city": "City",
            "job_title_contains": "Title contains",
            "exclude_job_title_contains": "Title excludes",
            "company_name_contains": "Company contains",
            "exclude_country": "Excluding country",
            "has_phone": "Phone required",
            "has_email": "Email required",
            "verified_within_days": "Verified within (days)",
        }
        for key, value in d.items():
            label = labels.get(key, key)
            rendered = ", ".join(str(v) for v in value) if isinstance(value, list) else str(value)
            parts.append(f"{label}: {rendered}")
        return "\n".join(parts) if parts else "(no filters - matches every contact)"


# -----------------------------------------------------------------------------
# Compiler
# -----------------------------------------------------------------------------


class CompiledQuery(BaseModel):
    sql: str
    params: list[Any]

    def preview(self) -> str:
        """Human-readable SQL with parameters interpolated. FOR DISPLAY ONLY --
        never send this string to the database."""
        out = self.sql
        for p in self.params:
            literal = f"'{p}'" if isinstance(p, str) else str(p)
            out = out.replace("%s", literal, 1)
        return out


def _placeholders(n: int, style: str) -> str:
    token = "%s" if style == "pyformat" else "?"
    return ", ".join([token] * n)


def build_where(flt: ContactFilter, style: str = "pyformat") -> tuple[str, list[Any]]:
    """Compile a filter into a WHERE clause plus bound parameters.

    `style` is "pyformat" for psycopg2 (%s) or "qmark" for sqlite3 (?). The
    offline test harness uses qmark so the compiler can be exercised without a
    live Postgres.
    """
    tok = "%s" if style == "pyformat" else "?"
    clauses: list[str] = []
    params: list[Any] = []

    def in_clause(column: str, values: list[Any]) -> None:
        clauses.append(f"{column} IN ({_placeholders(len(values), style)})")
        params.extend(values)

    def not_in_clause(column: str, values: list[Any]) -> None:
        clauses.append(f"{column} NOT IN ({_placeholders(len(values), style)})")
        params.extend(values)

    def any_like(column: str, needles: list[str]) -> None:
        # ILIKE in Postgres; the sqlite harness lowercases both sides instead.
        if style == "pyformat":
            ors = " OR ".join([f"{column} ILIKE {tok}"] * len(needles))
        else:
            ors = " OR ".join([f"LOWER({column}) LIKE LOWER({tok})"] * len(needles))
        clauses.append(f"({ors})")
        params.extend(f"%{n}%" for n in needles)

    if flt.seniority_level:
        in_clause("seniority_level", flt.seniority_level)
    if flt.job_function:
        in_clause("job_function", flt.job_function)
    if flt.industry:
        in_clause("industry", flt.industry)
    if flt.company_size_band:
        in_clause("company_size_band", flt.company_size_band)
    if flt.country:
        in_clause("country", flt.country)
    if flt.state:
        in_clause("state", flt.state)

    if flt.city:
        lowered = [c.lower() for c in flt.city]
        clauses.append(f"LOWER(city) IN ({_placeholders(len(lowered), style)})")
        params.extend(lowered)

    if flt.employee_count_min is not None:
        clauses.append(f"employee_count >= {tok}")
        params.append(flt.employee_count_min)
    if flt.employee_count_max is not None:
        clauses.append(f"employee_count <= {tok}")
        params.append(flt.employee_count_max)

    if flt.job_title_contains:
        any_like("job_title", flt.job_title_contains)
    if flt.company_name_contains:
        any_like("company_name", flt.company_name_contains)

    if flt.exclude_job_title_contains:
        for needle in flt.exclude_job_title_contains:
            if style == "pyformat":
                clauses.append(f"job_title NOT ILIKE {tok}")
            else:
                clauses.append(f"LOWER(job_title) NOT LIKE LOWER({tok})")
            params.append(f"%{needle}%")

    if flt.exclude_country:
        not_in_clause("country", flt.exclude_country)

    if flt.has_phone is True:
        clauses.append("(phone IS NOT NULL AND phone <> '')")
    elif flt.has_phone is False:
        clauses.append("(phone IS NULL OR phone = '')")

    if flt.has_email is True:
        clauses.append("(email IS NOT NULL AND email <> '')")
    elif flt.has_email is False:
        clauses.append("(email IS NULL OR email = '')")

    if flt.verified_within_days is not None:
        if style == "pyformat":
            clauses.append(f"last_verified_at >= CURRENT_DATE - ({tok} * INTERVAL '1 day')")
            params.append(flt.verified_within_days)
        else:
            clauses.append(f"last_verified_at >= DATE('now', '-' || {tok} || ' days')")
            params.append(flt.verified_within_days)

    where = " AND ".join(clauses) if clauses else "TRUE"
    return where, params


def compile_count(flt: ContactFilter, style: str = "pyformat", table: str = TABLE) -> CompiledQuery:
    where, params = build_where(flt, style)
    return CompiledQuery(sql=f"SELECT COUNT(*) AS match_count FROM {table} WHERE {where}", params=params)


def compile_select(
    flt: ContactFilter,
    limit: int = 25,
    offset: int = 0,
    columns: list[str] | None = None,
    style: str = "pyformat",
    table: str = TABLE,
) -> CompiledQuery:
    cols = columns or PREVIEW_COLUMNS
    unknown = [c for c in cols if c not in SELECTABLE_COLUMNS]
    if unknown:
        raise ValueError(f"Refusing to select unknown column(s): {unknown}")

    where, params = build_where(flt, style)
    tok = "%s" if style == "pyformat" else "?"
    sql = (
        f"SELECT {', '.join(cols)} FROM {table} WHERE {where} "
        f"ORDER BY contact_id LIMIT {tok} OFFSET {tok}"
    )
    return CompiledQuery(sql=sql, params=[*params, limit, offset])


def compile_breakdown(
    flt: ContactFilter, dimension: str, style: str = "pyformat", table: str = TABLE
) -> CompiledQuery:
    """Counts grouped by one dimension -- powers "how does that split by
    industry?" follow-ups without a second round trip to the model."""
    allowed = {
        "seniority_level",
        "job_function",
        "industry",
        "company_size_band",
        "country",
        "state",
    }
    if dimension not in allowed:
        raise ValueError(f"Cannot group by {dimension!r}; allowed: {sorted(allowed)}")
    where, params = build_where(flt, style)
    return CompiledQuery(
        sql=(
            f"SELECT {dimension}, COUNT(*) AS match_count FROM {table} "
            f"WHERE {where} GROUP BY {dimension} ORDER BY match_count DESC"
        ),
        params=params,
    )


# -----------------------------------------------------------------------------
# Tool schema for the Anthropic API
# -----------------------------------------------------------------------------


def _inline_refs(schema: dict, defs: dict | None = None) -> dict:
    """Pydantic emits $defs/$ref for enum types. Flatten them: tool schemas are
    easier for the model to follow when the allowed values sit inline next to
    the field description."""
    defs = defs if defs is not None else schema.get("$defs", {})
    if isinstance(schema, dict):
        if "$ref" in schema:
            target = schema["$ref"].split("/")[-1]
            resolved = _inline_refs(dict(defs.get(target, {})), defs)
            rest = {k: v for k, v in schema.items() if k != "$ref"}
            return {**resolved, **rest}
        return {k: _inline_refs(v, defs) for k, v in schema.items() if k != "$defs"}
    if isinstance(schema, list):
        return [_inline_refs(v, defs) for v in schema]  # type: ignore[return-value]
    return schema


def filter_json_schema() -> dict:
    return _inline_refs(ContactFilter.model_json_schema())
