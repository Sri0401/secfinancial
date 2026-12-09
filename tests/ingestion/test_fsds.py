import io
import json
import zipfile
from pathlib import Path

import duckdb
import httpx
import pytest

from deallens.ingestion.sec import fsds
from deallens.ingestion.sec.client import SecClient

UA = "DealLens Test test@example.com"

# Tiny tab-delimited files with the real FSDS column layout (SEC technical documentation).
SAMPLE = {
    "sub.txt": "adsh\tcik\tname\tsic\tform\tperiod\tfy\tfp\tfiled\n"
    "0000000001-24-000001\t1\tACME SOFTWARE INC\t7372\t10-K\t20231231\t2023\tFY\t20240215\n",
    # Real-world quoting (seen in 2022q4): a quoted segments value that contains tabs.
    "num.txt": "adsh\ttag\tversion\tddate\tqtrs\tuom\tsegments\tcoreg\tvalue\tfootnote\n"
    "0000000001-24-000001\tRevenues\tus-gaap/2023\t20231231\t4\tUSD\t\t\t1000000.0000\t\n"
    "0000000001-24-000001\tGrossProfit\tus-gaap/2023\t20231231\t4\tUSD\t"
    '"InvestmentIdentifier=A\tLoan\t6.25%;"\t\t600000.0000\t\n',
    "tag.txt": "tag\tversion\tcustom\tabstract\tdatatype\tiord\tcrdr\ttlabel\tdoc\n"
    "Revenues\tus-gaap/2023\t0\t0\tmonetary\tD\tC\tRevenues\tAmount of revenue\n",
    # Real-world quoting (seen in 2022q4): inner quotes doubled inside a quoted field.
    "pre.txt": "adsh\treport\tline\tstmt\tinpth\trfile\ttag\tversion\tplabel\tnegating\n"
    "0000000001-24-000001\t4\t1\tIS\t0\tH\tRevenues\tus-gaap/2023\t"
    '"Stock issued under ""at the market"" offering"\t0\n',
}


def make_zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


def fake_sec(payload: bytes, calls: list[str]) -> SecClient:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, content=payload)

    return SecClient(UA, transport=httpx.MockTransport(handler), sleep=lambda _: None)


def test_quarter_range_and_official_url() -> None:
    quarters = [str(q) for q in fsds.quarter_range("2019q3", "2020q2")]
    assert quarters == ["2019q3", "2019q4", "2020q1", "2020q2"]
    assert fsds.Quarter.parse("2024q1").url == (
        "https://www.sec.gov/files/dera/data/financial-statement-data-sets/2024q1.zip"
    )


@pytest.mark.parametrize("bad", ["2024Q5", "2024-q1", "2008q4"])
def test_invalid_quarters_rejected(bad: str) -> None:
    with pytest.raises(ValueError):
        fsds.Quarter.parse(bad)


def test_download_writes_provenance_manifest_and_skips_repeat(tmp_path: Path) -> None:
    calls: list[str] = []
    quarter = fsds.Quarter.parse("2024q1")
    with fake_sec(make_zip(SAMPLE), calls) as client:
        path = fsds.download_quarter(client, quarter, tmp_path)
        fsds.download_quarter(client, quarter, tmp_path)  # already present: no second request

    assert calls == [quarter.url]
    manifest = json.loads(path.with_suffix(".manifest.json").read_text())
    assert manifest["source_url"] == quarter.url
    assert manifest["provider"] == "U.S. Securities and Exchange Commission"
    assert manifest["terms_url"] == "https://www.sec.gov/privacy"
    assert len(manifest["sha256"]) == 64
    assert set(manifest["members"]) == set(SAMPLE)


def test_download_rejects_zip_missing_a_table(tmp_path: Path) -> None:
    incomplete = {k: v for k, v in SAMPLE.items() if k != "pre.txt"}
    with fake_sec(make_zip(incomplete), []) as client, pytest.raises(ValueError, match="pre"):
        fsds.download_quarter(client, fsds.Quarter.parse("2024q1"), tmp_path)
    assert not (tmp_path / "raw" / "sec_fsds" / "2024q1.zip").exists()


def test_bronze_keeps_values_as_filed_with_lineage(tmp_path: Path) -> None:
    quarter = fsds.Quarter.parse("2024q1")
    with fake_sec(make_zip(SAMPLE), []) as client:
        fsds.download_quarter(client, quarter, tmp_path)

    counts = fsds.land_bronze(quarter, tmp_path)
    assert counts == {"sub": 1, "num": 2, "tag": 1, "pre": 1}

    bronze = fsds.bronze_dir(tmp_path)
    con = duckdb.connect()
    [(name, source_url)] = con.execute(
        f"SELECT name, _source_url FROM '{(bronze / 'sub').as_posix()}/*/*.parquet'"
    ).fetchall()
    assert name == "ACME SOFTWARE INC"
    assert source_url == quarter.url

    num = con.execute(
        f"SELECT value, segments FROM '{(bronze / 'num').as_posix()}/*/*.parquet' ORDER BY tag"
    ).fetchall()
    assert num[0] == ("600000.0000", "InvestmentIdentifier=A\tLoan\t6.25%;")  # tabs kept, one field

    [(plabel,)] = con.execute(
        f"SELECT plabel FROM '{(bronze / 'pre').as_posix()}/*/*.parquet'"
    ).fetchall()
    assert plabel == 'Stock issued under "at the market" offering'


def test_download_refuses_without_user_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SEC_USER_AGENT", "")
    assert fsds.main(["download", "--start", "2024q1", "--end", "2024q1"]) == 2
    assert "Refusing to contact SEC.gov" in capsys.readouterr().err
