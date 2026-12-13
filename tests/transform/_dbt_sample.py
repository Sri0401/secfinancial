"""Helpers shared by the dbt tests: land a tiny FSDS quarter as bronze, then run `dbt build`.

The bronze input is made by the real download -> bronze code path, fed by a fake SEC server,
so these tests also guard the contract between ingestion and dbt. They never contact SEC.gov.
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from deallens.ingestion.sec import fsds
from deallens.ingestion.sec.client import SecClient

PROJECT_DIR = Path(__file__).resolve().parents[2] / "transform" / "dbt"

# Column order of sub.txt per the FSDS technical documentation.
SUB_COLUMNS = (  # noqa: SIM905 - one string reads closer to the documentation than 36 items
    "adsh cik name sic countryba stprba cityba zipba bas1 bas2 baph countryma stprma cityma "
    "zipma mas1 mas2 countryinc stprinc ein former changed afs wksi fye form period fy fp filed "
    "accepted prevrpt detail instance nciks aciks"
).split()

NUM_HEADER = "adsh\ttag\tversion\tddate\tqtrs\tuom\tsegments\tcoreg\tvalue\tfootnote\n"


def sub_row(
    adsh: str,
    *,
    cik: str = "1",
    name: str = "ACME SOFTWARE INC",
    sic: str = "7372",
    form: str = "10-K",
    period: str = "20231231",
    filed: str = "20240215",
) -> dict[str, str]:
    """A submission (sub.txt row) for an annual report; keyword arguments override defaults."""
    return {
        "adsh": adsh, "cik": cik, "name": name, "sic": sic, "countryba": "US",
        "afs": "1-LAF", "wksi": "0", "fye": period[4:], "form": form, "period": period,
        "fy": period[:4], "fp": "FY", "filed": filed, "accepted": f"{filed[:4]}-{filed[4:6]}-"
        f"{filed[6:]} 16:05:00.0", "prevrpt": "0", "detail": "1",
        "instance": f"x-{period}_htm.xml", "nciks": "1",
    }  # fmt: skip


def num_row(adsh: str, tag: str, ddate: str, qtrs: int, value: str, segments: str = "") -> str:
    """A company-wide (unless segments is given) USD fact as a num.txt line."""
    return f"{adsh}\t{tag}\tus-gaap/2023\t{ddate}\t{qtrs}\tUSD\t{segments}\t\t{value}\t\n"


def sample_files(sub_rows: list[dict[str, str]], num_rows: list[str]) -> dict[str, str]:
    sub = "\t".join(SUB_COLUMNS) + "\n"
    sub += "".join("\t".join(row.get(c, "") for c in SUB_COLUMNS) + "\n" for row in sub_rows)
    adsh = sub_rows[0]["adsh"]
    return {
        "sub.txt": sub,
        "num.txt": NUM_HEADER + "".join(num_rows),
        "tag.txt": "tag\tversion\tcustom\tabstract\tdatatype\tiord\tcrdr\ttlabel\tdoc\n"
        "Revenues\tus-gaap/2023\t0\t0\tmonetary\tD\tC\tRevenues\tAmount of revenue\n"
        "Assets\tus-gaap/2023\t0\t0\tmonetary\tI\tD\tAssets\tSum of assets\n",
        "pre.txt": "adsh\treport\tline\tstmt\tinpth\trfile\ttag\tversion\tplabel\tnegating\n"
        f"{adsh}\t2\t1\tBS\t0\tH\tAssets\tus-gaap/2023\tTotal assets\t0\n"
        f"{adsh}\t4\t1\tIS\t0\tH\tRevenues\tus-gaap/2023\tRevenue\t0\n",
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


def dbt_build(
    dbt_main: Any,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    dbt_vars: dict[str, int] | None = None,
) -> dict[str, str]:
    """Run `dbt build` on data_dir and return each node's status, keyed by node name.

    dbt_vars override the vars in dbt_project.yml.
    """
    monkeypatch.setenv("DEALLENS_DATA_DIR", data_dir.as_posix())
    (data_dir / "warehouse").mkdir(exist_ok=True)
    result = dbt_main.dbtRunner().invoke(
        [
            "build",
            "--project-dir", str(PROJECT_DIR),
            "--profiles-dir", str(PROJECT_DIR),
            "--target-path", str(data_dir / "dbt_target"),
            "--log-path", str(data_dir / "dbt_logs"),
            "--vars", json.dumps(dbt_vars or {}),
        ]
    )  # fmt: skip
    assert result.exception is None, result.exception
    return {r.node.name: str(r.status) for r in result.result.results}
