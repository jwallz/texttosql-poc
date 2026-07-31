"""Static validation for model-authored SQL (Track B).

Guardrails are layered, because any single one of them can be defeated:

  Layer 1 (here)  parse the statement with sqlglot and inspect the AST.
                  String/regex blocklists are not enough -- "DROP" inside a
                  string literal is harmless and `dr/**/op` defeats naive
                  matching. Parsing sidesteps both.
  Layer 2         the texttosql_ro role, which has SELECT on one table.
  Layer 3         a read-only transaction and a statement timeout.

Layer 1 is the one that produces a useful error message for the model to
recover from; layers 2 and 3 are what you actually rely on.
"""

from __future__ import annotations

from dataclasses import dataclass

import sqlglot
from sqlglot import exp

ALLOWED_TABLES = {"contacts", "marketing.contacts"}

# Columns withheld until purchase. Selecting them is a policy violation, not a
# security one, but the model should be told about it the same way.
WITHHELD_COLUMNS = {"email", "phone"}

FORBIDDEN_NODES = (
    exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create, exp.Alter,
    exp.Grant, exp.Command, exp.Merge, exp.TruncateTable,
)


@dataclass
class GuardResult:
    ok: bool
    sql: str = ""
    reason: str = ""


def validate_sql(sql: str, max_rows: int = 500, dialect: str = "postgres") -> GuardResult:
    sql = sql.strip().rstrip(";").strip()
    if not sql:
        return GuardResult(False, reason="Empty statement.")

    try:
        statements = sqlglot.parse(sql, dialect=dialect)
    except Exception as exc:  # noqa: BLE001
        return GuardResult(False, reason=f"Could not parse as PostgreSQL: {exc}")

    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        return GuardResult(
            False, reason=f"Expected exactly one statement, found {len(statements)}."
        )

    tree = statements[0]

    if not isinstance(tree, (exp.Select, exp.Subquery, exp.Union)):
        return GuardResult(False, reason=f"Only SELECT is allowed; got {type(tree).__name__.upper()}.")

    for node_type in FORBIDDEN_NODES:
        if list(tree.find_all(node_type)):
            return GuardResult(
                False, reason=f"{node_type.__name__.upper()} is not permitted. Read-only access only."
            )

    # Every referenced table must be the contacts table.
    for table in tree.find_all(exp.Table):
        name = table.name.lower()
        qualified = f"{table.db.lower()}.{name}" if table.db else name
        if qualified not in ALLOWED_TABLES and name not in ALLOWED_TABLES:
            return GuardResult(
                False,
                reason=(
                    f"Table {qualified!r} is not accessible. marketing.contacts is the "
                    "only readable table."
                ),
            )

    # Withheld columns: blocked in the PROJECTION only. Filtering on
    # "phone <> ''" is legitimate -- the user is allowed to know how many
    # matching contacts have a phone number, just not to read it for free.
    if isinstance(tree, exp.Select):
        for item in tree.expressions:
            if isinstance(item, exp.Star):
                return GuardResult(
                    False,
                    reason=(
                        "SELECT * is not allowed because it would expose email and "
                        "phone. Name the columns you need."
                    ),
                )
            for col in item.find_all(exp.Column):
                if col.name.lower() in WITHHELD_COLUMNS:
                    return GuardResult(
                        False,
                        reason=(
                            f"Column {col.name!r} is withheld until purchase and cannot "
                            "appear in the SELECT list. You may still use it in WHERE "
                            "(e.g. phone <> '') to filter or count."
                        ),
                    )

    # Enforce a LIMIT on anything that returns rows rather than a single count.
    is_aggregate_only = _is_bare_aggregate(tree)
    if not is_aggregate_only:
        limit = tree.args.get("limit")
        if limit is None:
            tree.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))
        else:
            try:
                requested = int(limit.expression.this)
                if requested > max_rows:
                    tree.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))
            except (AttributeError, ValueError):
                tree.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))

    return GuardResult(True, sql=tree.sql(dialect=dialect))


def _is_bare_aggregate(tree: exp.Expression) -> bool:
    """True for queries that can only return one row (SELECT COUNT(*) ...),
    where forcing a LIMIT would be noise."""
    if not isinstance(tree, exp.Select):
        return False
    if tree.args.get("group"):
        return False
    selects = tree.expressions
    if not selects:
        return False
    for item in selects:
        node = item.unalias() if hasattr(item, "unalias") else item
        if not isinstance(node, (exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)):
            return False
    return True


def transpile(sql: str, to: str = "snowflake") -> str:
    """Port a validated Postgres query to another dialect.

    Here for the Snowflake migration you have in mind: it turns dialect
    differences into a mechanical step rather than a rewrite. Check the output
    before trusting it -- ILIKE and date arithmetic are the usual sticking
    points.
    """
    return sqlglot.transpile(sql, read="postgres", write=to)[0]
