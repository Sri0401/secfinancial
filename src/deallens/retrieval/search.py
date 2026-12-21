"""Search 10-K passages by keywords (BM25), by meaning (dense vectors) or both (hybrid).

Hybrid search fuses the BM25 and dense rankings with Reciprocal Rank Fusion (RRF): a passage
scores 1 / (rrf_k + rank) in each ranking it appears in, and the scores are added. RRF uses
only ranks, so it needs no tuning to make BM25 and cosine scores comparable.

Dense search compares the question with every passage that passes the filters (exact search):
this makes it the reference that approximate indexes (HNSW, experiment E4) are measured against.

Usage:
    deallens-search "customer concentration risk"
    deallens-search "exposure to interest rates" --mode bm25 --item 7A --year 2023 -k 5
    deallens-search "customer concentration risk" --rerank    # cross-encoder second stage
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

import duckdb

from deallens.config import Settings
from deallens.retrieval.build_index import (
    STRATEGIES,
    embeddings_table,
    index_path,
    passages_table,
)
from deallens.retrieval.encoder import DEFAULT_MODEL, MODELS, TextEncoder, load_encoder

Mode = Literal["bm25", "dense", "hybrid"]
MODES: tuple[Mode, ...] = ("bm25", "dense", "hybrid")
RRF_K = 60  # the constant from Cormack et al. (2009), used by most hybrid search systems
_HIT_COLUMNS = (
    "chunk_id", "cik", "company_name", "fiscal_year", "item", "heading", "context", "text",
    "source_url",
)  # fmt: skip


@dataclass(frozen=True)
class Filters:
    """Metadata filters. An empty tuple means no filter on that field."""

    ciks: tuple[int, ...] = ()
    fiscal_years: tuple[int, ...] = ()
    items: tuple[str, ...] = ()
    sector_keys: tuple[str, ...] = ()
    max_repeat_share: float | None = None  # drop boilerplate repeated from the year before

    def where(self, alias: str = "p") -> tuple[str, list[Any]]:
        clauses, params = ["TRUE"], list[Any]()
        for column, values in [
            ("cik", self.ciks),
            ("fiscal_year", self.fiscal_years),
            ("item", self.items),
            ("sector_key", self.sector_keys),
        ]:
            if values:
                clauses.append(f"list_contains(?, {alias}.{column})")
                params.append(list(values))
        if self.max_repeat_share is not None:
            # A passage with no year before to compare with is new, so it is kept.
            clauses.append(f"coalesce({alias}.repeat_share, 0) <= ?")
            params.append(self.max_repeat_share)
        return " AND ".join(clauses), params


@dataclass(frozen=True)
class Hit:
    rank: int
    score: float
    chunk_id: str
    cik: int
    company_name: str
    fiscal_year: int
    item: str
    heading: str
    context: str  # the one-line "company, FY, Item" that was embedded with the text
    text: str
    source_url: str
    ranks: dict[str, int] = field(default_factory=dict)  # rank in each ranking fused


class Retriever:
    """Searches one chunking strategy's passages in the local index."""

    def __init__(
        self,
        con: duckdb.DuckDBPyConnection,
        strategy: str = "section",
        encoder: TextEncoder | None = None,
    ) -> None:
        self.con, self.strategy, self.encoder = con, strategy, encoder
        self.passages = passages_table(strategy)
        con.execute("LOAD fts")

    @classmethod
    def open(
        cls, data_dir: Path, strategy: str = "section", encoder: TextEncoder | None = None
    ) -> Retriever:
        path = index_path(data_dir)
        if not path.is_file():
            raise FileNotFoundError(f"{path} does not exist: run `deallens-index` first")
        return cls(duckdb.connect(path.as_posix(), read_only=True), strategy, encoder)

    def search(
        self, query: str, mode: Mode = "hybrid", k: int = 10, filters: Filters | None = None
    ) -> list[Hit]:
        filters = filters or Filters()
        if mode == "bm25":
            return self._hits(self.bm25_ids(query, k, filters), "bm25")
        if mode == "dense":
            return self._hits(self.dense_ids(query, k, filters), "dense")
        if mode == "hybrid":
            return self.hybrid(query, k, filters)
        raise ValueError(f"unknown mode {mode!r}; known: {', '.join(MODES)}")

    def bm25_ids(self, query: str, k: int, filters: Filters) -> list[tuple[str, float]]:
        where, params = filters.where()
        # Threads add up a score's terms in any order, so equal passages can differ by 1e-15.
        # Rounding makes them tie, and chunk_id then orders them the same way every time.
        return [
            (chunk_id, float(score))
            for chunk_id, score in self.con.execute(
                f"SELECT chunk_id, score FROM ("
                f"  SELECT p.chunk_id, fts_main_{self.passages}.match_bm25(p.chunk_id, ?) AS score"
                f"  FROM {self.passages} p WHERE {where}"
                f") WHERE score IS NOT NULL ORDER BY round(score, 9) DESC, chunk_id LIMIT ?",
                [query, *params, k],
            ).fetchall()
        ]

    def dense_ids(self, query: str, k: int, filters: Filters) -> list[tuple[str, float]]:
        if self.encoder is None:
            raise ValueError("dense and hybrid search need an encoder")
        table = embeddings_table(self.strategy, self.encoder.name)
        vector = self.encoder.encode_query(query).tolist()
        where, params = filters.where()
        # Vectors are unit length, so the inner product is the cosine similarity.
        return [
            (chunk_id, float(score))
            for chunk_id, score in self.con.execute(
                f"SELECT p.chunk_id, array_inner_product(e.embedding, ?::FLOAT[{len(vector)}]) "
                f"AS score FROM {table} e JOIN {self.passages} p USING (chunk_id) "
                f"WHERE {where} ORDER BY score DESC, p.chunk_id LIMIT ?",
                [vector, *params, k],
            ).fetchall()
        ]

    def hybrid(
        self,
        query: str,
        k: int = 10,
        filters: Filters | None = None,
        depth: int = 100,
        rrf_k: int = RRF_K,
    ) -> list[Hit]:
        """Fuse the top `depth` of BM25 and of dense search with RRF; return the top k."""
        filters = filters or Filters()
        rankings = {
            "bm25": self.bm25_ids(query, depth, filters),
            "dense": self.dense_ids(query, depth, filters),
        }
        fused = rrf({name: [cid for cid, _ in ranked] for name, ranked in rankings.items()}, rrf_k)
        return self._hits(fused[:k], None, rankings)

    def _hits(
        self,
        scored: Sequence[tuple[str, float]],
        name: str | None,
        rankings: dict[str, list[tuple[str, float]]] | None = None,
    ) -> list[Hit]:
        if not scored:
            return []
        ids = [chunk_id for chunk_id, _ in scored]
        rows = self.con.execute(
            f"SELECT {', '.join(_HIT_COLUMNS)} FROM {self.passages} "
            "WHERE list_contains(?, chunk_id)",
            [ids],
        ).fetchall()
        details = {row[0]: dict(zip(_HIT_COLUMNS, row, strict=True)) for row in rows}
        positions = {
            ranking: {cid: rank for rank, (cid, _) in enumerate(ranked, 1)}
            for ranking, ranked in (rankings or {}).items()
        }
        return [
            Hit(
                rank=rank,
                score=score,
                **details[chunk_id],
                ranks=(
                    {name: rank}
                    if name
                    else {r: pos[chunk_id] for r, pos in positions.items() if chunk_id in pos}
                ),
            )
            for rank, (chunk_id, score) in enumerate(scored, 1)
        ]


