"""Build the local search index: 10-K passages with a BM25 index and their embeddings.

Reads:   data/silver/sec_10k_chunks/strategy=<s>/*.parquet           (see deallens-chunks)
         data/silver/sec_10k_embeddings/model=<m>/strategy=<s>/*.parquet (see deallens-embed)
Writes:  data/index/passages.duckdb, with for each chunking strategy <s>:
             passages_<s>             the passages, with a full-text (BM25) index on context + text
             embeddings_<s>__<model>  one vector per passage, for each model embedded

A model is included only once every passage of the strategy has its vector. DuckDB is the
search store for now; Postgres + pgvector is added later as a variant in experiment E4
(see docs/adr/0002-local-search-index.md).

Usage:
    deallens-index
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from deallens.config import Settings
from deallens.processing import build_chunks
from deallens.retrieval import build_embeddings

STRATEGIES = tuple(build_chunks.STRATEGIES)


def index_path(data_dir: Path) -> Path:
    return data_dir / "index" / "passages.duckdb"


def passages_table(strategy: str) -> str:
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy {strategy!r}; known: {', '.join(STRATEGIES)}")
    return f"passages_{strategy}"


def embeddings_table(strategy: str, model: str) -> str:
    passages_table(strategy)  # validates the strategy
    return f"embeddings_{strategy}__{model_slug(model)}"


def model_slug(model: str) -> str:
    return re.sub(r"[^0-9a-zA-Z]+", "_", model).strip("_").lower()


def embedded_models(data_dir: Path) -> list[str]:
    root = build_embeddings.embeddings_root(data_dir)
    return sorted(p.name.removeprefix("model=") for p in root.glob("model=*") if p.is_dir())


def build(data_dir: Path, models: list[str] | None = None) -> dict[str, list[str]]:
    """Build the index. Returns, per strategy, the models whose vectors it holds."""
    chunks = build_chunks.output_dir(data_dir)
    if not chunks.is_dir():
        raise FileNotFoundError(f"{chunks} does not exist: run `deallens-chunks` first")
    target = index_path(data_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    partial.unlink(missing_ok=True)
    included: dict[str, list[str]] = {}
    with duckdb.connect(partial.as_posix()) as con:
        con.execute("INSTALL fts; LOAD fts")
        for strategy in STRATEGIES:
            add_passages(con, chunks / f"strategy={strategy}", strategy)
            included[strategy] = []
            for model in models or embedded_models(data_dir):
                source = build_embeddings.output_dir(data_dir, model) / f"strategy={strategy}"
                missing = _add_embeddings(con, source, strategy, model)
                if missing == 0:
                    included[strategy].append(model)
                elif models:  # asked for by name: an incomplete model is an error
                    raise RuntimeError(
                        f"{missing:,} {strategy} passages have no {model} vector: "
                        "run `deallens-embed` first"
                    )
                else:
                    print(f"skipped {model} for {strategy}: {missing:,} passages not embedded")
        con.execute(
            "CREATE TABLE index_info AS SELECT ? AS built_at, ? AS models",
            [datetime.now(UTC).isoformat(timespec="seconds"), str(included)],
        )
    os.replace(partial, target)  # searches never see a half-built index
    for strategy, names in included.items():
        print(f"{strategy}: BM25 + vectors from {', '.join(names) or 'no model'}")
    return included


def add_passages(con: duckdb.DuckDBPyConnection, source: Path, strategy: str) -> None:
    """Add one strategy's passages and their BM25 index."""
    table = passages_table(strategy)
    con.execute(
        f"CREATE TABLE {table} AS SELECT * FROM read_parquet(?) ORDER BY chunk_id",
        [(source / "*.parquet").as_posix()],
    )
    con.execute(f"ALTER TABLE {table} ADD PRIMARY KEY (chunk_id)")
    # Context carries company, year, Item and heading, so a query naming them can match.
    con.execute(
        f"PRAGMA create_fts_index('{table}', 'chunk_id', 'context', 'text', "
        "stemmer = 'porter', stopwords = 'english', strip_accents = 1, lower = 1)"
    )


def _add_embeddings(con: duckdb.DuckDBPyConnection, source: Path, strategy: str, model: str) -> int:
    """Add one model's vectors. Returns how many passages have none (0 when complete)."""
    table, passages = embeddings_table(strategy, model), passages_table(strategy)
    files = sorted(source.glob("*.parquet"))
    if not files:
        return int(con.execute(f"SELECT count(*) FROM {passages}").fetchall()[0][0])
    paths = [f.as_posix() for f in files]
    # Parquet stores the vectors as plain lists; search needs fixed-size FLOAT[dim] arrays.
    dims = con.execute("SELECT DISTINCT len(embedding) FROM read_parquet(?)", [paths]).fetchall()
    if len(dims) != 1:
        raise RuntimeError(f"{model} vectors in {source} differ in length: {sorted(dims)}")
    con.execute(
        f"CREATE TABLE {table} AS SELECT e.chunk_id, e.embedding::FLOAT[{dims[0][0]}] "
        f"AS embedding FROM read_parquet(?) e SEMI JOIN {passages} p USING (chunk_id) "
        "ORDER BY e.chunk_id",
        [paths],
    )
    missing = int(
        con.execute(
            f"SELECT count(*) FROM {passages} p ANTI JOIN {table} e USING (chunk_id)"
        ).fetchall()[0][0]
    )
    if missing:
        con.execute(f"DROP TABLE {table}")
    return missing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="deallens-index", description=__doc__.split("\n")[0])
    parser.add_argument(
        "--model",
        action="append",
        help="embedding model to include; repeat for several (default: every complete one)",
    )
    args = parser.parse_args(argv)
    try:
        build(Settings.from_env().data_dir, args.model)
    except (FileNotFoundError, RuntimeError) as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
