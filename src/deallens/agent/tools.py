"""The platform's tools, shared by the agent, the REST API and the MCP server.

Numbers come only from the dbt marts and text only from the 10-K search index. Both are opened
read-only.

Reads:   data/warehouse/deallens.duckdb   (see `dbt build`)
         data/index/passages.duckdb       (see deallens-index)
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from deallens.agent import sql_guard
from deallens.retrieval.build_index import index_path
from deallens.retrieval.encoder import TextEncoder
from deallens.retrieval.search import Filters, Hit, Mode, Retriever

MAX_ROWS = 200
MAX_PASSAGES = 20
QUERY_TIMEOUT_S = 10.0
PROFILE_METRICS = (
    "revenue", "revenue_growth_yoy", "revenue_cagr_3y", "gross_margin", "operating_margin",
    "ebitda", "ebitda_margin", "net_income", "free_cash_flow", "fcf_margin", "total_debt",
    "net_debt", "net_debt_to_ebitda",
)  # fmt: skip
_NOT_METRICS = {"cik", "company_name", "sector_key", "fiscal_year", "period_end_date"}

Value = str | int | float | bool | None


class ToolError(ValueError):
    """A tool was called with something it cannot answer. Safe to show to the caller."""


@dataclass(frozen=True)
class Table:
    sql: str  # the statement that ran, so every number can be reproduced
    columns: list[str]
    rows: list[list[Value]]
    truncated: bool  # more rows matched than were returned


def warehouse_path(data_dir: Path) -> Path:
    return data_dir / "warehouse" / "deallens.duckdb"


class Platform:
    """Safe to share between threads: every call uses its own cursor."""

    def __init__(self, data_dir: Path, encoder: TextEncoder | None = None) -> None:
        warehouse = warehouse_path(data_dir)
        if not warehouse.is_file():
            raise FileNotFoundError(f"{warehouse} does not exist: run `dbt build` first")
        self._data_dir, self._encoder = data_dir, encoder
        self._warehouse = duckdb.connect(
            warehouse.as_posix(),
            read_only=True,
            config={
                "enable_external_access": False,  # no files, no network, no extensions
                "memory_limit": "512MB",
                "threads": 2,
                "lock_configuration": True,  # a query cannot undo the settings above
            },
        )
        self._index: duckdb.DuckDBPyConnection | None = None
        self._index_lock = threading.Lock()

    def close(self) -> None:
        self._warehouse.close()
        if self._index is not None:
            self._index.close()

    @property
    def default_mode(self) -> Mode:
        """Hybrid search needs the embedding model in memory; keyword search does not."""
        return "hybrid" if self._encoder else "bm25"

    # --- numbers -------------------------------------------------------------------------

    def query_financials(self, sql: str, max_rows: int = MAX_ROWS) -> Table:
        """Run one SELECT over the marts, after the guard has checked it."""
        return self._run(sql_guard.check(sql), [], min(max(max_rows, 1), MAX_ROWS))

    def find_company(self, name: str, limit: int = 5) -> list[dict[str, Value]]:
        """Companies whose name contains every word of `name`, shortest name first."""
        words = name.replace(",", " ").replace(".", " ").split()
        if not words:
            raise ToolError("give a company name to look for")
        clauses = " AND ".join(["contains(lower(company_name), lower(?))"] * len(words))
        table = self._run(
            "SELECT cik, company_name, sector_key, first_fiscal_year, last_fiscal_year, "
            "cik IN (SELECT cik FROM marts.screening_universe) AS has_filing_text "
            f"FROM marts.dim_company WHERE {clauses} "
            "ORDER BY NOT starts_with(lower(company_name), lower(?)), length(company_name), cik",
            [*words, words[0]],
            limit,
        )
        return [dict(zip(table.columns, row, strict=True)) for row in table.rows]

    def get_company_profile(self, cik: int) -> dict[str, Any]:
        """A company's details and its main metrics for every fiscal year."""
        company = self._run("SELECT * FROM marts.dim_company WHERE cik = ?", [cik], 1)
        if not company.rows:
            raise ToolError(f"no company with cik {cik}")
        return {
            "company": dict(zip(company.columns, company.rows[0], strict=True)),
            "metrics": self.compare_companies([cik], PROFILE_METRICS),
        }

    def compare_companies(
        self, ciks: Sequence[int], metrics: Sequence[str], fiscal_years: Sequence[int] = ()
    ) -> Table:
        """The same metrics for several companies, one row per company and fiscal year."""
        if not ciks or not metrics:
            raise ToolError("give at least one cik and one metric")
        known = self.metric_names()
        unknown = [m for m in metrics if m not in known]
        if unknown:  # names go into the SQL text, so only existing columns may pass
            raise ToolError(f"unknown metric {', '.join(unknown)}; known: {', '.join(known)}")
        years = "AND list_contains(?, fiscal_year)" if fiscal_years else ""
        return self._run(
            f"SELECT cik, company_name, fiscal_year, {', '.join(metrics)} "
            f"FROM marts.metric_annual WHERE list_contains(?, cik) {years} "
            "ORDER BY company_name, fiscal_year",
            [list(ciks), *([list(fiscal_years)] if fiscal_years else [])],
            MAX_ROWS,
        )

    def metric_names(self) -> list[str]:
        columns = self._run("SELECT * FROM marts.metric_annual", [], 0).columns
        return [c for c in columns if c not in _NOT_METRICS]

    def schema(self) -> str:
        """The marts' tables and columns, as text for a prompt."""
        return "\n".join(
            f"{mart}({', '.join(self._run(f'SELECT * FROM marts.{mart}', [], 0).columns)})"
            for mart in sorted(sql_guard.MARTS)
        )

    def _run(self, sql: str, params: list[Any], max_rows: int) -> Table:
        cursor = self._warehouse.cursor()
        timer = threading.Timer(QUERY_TIMEOUT_S, cursor.interrupt)
        timer.start()
        try:
            cursor.execute("USE marts")  # so that marts can be named without their schema
            cursor.execute(sql, params)
            columns = [d[0] for d in cursor.description or []]
            rows = cursor.fetchmany(max_rows + 1)
        except duckdb.InterruptException as exc:
            raise ToolError(f"the query took longer than {QUERY_TIMEOUT_S:.0f} seconds") from exc
        except duckdb.Error as exc:
            raise ToolError(f"the query failed: {exc}") from exc
        finally:
            timer.cancel()
            cursor.close()
        values = [[_plain(v) for v in row] for row in rows[:max_rows]]
        return Table(sql, columns, values, truncated=len(rows) > max_rows)

    # --- text ----------------------------------------------------------------------------

    def search_filings(
        self,
        query: str,
        k: int = 5,
        ciks: Sequence[int] = (),
        fiscal_years: Sequence[int] = (),
        items: Sequence[str] = (),
        mode: Mode | None = None,
    ) -> list[Hit]:
        """10-K passages matching the query, each with a link to its filing."""
        if not query.strip():
            raise ToolError("give something to search for")
        if mode in ("dense", "hybrid") and self._encoder is None:
            raise ToolError(f"{mode} search is off: the embedding model is not loaded")
        with self._index_lock:
            if self._index is None:
                path = index_path(self._data_dir)
                if not path.is_file():
                    raise FileNotFoundError(f"{path} does not exist: run `deallens-index` first")
                self._index = duckdb.connect(
                    path.as_posix(), read_only=True, config={"memory_limit": "1GB", "threads": 2}
                )
            cursor = self._index.cursor()
        try:
            retriever = Retriever(cursor, "section", self._encoder)
            filters = Filters(tuple(ciks), tuple(fiscal_years), tuple(items))
            k = min(max(k, 1), MAX_PASSAGES)
            return retriever.search(query, mode or self.default_mode, k, filters)
        finally:
            cursor.close()


def _plain(value: Any) -> Value:
    """A value JSON can hold. Whole amounts stay exact integers."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, date):
        return value.isoformat()
    return str(value)
