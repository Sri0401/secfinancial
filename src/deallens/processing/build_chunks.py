"""Cut every 10-K section into retrieval passages, one data set per chunking strategy.

Reads:   data/silver/sec_10k_sections/sections.parquet (see deallens-sections)
Writes:  data/silver/sec_10k_chunks/strategy=<name>/cik=<cik>.parquet, one row per passage

Strategies (experiment E1; `section` also serves the parent-document variant via parent_id):
    fixed_512    windows of 512 tokens, 64 overlapping
    fixed_1024   windows of 1,024 tokens, 128 overlapping
    section      whole paragraphs under their headings, at most 512 tokens

Usage:
    deallens-chunks
"""

from __future__ import annotations

import argparse
import shutil
import sys
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any

import duckdb

from deallens.config import Settings
from deallens.processing import build_sections
from deallens.processing.chunks import (
    Chunk,
    fixed_chunks,
    repeat_share,
    section_chunks,
    shingles,
)

ITEM_NAMES = {
    "1": "Business",
    "1A": "Risk Factors",
    "7": "Management's Discussion and Analysis",
    "7A": "Market Risk",
}
STRATEGIES: dict[str, Callable[[str], list[Chunk]]] = {
    "fixed_512": partial(fixed_chunks, size=512, overlap=64),
    "fixed_1024": partial(fixed_chunks, size=1024, overlap=128),
    "section": section_chunks,
}

_COLUMNS = {
    "chunk_id": "VARCHAR PRIMARY KEY",
    "accession_number": "VARCHAR NOT NULL",
    "cik": "INTEGER NOT NULL",
    "company_name": "VARCHAR NOT NULL",
    "sector_key": "VARCHAR NOT NULL",
    "fiscal_year": "INTEGER NOT NULL",
    "item": "VARCHAR NOT NULL",
    "chunk_index": "INTEGER NOT NULL",
    "heading": "VARCHAR NOT NULL",
    "context": "VARCHAR NOT NULL",  # a line saying what the passage is from, to embed with it
    "text": "VARCHAR NOT NULL",
    "n_tokens": "INTEGER NOT NULL",
    "parent_id": "VARCHAR NOT NULL",
    "repeat_share": "DOUBLE",  # NULL when the company's year before is not in the data
    "source_url": "VARCHAR NOT NULL",
}
_SECTION_COLUMNS = (
    "accession_number", "cik", "company_name", "sector_key", "fiscal_year", "item", "text",
    "source_url",
)  # fmt: skip
Section = dict[str, Any]


def output_dir(data_dir: Path) -> Path:
    return data_dir / "silver" / "sec_10k_chunks"


def load_sections(parquet: Path, cik: int) -> list[Section]:
    rows = duckdb.execute(
        f"SELECT {', '.join(_SECTION_COLUMNS)} FROM read_parquet(?) WHERE cik = ? "
        "ORDER BY fiscal_year, item",
        [parquet.as_posix(), cik],
    ).fetchall()
    return [dict(zip(_SECTION_COLUMNS, row, strict=True)) for row in rows]


def chunk_company(parquet: Path, target: Path, cik: int) -> dict[str, int]:
    """Write one company's passages, in every strategy. Returns the number of passages in each."""
    sections = load_sections(parquet, cik)
    said = {(s["item"], s["fiscal_year"]): shingles(s["text"]) for s in sections}
    counts = {}
    for strategy, split in STRATEGIES.items():
        rows = []
        for section in sections:
            year_before = said.get((section["item"], section["fiscal_year"] - 1))
            rows += [
                _row(strategy, section, i, chunk, year_before)
                for i, chunk in enumerate(split(section["text"]))
            ]
        _write(rows, target / f"strategy={strategy}" / f"cik={cik}.parquet")
        counts[strategy] = len(rows)
    return counts


def _row(
    strategy: str,
    section: Section,
    index: int,
    chunk: Chunk,
    year_before: set[tuple[str, ...]] | None,
) -> list[Any]:
    item, year = section["item"], section["fiscal_year"]
    prefix = f"{section['accession_number']}:{item}:{strategy}"
    context = f"{section['company_name']}, FY{year} 10-K, Item {item} {ITEM_NAMES[item]}"
    if chunk.heading:
        context += f", {chunk.heading}"
    return [
        f"{prefix}:{index}",
        section["accession_number"],
        section["cik"],
        section["company_name"],
        section["sector_key"],
        year,
        item,
        index,
        chunk.heading,
        context,
        chunk.text,
        chunk.n_tokens,
        f"{prefix}:p{chunk.parent}",
        None if year_before is None else repeat_share(chunk.text, year_before),
        section["source_url"],
    ]


def _write(rows: list[list[Any]], target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    columns = ", ".join(f"{name} {kind}" for name, kind in _COLUMNS.items())
    with duckdb.connect() as con:
        con.execute(f"CREATE TABLE chunks ({columns})")
        if rows:
            con.executemany(f"INSERT INTO chunks VALUES ({', '.join('?' * len(_COLUMNS))})", rows)
        con.execute(f"COPY chunks TO '{target.as_posix()}' (FORMAT parquet, COMPRESSION zstd)")


def build(data_dir: Path, workers: int | None = None) -> dict[str, int]:
    """Chunk every company's sections. Returns the number of passages per strategy."""
    parquet = build_sections.output_path(data_dir)
    if not parquet.is_file():
        raise FileNotFoundError(f"{parquet} does not exist: run `deallens-sections` first")
    ciks = [
        row[0]
        for row in duckdb.execute(
            "SELECT DISTINCT cik FROM read_parquet(?) ORDER BY cik", [parquet.as_posix()]
        ).fetchall()
    ]
    # Built to one side and swapped in, so a failed run never leaves half a data set behind.
    target = output_dir(data_dir)
    staging = target.with_name(target.name + ".part")
    shutil.rmtree(staging, ignore_errors=True)
    totals = dict.fromkeys(STRATEGIES, 0)
    with ProcessPoolExecutor(workers) as pool:
        for counts in pool.map(partial(chunk_company, parquet, staging), ciks):
            for strategy, n in counts.items():
                totals[strategy] += n
    if target.exists():
        shutil.rmtree(target)
    staging.rename(target)
    print(f"{len(ciks)} companies; passages per strategy: {totals}", flush=True)
    return totals


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="deallens-chunks", description=__doc__.split("\n")[0])
    parser.add_argument("--workers", type=int, help="processes to use (default: one per CPU)")
    args = parser.parse_args(argv)
    try:
        build(Settings.from_env().data_dir, args.workers)
    except FileNotFoundError as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
