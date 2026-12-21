"""Check SQL written by a language model before it runs.

The guard parses the statement and allows only what is on its lists: one SELECT, over the marts,
using known functions. Anything it does not recognise is refused. It returns the statement
re-rendered from the parsed tree, so what runs is exactly what was checked.

This is one layer of three. `tools.Platform` also opens the warehouse read-only, with DuckDB's
access to files and the network switched off, and stops queries that run too long.
"""

from __future__ import annotations

from typing import Any

import sqlglot
from sqlglot import exp

MARTS = frozenset(
    {
        "dim_company",
        "fct_financial_facts",
        "metric_annual",
        "screening_universe",
        "screening_filings",
    }
)
MAX_SQL_CHARS = 8_000

_FUNCTIONS: tuple[Any, ...] = (
    exp.AggFunc,  # sum, avg, count, min, max, median, stddev, corr, ...
    exp.Abs, exp.Case, exp.If, exp.Cast, exp.TryCast, exp.Ceil, exp.Coalesce, exp.Concat,
    exp.Exp, exp.Extract, exp.Floor, exp.Greatest, exp.Least, exp.Length, exp.Ln, exp.Lower,
    exp.Nullif, exp.Pow, exp.Round, exp.Sqrt, exp.Substring, exp.Trim, exp.Upper, exp.Year,
    exp.RowNumber, exp.DenseRank, exp.Rank, exp.And, exp.Or,
)  # fmt: skip
_FORBIDDEN: tuple[Any, ...] = (
    exp.DDL, exp.DML, exp.Command, exp.Into, exp.Lock, exp.Parameter, exp.Placeholder,
)  # fmt: skip


class UnsafeSqlError(ValueError):
    """The statement is not one the guard allows. The message says why."""


def check(sql: str) -> str:
    """Return the checked statement, ready to run. Raises UnsafeSqlError if it is not allowed."""
    if len(sql) > MAX_SQL_CHARS:
        raise UnsafeSqlError(f"the statement is longer than {MAX_SQL_CHARS} characters")
    try:
        statements = [s for s in sqlglot.parse(sql, read="duckdb") if s is not None]
    except sqlglot.errors.SqlglotError as exc:
        raise UnsafeSqlError(f"the statement could not be parsed: {exc}") from exc
    if len(statements) != 1:
        raise UnsafeSqlError(f"expected one statement, got {len(statements)}")
    tree: Any = statements[0]
    if not isinstance(tree, (exp.Select, exp.SetOperation)):
        raise UnsafeSqlError(f"only SELECT is allowed, not {tree.key.upper()}")

    for node in tree.walk():
        # A nested SELECT is a Query, which sqlglot also files under DDL/DML-like bases.
        if isinstance(node, _FORBIDDEN) and not isinstance(node, exp.Query):
            raise UnsafeSqlError(f"{node.key.upper()} is not allowed")
        if isinstance(node, exp.Func) and not isinstance(node, _FUNCTIONS):
            name = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
            raise UnsafeSqlError(f"function {name.lower()} is not allowed")
    _check_tables(tree)
    return str(tree.sql(dialect="duckdb"))


def _check_tables(tree: Any) -> None:
    withs = list(tree.find_all(exp.With))
    if len(withs) > 1 or (withs and withs[0].parent is not tree):
        raise UnsafeSqlError("WITH is allowed only once, at the start of the statement")
    if withs and withs[0].args.get("recursive"):
        raise UnsafeSqlError("WITH RECURSIVE is not allowed")
    ctes = list(withs[0].expressions) if withs else []

    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            raise UnsafeSqlError("table functions are not allowed")
        # A CTE sees only those before it. Otherwise `WITH x AS (SELECT * FROM x)` would pass
        # as a CTE here, yet read the catalog's own table x.
        visible = ctes
        for position, cte in enumerate(ctes):
            if _is_inside(table, cte):
                visible = ctes[:position]
                break
        name = table.name.lower()
        if not table.db and not table.catalog and name in {c.alias.lower() for c in visible}:
            continue
        if table.catalog or table.db.lower() not in ("", "marts") or name not in MARTS:
            raise UnsafeSqlError(
                f"table {table.sql(dialect='duckdb')} is not allowed; "
                f"use: {', '.join(sorted(MARTS))}"
            )


def _is_inside(node: Any, container: Any) -> bool:
    while node is not None:
        if node is container:
            return True
        node = node.parent
    return False
