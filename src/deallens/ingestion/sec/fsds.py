"""SEC Financial Statement Data Sets (FSDS): download quarterly zips, land them as bronze Parquet.

Source:  https://www.sec.gov/data/financial-statement-data-sets  (2009q1 onward, quarterly)
Format:  each zip holds sub.txt, num.txt, tag.txt and pre.txt: UTF-8, tab-delimited,
         first line = lowercase column names (SEC technical documentation, checked 2026-12-08).
         Fields that contain tabs or quotes are wrapped in double quotes, with inner quotes
         doubled (e.g. num.segments, tag.doc, pre.plabel): found in the 2022q4 data.
Terms:   SEC website policy, https://www.sec.gov/privacy ("Website Dissemination").

Every downloaded zip gets a provenance manifest (source URL, retrieval time, SHA-256, terms),
so any number DealLens reports can be traced back to the exact file it came from.

Usage:
    deallens-fsds download --start 2019q1 --end 2025q4
    deallens-fsds bronze   --start 2019q1 --end 2025q4
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tempfile
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from deallens.config import Settings
from deallens.ingestion.sec.client import SecClient, SecPolicyError

BASE_URL = "https://www.sec.gov/files/dera/data/financial-statement-data-sets"
TABLES = ("sub", "num", "tag", "pre")
FIRST_QUARTER = (2009, 1)
TERMS = {
    "provider": "U.S. Securities and Exchange Commission",
    "dataset_page": "https://www.sec.gov/data/financial-statement-data-sets",
    "terms_url": "https://www.sec.gov/privacy",
    "fair_access_url": "https://www.sec.gov/os/accessing-edgar-data",
    "terms_verified": "2026-12-08",
    "citation": "Source: U.S. Securities and Exchange Commission, Financial Statement Data Sets.",
}
_QUARTER = re.compile(r"^(\d{4})q([1-4])$")


@dataclass(frozen=True, order=True)
class Quarter:
    year: int
    q: int

    @classmethod
    def parse(cls, text: str) -> Quarter:
        m = _QUARTER.match(text.strip().lower())
        if not m:
            raise ValueError(f"Quarter must look like 2024q1, got {text!r}")
        quarter = cls(int(m.group(1)), int(m.group(2)))
        if (quarter.year, quarter.q) < FIRST_QUARTER:
            raise ValueError("FSDS starts at 2009q1")
        return quarter

    def next(self) -> Quarter:
        return Quarter(self.year + 1, 1) if self.q == 4 else Quarter(self.year, self.q + 1)

    def __str__(self) -> str:
        return f"{self.year}q{self.q}"

    @property
    def url(self) -> str:
        return f"{BASE_URL}/{self}.zip"


def quarter_range(start: str, end: str) -> Iterator[Quarter]:
    first, last = Quarter.parse(start), Quarter.parse(end)
    if last < first:
        raise ValueError("end quarter is before start quarter")
    current = first
    while current <= last:
        yield current
        current = current.next()


def raw_dir(data_dir: Path) -> Path:
    return data_dir / "raw" / "sec_fsds"


def bronze_dir(data_dir: Path) -> Path:
    return data_dir / "bronze" / "sec_fsds"


def download_quarter(client: SecClient, quarter: Quarter, data_dir: Path) -> Path:
    """Download one quarterly zip (skipped if already present and verified)."""
    target = raw_dir(data_dir) / f"{quarter}.zip"
    manifest_path = target.with_suffix(".manifest.json")
    if target.exists() and manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("sha256") == _sha256(target):
            print(f"{quarter}: already downloaded, skipping", flush=True)
            return target

    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".zip.part")
    digest = hashlib.sha256()
    size = 0
    with client.stream(quarter.url) as response, partial.open("wb") as fh:
        for chunk in response.iter_bytes(chunk_size=1 << 20):
            fh.write(chunk)
            digest.update(chunk)
            size += len(chunk)

    members = _validate_zip(partial)
    partial.replace(target)
    manifest_path.write_text(
        json.dumps(
            {
                "dataset": "sec_financial_statement_data_sets",
                "quarter": str(quarter),
                "source_url": quarter.url,
                "retrieved_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "bytes": size,
                "sha256": digest.hexdigest(),
                "members": members,
                **TERMS,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"{quarter}: downloaded {size / 1e6:.1f} MB", flush=True)
    return target


def _validate_zip(path: Path) -> dict[str, int]:
    with zipfile.ZipFile(path) as zf:
        bad = zf.testzip()
        if bad is not None:
            raise ValueError(f"{path.name}: corrupt member {bad}")
        sizes = {info.filename: info.file_size for info in zf.infolist()}
    missing = [t for t in TABLES if f"{t}.txt" not in sizes]
    if missing:
        raise ValueError(f"{path.name}: missing {missing}; got {sorted(sizes)}")
    return sizes


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def land_bronze(quarter: Quarter, data_dir: Path) -> dict[str, int]:
    """Convert one quarter's four TSV files to Parquet, unchanged except for lineage columns.

    Bronze keeps every value as text exactly as filed; typing and cleaning happen in dbt staging.
    """
    zip_path = raw_dir(data_dir) / f"{quarter}.zip"
    manifest = json.loads(zip_path.with_suffix(".manifest.json").read_text(encoding="utf-8"))
    counts: dict[str, int] = {}
    con = duckdb.connect()
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(zip_path) as zf:
        for table in TABLES:
            tsv = Path(zf.extract(f"{table}.txt", tmp))
            out = bronze_dir(data_dir) / table / f"quarter={quarter}" / "data.parquet"
            out.parent.mkdir(parents=True, exist_ok=True)
            con.execute(
                f"""
                COPY (
                    SELECT *,
                           ? AS _source_quarter,
                           ? AS _source_url,
                           ? AS _source_sha256,
                           CAST(? AS TIMESTAMP) AS _retrieved_at
                    FROM read_csv(?, delim='\t', header=true, quote='"', escape='"',
                                  all_varchar=true, sample_size=-1)
                ) TO '{out.as_posix()}' (FORMAT parquet, COMPRESSION zstd)
                """,
                [
                    str(quarter),
                    manifest["source_url"],
                    manifest["sha256"],
                    manifest["retrieved_at"],
                    tsv.as_posix(),
                ],
            )
            row = con.execute(f"SELECT count(*) FROM '{out.as_posix()}'").fetchone()
            counts[table] = int(row[0]) if row else 0
    con.close()
    print(f"{quarter}: bronze rows {counts}", flush=True)
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="deallens-fsds", description=__doc__.split("\n")[0])
    parser.add_argument("command", choices=["download", "bronze"])
    parser.add_argument("--start", required=True, help="first quarter, e.g. 2019q1")
    parser.add_argument("--end", required=True, help="last quarter, e.g. 2025q4")
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    quarters = list(quarter_range(args.start, args.end))

    if args.command == "download":
        try:
            client = SecClient(settings.sec_user_agent, settings.sec_max_rps)
        except SecPolicyError as exc:
            print(f"Refusing to contact SEC.gov: {exc}", file=sys.stderr)
            return 2
        with client:
            for quarter in quarters:
                download_quarter(client, quarter, settings.data_dir)
    else:
        for quarter in quarters:
            land_bronze(quarter, settings.data_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
