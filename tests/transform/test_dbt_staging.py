"""Builds the dbt project on a tiny bronze data set and checks the typed staging output."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
from _dbt_sample import dbt_build, land_sample, sample_files, sub_row

from deallens.ingestion.sec import fsds

dbt_main = pytest.importorskip("dbt.cli.main", reason="install the 'transform' extra")

ADSH = "0000000001-24-000001"
SUB_ROWS = [sub_row(ADSH)]
NUM_ROWS = [
    # Larger than an 18-digit decimal can hold: must survive exactly.
    f"{ADSH}\tRevenues\tus-gaap/2023\t20231231\t4\tUSD\t\t\t123456789012345678.1234\t\n",
    f"{ADSH}\tAssets\tus-gaap/2023\t20231231\t0\tUSD\t\t\t5000000.0000\t\n",
    f"{ADSH}\tRevenues\tus-gaap/2023\t20231231\t4\tUSD\tProductOrService=Cloud;\t\t700.0000\t\n",
]


def test_staging_builds_and_types_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    land_sample(tmp_path, sample_files(SUB_ROWS, NUM_ROWS))
    statuses = dbt_build(dbt_main, tmp_path, monkeypatch)
    assert set(statuses.values()) <= {"success", "pass"}, statuses

    # Same configuration as dbt-duckdb's own connection, which stays open in this process.
    con = duckdb.connect(str(tmp_path / "warehouse" / "deallens.duckdb"))
    sub = con.execute(
        "select cik, sic_code, fiscal_year, period_end_date, filed_date, was_amended, source_url "
        "from staging.stg_sec_fsds__submissions"
    ).fetchall()
    assert sub == [
        (1, 7372, 2023, date(2023, 12, 31), date(2024, 2, 15), False, fsds.Quarter(2024, 1).url)
    ]

    [(revenue,)] = con.execute(
        "select value from staging.stg_sec_fsds__facts where tag = 'Revenues' and segments is null"
    ).fetchall()
    assert revenue == Decimal("123456789012345678.1234")

    [(n_sectors,)] = con.execute("select count(*) from reference.sic_scope").fetchall()
    assert n_sectors == 4


def test_duplicate_fact_fails_the_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    land_sample(tmp_path, sample_files(SUB_ROWS, [*NUM_ROWS, NUM_ROWS[1]]))
    statuses = dbt_build(dbt_main, tmp_path, monkeypatch)
    failed = {name for name, status in statuses.items() if status in {"fail", "error"}}
    assert len(failed) == 1, statuses
    assert failed.pop().startswith("unique_combination_stg_sec_fsds__facts")
