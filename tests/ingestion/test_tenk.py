"""10-K download tests, against a fake SEC server. They never contact SEC.gov."""

from __future__ import annotations

import gzip
import json
from datetime import date
from pathlib import Path

import duckdb
import httpx
import pytest

from deallens.ingestion.sec import tenk
from deallens.ingestion.sec.client import SecClient

UA = "DealLens Test test@example.com"
DOC = b"<?xml version='1.0'?>\n<HTML><body>" + b"annual report " * 2000 + b"</body></HTML>"
FY23 = tenk.Filing(1, "0000000001-24-000001", "ACME", "application_software", 2023,
                   date(2024, 2, 15))  # fmt: skip
FY19 = tenk.Filing(1, "0000000001-20-000001", "ACME", "application_software", 2019,
                   date(2020, 2, 15))  # fmt: skip
OTHER = tenk.Filing(2, "0000000002-24-000001", "OTHER", "medical_devices", 2023,
                    date(2024, 3, 1))  # fmt: skip

SUBMISSIONS = "https://data.sec.gov/submissions"
ARCHIVES = "https://www.sec.gov/Archives/edgar/data"
FY23_URL = f"{ARCHIVES}/1/000000000124000001/acme-20231231.htm"
FY19_URL = f"{ARCHIVES}/1/000000000120000001/acme-20191231.htm"
OTHER_URL = f"{ARCHIVES}/2/000000000224000001/other.htm"


def page(*rows: tuple[str, str, str]) -> dict[str, list[str]]:
    accessions, forms, documents = zip(*rows, strict=True)
    return {
        "accessionNumber": list(accessions),
        "form": list(forms),
        "primaryDocument": list(documents),
    }


def submissions(recent: dict[str, list[str]], *files: dict[str, str]) -> bytes:
    return json.dumps({"filings": {"recent": recent, "files": list(files)}}).encode()


def old_page(name: str, first: str, last: str) -> dict[str, str]:
    return {"name": name, "filingFrom": first, "filingTo": last}


@pytest.fixture
def site() -> dict[str, bytes | int]:
    """What the fake SEC serves: URL -> body, or an error status code."""
    return {
        f"{SUBMISSIONS}/CIK0000000001.json": submissions(
            page(
                ("0000000001-24-000009", "4", "form4.xml"),
                (FY23.accession_number, "10-K", "acme-20231231.htm"),
            ),
            old_page("old-1.json", "2019-01-01", "2021-12-31"),
            old_page("old-2.json", "2001-01-01", "2018-12-31"),
        ),
        f"{SUBMISSIONS}/old-1.json": json.dumps(
            page((FY19.accession_number, "10-K", "acme-20191231.htm"))
        ).encode(),
        f"{SUBMISSIONS}/CIK0000000002.json": submissions(
            page((OTHER.accession_number, "10-K", "other.htm"))
        ),
        FY23_URL: DOC,
        FY19_URL: DOC,
        OTHER_URL: DOC,
    }


def run(
    site: dict[str, bytes | int], filings: list[tenk.Filing], data_dir: Path
) -> tuple[dict[str, str], list[str]]:
    """Run the download; returns (failures, URLs requested)."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        reply = site.get(str(request.url), 404)
        if isinstance(reply, int):
            return httpx.Response(reply)
        return httpx.Response(200, content=reply)

    transport = httpx.MockTransport(handler)
    with SecClient(UA, transport=transport, sleep=lambda _: None) as client:
        return tenk.download_filings(client, filings, data_dir), calls


def test_downloads_recent_and_older_filings_with_manifests(
    tmp_path: Path, site: dict[str, bytes | int]
) -> None:
    failures, calls = run(site, [FY23, FY19], tmp_path)
    assert failures == {}
    # The older filing is found through old-1.json; old-2.json is out of range, so not fetched.
    assert f"{SUBMISSIONS}/old-1.json" in calls
    assert f"{SUBMISSIONS}/old-2.json" not in calls

    document = tenk.document_path(tmp_path, FY23)
    assert gzip.decompress(document.read_bytes()) == DOC
    manifest = json.loads(tenk.manifest_path(document).read_text(encoding="utf-8"))
    assert manifest["source_url"] == FY23_URL
    assert manifest["fiscal_year"] == 2023
    assert manifest["terms_verified"]
    assert not list(tmp_path.rglob("*.part"))


def test_rerun_skips_verified_documents_and_replaces_damaged_ones(
    tmp_path: Path, site: dict[str, bytes | int]
) -> None:
    run(site, [FY23, FY19], tmp_path)
    assert run(site, [FY23, FY19], tmp_path) == ({}, [])

    tenk.document_path(tmp_path, FY23).write_bytes(b"truncated")
    failures, calls = run(site, [FY23, FY19], tmp_path)
    assert failures == {}
    assert FY23_URL in calls and FY19_URL not in calls
    assert tenk.is_downloaded(tenk.document_path(tmp_path, FY23))


@pytest.mark.parametrize("reply", [404, b"<html>error page</html>", b"%PDF" + b"x" * 50_000])
def test_bad_document_is_reported_and_the_rest_still_download(
    tmp_path: Path, site: dict[str, bytes | int], reply: bytes | int
) -> None:
    site[FY23_URL] = reply
    failures, _ = run(site, [FY23, OTHER], tmp_path)
    assert list(failures) == [FY23.accession_number]
    assert not tenk.document_path(tmp_path, FY23).exists()
    assert tenk.is_downloaded(tenk.document_path(tmp_path, OTHER))


def test_filing_that_edgar_does_not_list_as_a_10k_is_reported(
    tmp_path: Path, site: dict[str, bytes | int]
) -> None:
    site[f"{SUBMISSIONS}/CIK0000000002.json"] = submissions(
        page((OTHER.accession_number, "10-K/A", "other.htm"))
    )
    failures, calls = run(site, [OTHER], tmp_path)
    assert "not listed as a 10-K" in failures[OTHER.accession_number]
    assert OTHER_URL not in calls


@pytest.mark.parametrize("url", [f"{SUBMISSIONS}/CIK0000000001.json", FY23_URL])
@pytest.mark.parametrize("status", [403, 429])
def test_run_stops_when_the_sec_refuses_access(
    tmp_path: Path, site: dict[str, bytes | int], url: str, status: int
) -> None:
    site[url] = status
    with pytest.raises(httpx.HTTPStatusError):
        run(site, [FY23, OTHER], tmp_path)
    assert not tenk.document_path(tmp_path, OTHER).exists()


def test_filings_come_from_the_dbt_mart(tmp_path: Path) -> None:
    warehouse = tmp_path / "deallens.duckdb"
    with pytest.raises(FileNotFoundError, match="dbt build"):
        tenk.filings_to_download(warehouse)

    with duckdb.connect(str(warehouse)) as con:
        con.execute("create schema marts")
        con.execute(
            "create table marts.screening_filings as select 1 as cik, "
            "'0000000001-24-000001' as accession_number, 'ACME' as company_name, "
            "'application_software' as sector_key, 2023 as fiscal_year, "
            "date '2024-02-15' as filed_date"
        )
    assert tenk.filings_to_download(warehouse) == [FY23]
