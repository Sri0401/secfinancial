"""SEC EDGAR 10-K documents: download the full text of the filings in the screening universe.

Which:   the dbt mart marts.screening_filings (one original 10-K per company and fiscal year).
Source:  https://data.sec.gov/submissions/CIK##########.json gives each filing's main document;
         the document itself comes from https://www.sec.gov/Archives/edgar/data/.
         (https://www.sec.gov/edgar/sec-api-documentation)
Terms:   "EDGAR public filing content [is] free to access and reuse" (SEC webmaster FAQ,
         https://www.sec.gov/about/webmaster-frequently-asked-questions), under the SEC website
         policy, https://www.sec.gov/privacy. Checked 2026-12-11.

Documents are stored gzipped, exactly as filed, at data/raw/sec_10k/<cik>/<accession>.htm.gz,
each with a provenance manifest. Runs can be repeated: verified documents are skipped, so a
rerun retries only what is missing.

Usage (after `dbt build`, from the repository root):
    deallens-10k                              # every filing in marts.screening_filings
    deallens-10k --limit 5                    # the first 5 only
    deallens-10k --accession 0000950170-24-087843
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sys
import zlib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import groupby
from pathlib import Path
from typing import Any

import duckdb
import httpx

from deallens.config import Settings
from deallens.ingestion.sec.client import SecClient, SecPolicyError
from deallens.ingestion.sec.fsds import TERMS as SEC_TERMS

SUBMISSIONS_URL = "https://data.sec.gov/submissions"
ARCHIVES_URL = "https://www.sec.gov/Archives/edgar/data"
TERMS = {
    **SEC_TERMS,
    "dataset_page": "https://www.sec.gov/edgar/sec-api-documentation",
    "reuse_url": "https://www.sec.gov/about/webmaster-frequently-asked-questions",
    "terms_verified": "2026-12-11",
    "citation": "Source: U.S. Securities and Exchange Commission, EDGAR filings.",
}
# The SEC is refusing or throttling us even after backoff: stop rather than keep asking.
_STOP_STATUSES = {403, 429}
# A complete 10-K is hundreds of kilobytes; anything this small is an error page or a stub.
_MIN_BYTES = 20_000
_HTML = re.compile(rb"<html[\s>]", re.IGNORECASE)


class FilingError(ValueError):
    """One filing could not be found or its document is not a usable 10-K."""


@dataclass(frozen=True)
class Filing:
    cik: int
    accession_number: str
    company_name: str
    sector_key: str
    fiscal_year: int
    filed_date: date


def filings_to_download(warehouse: Path) -> list[Filing]:
    """The filings listed in marts.screening_filings, ordered by company and year."""
    if not warehouse.is_file():
        raise FileNotFoundError(f"{warehouse} does not exist: run `dbt build` first")
    with duckdb.connect(str(warehouse), read_only=True) as con:
        rows = con.execute(
            "select cik, accession_number, company_name, sector_key, fiscal_year, filed_date "
            "from marts.screening_filings order by cik, fiscal_year"
        ).fetchall()
    return [Filing(*row) for row in rows]


def document_path(data_dir: Path, filing: Filing) -> Path:
    name = f"{filing.accession_number}.htm.gz"
    return data_dir / "raw" / "sec_10k" / str(filing.cik) / name


def manifest_path(document: Path) -> Path:
    return document.with_name(document.name.removesuffix(".htm.gz") + ".manifest.json")


def is_downloaded(document: Path) -> bool:
    """True when the document is on disk and matches the checksum in its manifest."""
    manifest = manifest_path(document)
    if not (document.is_file() and manifest.is_file()):
        return False
    try:
        expected = json.loads(manifest.read_text(encoding="utf-8")).get("sha256")
        return bool(hashlib.sha256(gzip.decompress(document.read_bytes())).hexdigest() == expected)
    except (OSError, EOFError, ValueError, zlib.error):
        return False  # a damaged file or manifest: download it again


def find_main_documents(client: SecClient, cik: int, filings: Iterable[Filing]) -> dict[str, str]:
    """Map accession number -> file name of the main document, for one company's 10-Ks.

    The submissions API returns a company's most recent filings directly and lists older ones
    in extra files, each covering a date range. Only the extra files needed are fetched.
    """
    wanted = {f.accession_number: f for f in filings}
    data = json.loads(client.get_bytes(f"{SUBMISSIONS_URL}/CIK{cik:010d}.json"))
    found = _main_documents(data["filings"]["recent"], wanted)
    for extra in data["filings"]["files"]:
        first, last = date.fromisoformat(extra["filingFrom"]), date.fromisoformat(extra["filingTo"])
        if any(first <= f.filed_date <= last for a, f in wanted.items() if a not in found):
            page = json.loads(client.get_bytes(f"{SUBMISSIONS_URL}/{extra['name']}"))
            found |= _main_documents(page, wanted)
    return found


def _main_documents(page: dict[str, Any], wanted: Iterable[str]) -> dict[str, str]:
    columns = zip(page["accessionNumber"], page["form"], page["primaryDocument"], strict=True)
    keep = set(wanted)
    return {acc: doc for acc, form, doc in columns if acc in keep and form == "10-K" and doc}


def download_document(client: SecClient, filing: Filing, document_name: str, target: Path) -> int:
    """Download one 10-K's main document; returns its uncompressed size in bytes."""
    folder = filing.accession_number.replace("-", "")
    url = f"{ARCHIVES_URL}/{filing.cik}/{folder}/{document_name}"
    content = client.get_bytes(url)
    if len(content) < _MIN_BYTES or not _HTML.search(content):
        raise FilingError(f"{url} is not a full HTML document ({len(content):,} bytes)")

    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    partial.write_bytes(gzip.compress(content, mtime=0))
    partial.replace(target)
    manifest = {
        "dataset": "sec_edgar_10k",
        "cik": filing.cik,
        "company_name": filing.company_name,
        "sector_key": filing.sector_key,
        "accession_number": filing.accession_number,
        "fiscal_year": filing.fiscal_year,
        "filed_date": filing.filed_date.isoformat(),
        "source_url": url,
        "retrieved_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        **TERMS,
    }
    # Written last: a document without a manifest counts as not downloaded.
    manifest_path(target).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return len(content)


