"""Builds the dbt staging layer on a tiny bronze data set and checks the typed output.

The bronze input is made by the real download -> bronze code path, fed by a fake SEC server,
so this test also guards the contract between ingestion and dbt. It never contacts SEC.gov.
"""

from __future__ import annotations

import io
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import duckdb
import httpx
import pytest

from deallens.ingestion.sec import fsds
from deallens.ingestion.sec.client import SecClient

dbt_main = pytest.importorskip("dbt.cli.main", reason="install the 'transform' extra")

PROJECT_DIR = Path(__file__).resolve().parents[2] / "transform" / "dbt"
ADSH = "0000000001-24-000001"

# Column order of sub.txt per the FSDS technical documentation.
SUB_COLUMNS = (  # noqa: SIM905 - one string reads closer to the documentation than 36 items
    "adsh cik name sic countryba stprba cityba zipba bas1 bas2 baph countryma stprma cityma "
    "zipma mas1 mas2 countryinc stprinc ein former changed afs wksi fye form period fy fp filed "
    "accepted prevrpt detail instance nciks aciks"
).split()
SUB_ROW = {
    "adsh": ADSH, "cik": "1", "name": "ACME SOFTWARE INC", "sic": "7372", "countryba": "US",
    "afs": "1-LAF", "wksi": "0", "fye": "1231", "form": "10-K", "period": "20231231",
    "fy": "2023", "fp": "FY", "filed": "20240215", "accepted": "2024-02-15 16:05:00.0",
    "prevrpt": "0", "detail": "1", "instance": "acme-20231231_htm.xml", "nciks": "1",
}  # fmt: skip

NUM_HEADER = "adsh\ttag\tversion\tddate\tqtrs\tuom\tsegments\tcoreg\tvalue\tfootnote\n"
NUM_ROWS = [
    # Larger than an 18-digit decimal can hold: must survive exactly.
    f"{ADSH}\tRevenues\tus-gaap/2023\t20231231\t4\tUSD\t\t\t123456789012345678.1234\t\n",
    f"{ADSH}\tAssets\tus-gaap/2023\t20231231\t0\tUSD\t\t\t5000000.0000\t\n",
    f"{ADSH}\tRevenues\tus-gaap/2023\t20231231\t4\tUSD\tProductOrService=Cloud;\t\t700.0000\t\n",
]


def sample_files(num_rows: list[str]) -> dict[str, str]:
    sub = "\t".join(SUB_COLUMNS) + "\n" + "\t".join(SUB_ROW.get(c, "") for c in SUB_COLUMNS)
    return {
        "sub.txt": sub + "\n",
        "num.txt": NUM_HEADER + "".join(num_rows),
        "tag.txt": "tag\tversion\tcustom\tabstract\tdatatype\tiord\tcrdr\ttlabel\tdoc\n"
        "Revenues\tus-gaap/2023\t0\t0\tmonetary\tD\tC\tRevenues\tAmount of revenue\n"
        "Assets\tus-gaap/2023\t0\t0\tmonetary\tI\tD\tAssets\tSum of assets\n",
        "pre.txt": "adsh\treport\tline\tstmt\tinpth\trfile\ttag\tversion\tplabel\tnegating\n"
        f"{ADSH}\t2\t1\tBS\t0\tH\tAssets\tus-gaap/2023\tTotal assets\t0\n"
        f"{ADSH}\t4\t1\tIS\t0\tH\tRevenues\tus-gaap/2023\tRevenue\t0\n",
    }


def land_sample(data_dir: Path, files: dict[str, str]) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=buf.getvalue()))
    quarter = fsds.Quarter.parse("2024q1")
    with SecClient("DealLens Test test@example.com", transport=transport) as client:
        fsds.download_quarter(client, quarter, data_dir)
    fsds.land_bronze(quarter, data_dir)


def dbt_build(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Run `dbt build` on data_dir and return each node's status, keyed by node name."""
    monkeypatch.setenv("DEALLENS_DATA_DIR", data_dir.as_posix())
    (data_dir / "warehouse").mkdir(exist_ok=True)
    result = dbt_main.dbtRunner().invoke(
        [
            "build",
            "--project-dir", str(PROJECT_DIR),
            "--profiles-dir", str(PROJECT_DIR),
            "--target-path", str(data_dir / "dbt_target"),
            "--log-path", str(data_dir / "dbt_logs"),
        ]
    )  # fmt: skip
    assert result.exception is None, result.exception
    return {r.node.name: str(r.status) for r in result.result.results}


def test_staging_builds_and_types_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    land_sample(tmp_path, sample_files(NUM_ROWS))
    statuses = dbt_build(tmp_path, monkeypatch)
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
    land_sample(tmp_path, sample_files([*NUM_ROWS, NUM_ROWS[1]]))
    statuses = dbt_build(tmp_path, monkeypatch)
    failed = {name for name, status in statuses.items() if status in {"fail", "error"}}
    assert len(failed) == 1, statuses
    assert failed.pop().startswith("unique_combination_stg_sec_fsds__facts")