def rrf(rankings: dict[str, list[str]], k: int = RRF_K) -> list[tuple[str, float]]:
    """Reciprocal Rank Fusion of several rankings, best first; ties broken by id."""
    scores: dict[str, float] = {}
    for ranked in rankings.values():
        for rank, chunk_id in enumerate(ranked, 1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))


def _print(hits: list[Hit], width: int = 300) -> None:
    for hit in hits:
        ranks = ", ".join(f"{name} #{rank}" for name, rank in hit.ranks.items())
        snippet = " ".join(hit.text.split())
        snippet = snippet if len(snippet) <= width else snippet[:width] + "..."
        print(
            f"{hit.rank}. {hit.company_name}, FY{hit.fiscal_year}, Item {hit.item}"
            f"{', ' + hit.heading if hit.heading else ''}  [{hit.score:.4f}; {ranks}]"
        )
        print(f"   {snippet}")
        print(f"   {hit.source_url}  ({hit.chunk_id})\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="deallens-search", description=__doc__.split("\n")[0])
    parser.add_argument("query")
    parser.add_argument("--mode", choices=MODES, default="hybrid")
    parser.add_argument("--strategy", choices=STRATEGIES, default="section")
    parser.add_argument("--model", choices=sorted(MODELS), default=DEFAULT_MODEL)
    parser.add_argument("-k", type=int, default=5, help="passages to return (default 5)")
    parser.add_argument("--cik", type=int, action="append", default=[])
    parser.add_argument("--year", type=int, action="append", default=[], help="fiscal year")
    parser.add_argument("--item", action="append", default=[], choices=["1", "1A", "7", "7A"])
    parser.add_argument("--sector", action="append", default=[], help="sector key")
    parser.add_argument(
        "--max-repeat-share",
        type=float,
        help="leave out passages more than this share repeated from the year before (0-1)",
    )
    parser.add_argument(
        "--rerank",
        action="store_true",
        help="reorder the top candidates with a cross-encoder (bge-reranker-base); "
        "skipped when --cik and --year each name one value",
    )
    parser.add_argument("--json", action="store_true", help="print the hits as JSON lines")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):  # a Windows console cannot print every character
        sys.stdout.reconfigure(errors="replace")

    filters = Filters(
        ciks=tuple(args.cik),
        fiscal_years=tuple(args.year),
        items=tuple(args.item),
        sector_keys=tuple(args.sector),
        max_repeat_share=args.max_repeat_share,
    )
    try:
        encoder = None if args.mode == "bm25" else load_encoder(args.model)
        retriever = Retriever.open(Settings.from_env().data_dir, args.strategy, encoder)
        from deallens.retrieval import rerank  # imports this module, so not at the top

        use_reranker = args.rerank and rerank.worth_reranking(filters)
        if args.rerank and not use_reranker:
            print(
                "note: --rerank skipped: with one company and one year, hybrid search alone "
                "ranks better (experiment E2)",
                file=sys.stderr,
            )
        if use_reranker:
            candidates = retriever.search(
                args.query, args.mode, max(args.k, rerank.RERANK_DEPTH), filters
            )
            hits = rerank.rerank(rerank.load_reranker(), args.query, candidates, args.k)
        else:
            hits = retriever.search(args.query, args.mode, args.k, filters)
    except (FileNotFoundError, duckdb.CatalogException) as exc:
        print(f"{exc}\n(has `deallens-index` been run since `deallens-embed`?)", file=sys.stderr)
        return 2
    if args.json:
        for hit in hits:
            print(json.dumps(asdict(hit), ensure_ascii=False))
    else:
        _print(hits)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