def download_filings(client: SecClient, filings: list[Filing], data_dir: Path) -> dict[str, str]:
    """Download every filing not already on disk. Returns the failures: accession -> reason.

    One bad filing does not stop the run, but the SEC refusing access (403 or 429) does.
    """
    missing = [f for f in filings if not is_downloaded(document_path(data_dir, f))]
    print(f"{len(filings)} filings, {len(filings) - len(missing)} already downloaded", flush=True)

    failures: dict[str, str] = {}
    n_done = 0
    for cik, group in groupby(sorted(missing, key=lambda f: f.cik), key=lambda f: f.cik):
        company = list(group)
        try:
            names = find_main_documents(client, cik, company)
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            _stop_if_refused(exc)
            failures |= {f.accession_number: f"filing list: {_reason(exc)}" for f in company}
            continue
        for filing in company:
            n_done += 1
            label = f"[{n_done}/{len(missing)}] {filing.company_name} FY{filing.fiscal_year}"
            try:
                if filing.accession_number not in names:
                    raise FilingError("not listed as a 10-K by the submissions API")
                size = download_document(
                    client,
                    filing,
                    names[filing.accession_number],
                    document_path(data_dir, filing),
                )
            except (httpx.HTTPError, FilingError) as exc:
                _stop_if_refused(exc)
                failures[filing.accession_number] = _reason(exc)
                print(f"{label}: FAILED, {_reason(exc)}", file=sys.stderr, flush=True)
            else:
                print(f"{label}: {size / 1e6:.1f} MB", flush=True)
    return failures


def _reason(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


def _stop_if_refused(exc: Exception) -> None:
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in _STOP_STATUSES:
        raise exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="deallens-10k", description=__doc__.split("\n")[0])
    parser.add_argument("--limit", type=int, help="download at most this many filings")
    parser.add_argument("--accession", action="append", help="only this filing (repeatable)")
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    try:
        filings = filings_to_download(settings.data_dir / "warehouse" / "deallens.duckdb")
    except FileNotFoundError as exc:
        print(exc, file=sys.stderr)
        return 2
    if args.accession:
        unknown = set(args.accession) - {f.accession_number for f in filings}
        if unknown:
            print(f"Not in marts.screening_filings: {sorted(unknown)}", file=sys.stderr)
            return 2
        filings = [f for f in filings if f.accession_number in args.accession]
    if args.limit is not None:
        filings = filings[: args.limit]

    try:
        client = SecClient(settings.sec_user_agent, settings.sec_max_rps)
    except SecPolicyError as exc:
        print(f"Refusing to contact SEC.gov: {exc}", file=sys.stderr)
        return 2
    with client:
        try:
            failures = download_filings(client, filings, settings.data_dir)
        except httpx.HTTPStatusError as exc:
            print(f"Stopped: SEC.gov is refusing requests ({exc}). Wait before retrying.",
                  file=sys.stderr)  # fmt: skip
            return 3
    for accession, reason in failures.items():
        print(f"failed: {accession}: {reason}", file=sys.stderr)
    print(f"{len(filings) - len(failures)} of {len(filings)} filings on disk", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
