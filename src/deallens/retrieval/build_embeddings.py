"""Embed every 10-K passage with an open embedding model.

Reads:   data/silver/sec_10k_chunks/strategy=<s>/cik=<cik>.parquet (see deallens-chunks)
Writes:  data/silver/sec_10k_embeddings/model=<m>/strategy=<s>/cik=<cik>.parquet
         data/silver/sec_10k_embeddings/model=<m>/_model.json, the model and settings used

Each passage is embedded together with its one-line context. A rerun skips companies whose
passages are unchanged since they were embedded, so the job can be stopped and resumed.

Usage:
    deallens-embed --limit 3                 # try a few companies first
    deallens-embed                           # every strategy, every company
    deallens-embed --strategy section
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sys
import time
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import duckdb

from deallens.config import Settings
from deallens.processing import build_chunks
from deallens.retrieval.encoder import (
    DEFAULT_MODEL,
    MODELS,
    TextEncoder,
    document_text,
    load_encoder,
)


def embeddings_root(data_dir: Path) -> Path:
    return data_dir / "silver" / "sec_10k_embeddings"


def output_dir(data_dir: Path, model: str) -> Path:
    return embeddings_root(data_dir) / f"model={model}"


def fingerprint(doc: str) -> str:
    """Identifies the exact text embedded, so a changed passage is never left stale."""
    return hashlib.md5(doc.encode("utf-8"), usedforsecurity=False).hexdigest()


def _stored(target: Path) -> set[tuple[str, str]]:
    if not target.is_file():
        return set()
    rows = duckdb.execute(
        "SELECT chunk_id, doc_md5 FROM read_parquet(?)", [target.as_posix()]
    ).fetchall()
    return {(chunk_id, md5) for chunk_id, md5 in rows}


def embed_company(encoder: TextEncoder, source: Path, target: Path) -> tuple[int, bool]:
    """Embed one company's passages. Returns (passages, whether anything had to be embedded)."""
    rows = duckdb.execute(
        "SELECT chunk_id, context, text FROM read_parquet(?) ORDER BY chunk_id",
        [source.as_posix()],
    ).fetchall()
    ids = [chunk_id for chunk_id, _, _ in rows]
    docs = [document_text(context, text) for _, context, text in rows]
    hashes = [fingerprint(doc) for doc in docs]
    if _stored(target) == set(zip(ids, hashes, strict=True)):
        return len(rows), False

    vectors: list[list[float]] = encoder.encode_documents(docs).tolist() if docs else []
    tokens = encoder.count_tokens(docs) if docs else []
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".part")
    with duckdb.connect() as con:
        con.execute(
            "CREATE TABLE embeddings (chunk_id VARCHAR PRIMARY KEY, doc_md5 VARCHAR NOT NULL, "
            f"n_model_tokens INTEGER NOT NULL, embedding FLOAT[{encoder.dim}] NOT NULL)"
        )
        if rows:
            con.executemany(
                "INSERT INTO embeddings VALUES (?, ?, ?, ?)",
                list(zip(ids, hashes, tokens, vectors, strict=True)),
            )
        con.execute(f"COPY embeddings TO '{partial.as_posix()}' (FORMAT parquet, COMPRESSION zstd)")
    os.replace(partial, target)  # a stopped run never leaves a half-written file behind
    return len(rows), True


def _write_manifest(target: Path, encoder: TextEncoder) -> None:
    spec = MODELS.get(encoder.name)
    manifest = {
        "model": encoder.name,
        "hf_id": spec.hf_id if spec else None,
        "revision": spec.revision if spec else None,
        "licence": spec.licence if spec else None,
        "dim": encoder.dim,
        "max_tokens": encoder.max_tokens,
        "normalized": True,
        "document_format": "{context}\\n\\n{text}",
        "query_prefix": spec.query_prefix if spec else None,
        "versions": {pkg: _version(pkg) for pkg in ("sentence-transformers", "torch")},
        "device": getattr(encoder, "device", None),
        "python": platform.python_version(),
        "written_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    path = target / "_model.json"
    if path.is_file():
        old = json.loads(path.read_text(encoding="utf-8"))
        if old.get("revision") != manifest["revision"]:
            raise RuntimeError(
                f"{target} was embedded with revision {old.get('revision')}, not "
                f"{manifest['revision']}: delete it to re-embed everything with the new one"
            )
    target.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def _version(package: str) -> str | None:
    try:
        return version(package)
    except PackageNotFoundError:
        return None


def build(
    data_dir: Path,
    encoder: TextEncoder,
    strategies: list[str] | None = None,
    limit: int | None = None,
) -> dict[str, int]:
    """Embed the passages of every strategy. Returns the number of passages per strategy."""
    chunks = build_chunks.output_dir(data_dir)
    if not chunks.is_dir():
        raise FileNotFoundError(f"{chunks} does not exist: run `deallens-chunks` first")
    target = output_dir(data_dir, encoder.name)
    _write_manifest(target, encoder)
    totals = {}
    for strategy in strategies or list(build_chunks.STRATEGIES):
        sources = sorted((chunks / f"strategy={strategy}").glob("cik=*.parquet"))
        if not sources:
            raise FileNotFoundError(f"no passages for strategy {strategy!r} in {chunks}")
        out = target / f"strategy={strategy}"
        if limit is None:  # a full run also drops companies that are no longer in the chunks
            keep = {source.name for source in sources}
            for old in out.glob("cik=*.parquet"):
                if old.name not in keep:
                    old.unlink()
        totals[strategy] = _embed_strategy(encoder, strategy, sources[:limit], out)
    return totals


def _embed_strategy(encoder: TextEncoder, strategy: str, sources: list[Path], out: Path) -> int:
    start, passages, embedded = time.monotonic(), 0, 0
    for done, source in enumerate(sources, 1):
        n, fresh = embed_company(encoder, source, out / source.name)
        passages += n
        embedded += n if fresh else 0
        if done % 10 == 0 or done == len(sources):
            elapsed = time.monotonic() - start
            rate = embedded / elapsed if elapsed else 0.0
            left = (len(sources) - done) * (elapsed / done) / 60
            print(
                f"{strategy}: {done}/{len(sources)} companies, {passages:,} passages "
                f"({embedded:,} embedded, {rate:.0f}/s), about {left:.0f} min left",
                flush=True,
            )
    return passages


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="deallens-embed", description=__doc__.split("\n")[0])
    parser.add_argument("--model", default=DEFAULT_MODEL, choices=sorted(MODELS))
    parser.add_argument(
        "--strategy",
        action="append",
        choices=list(build_chunks.STRATEGIES),
        help="chunking strategy to embed; repeat for several (default: all)",
    )
    parser.add_argument("--limit", type=int, help="embed only the first N companies")
    parser.add_argument("--device", help="cuda or cpu (default: cuda when available)")
    args = parser.parse_args(argv)
    try:
        encoder = load_encoder(args.model, args.device)
        build(Settings.from_env().data_dir, encoder, args.strategy, args.limit)
    except (FileNotFoundError, RuntimeError) as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
