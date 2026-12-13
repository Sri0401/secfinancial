"""Split every downloaded 10-K into sections and save them as one Parquet file.

Reads:   data/raw/sec_10k/<cik>/<accession>.htm.gz and its manifest (see deallens-10k)
Writes:  data/silver/sec_10k_sections/sections.parquet, one row per filing and Item

Usage:
    deallens-sections
"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import duckdb

from deallens.config import Settings
from deallens.ingestion.sec.tenk import manifest_path
from deallens.processing.sections import (
    TARGET_ITEMS,
    html_to_blocks,
    split_sections,
)

# Every 10-K has these; 7A may be absent (smaller companies need not give it).
REQUIRED_ITEMS = ("1", "1A", "7")

_COLUMNS = {
    "accession_number": "VARCHAR NOT NULL",
    "cik": "INTEGER NOT NULL",
    "company_name": "VARCHAR NOT NULL",
    "sector_key": "VARCHAR NOT NULL",
    "fiscal_year": "INTEGER NOT NULL",
    "filed_date": "DATE NOT NULL",
    "item": "VARCHAR NOT NULL",
    "heading": "VARCHAR NOT NULL",
    "text": "VARCHAR NOT NULL",
    "n_chars": "INTEGER NOT NULL",
    "found_by": "VARCHAR NOT NULL",
    "source_url": "VARCHAR NOT NULL",
    "source_sha256": "VARCHAR NOT NULL",
}
_FROM_MANIFEST = (
    "accession_number", "cik", "company_name", "sector_key", "fiscal_year", "filed_date",
    "source_url",
)  # fmt: skip


def output_path(data_dir: Path) -> Path:
    return data_dir / "silver" / "sec_10k_sections" / "sections.parquet"


def section_rows(document: Path) -> list[dict[str, Any]]:
    """One row per Item found in a downloaded 10-K."""
    manifest = json.loads(manifest_path(document).read_text(encoding="utf-8"))
    sections = split_sections(html_to_blocks(gzip.decompress(document.read_bytes())))
    return [
        {
            **{column: manifest[column] for column in _FROM_MANIFEST},
            "item": section.item,
            "heading": section.heading[:250],
            "text": section.text,
            "n_chars": len(section.text),
            "found_by": section.found_by,
            "source_sha256": manifest["sha256"],
        }
        for section in sections.values()
    ]


def write_parquet(rows: list[dict[str, Any]], target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    columns = ", ".join(f"{name} {kind}" for name, kind in _COLUMNS.items())
    with duckdb.connect() as con:
        con.execute(f"CREATE TABLE sections ({columns}, PRIMARY KEY (accession_number, item))")
        if rows:
            con.executemany(
                f"INSERT INTO sections VALUES ({', '.join('?' for _ in _COLUMNS)})",
                [[row[name] for name in _COLUMNS] for row in rows],
            )
        con.execute(
            f"COPY (SELECT * FROM sections ORDER BY cik, fiscal_year, item) "
            f"TO '{partial.as_posix()}' (FORMAT parquet, COMPRESSION zstd)"
        )
    partial.replace(target)


def build(data_dir: Path, workers: int | None = None) -> list[str]:
    """Split every downloaded 10-K. Returns a message for each filing missing a required Item."""
    documents = sorted((data_dir / "raw" / "sec_10k").glob("*/*.htm.gz"))
    rows: list[dict[str, Any]] = []
    problems: list[str] = []
    n_found = dict.fromkeys(TARGET_ITEMS, 0)
    with ProcessPoolExecutor(workers) as pool:
        for document, found in zip(
            documents, pool.map(section_rows, documents, chunksize=8), strict=True
        ):
            rows += found
            items = {row["item"] for row in found}
            for item in items:
                n_found[item] += 1
            if missing := [item for item in REQUIRED_ITEMS if item not in items]:
                problems.append(f"{document.name}: no Item {', '.join(missing)}")
    write_parquet(rows, output_path(data_dir))
    print(f"{len(documents)} filings; found per Item: {n_found}", flush=True)
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="deallens-sections", description=__doc__.split("\n")[0])
    parser.add_argument("--workers", type=int, help="processes to use (default: one per CPU)")
    args = parser.parse_args(argv)

    problems = build(Settings.from_env().data_dir, args.workers)
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
