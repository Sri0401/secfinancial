# ADR-002: DuckDB as the first search index

- **Status:** Accepted
- **Date:** 2026-12-13

## Context

Phase 3 needs hybrid search over about 309,000 10-K passages, in three chunking strategies,
with keyword (BM25) and vector search and filters on company, year, Item and sector. The plan
puts this in Postgres with pgvector and full-text search, run in docker-compose
(ADR-001, decision 5).

The development machine has no Docker and 7.9 GB of RAM. Docker Desktop on WSL2 needs admin
rights and takes 2-4 GB of RAM while running. That competes with the embedding job, which runs
on the same machine's GPU.

## Decision

1. **DuckDB holds the search index for now.** `deallens-index` builds
   `data/index/passages.duckdb`: one passages table per chunking strategy with a BM25 index
   from the `fts` extension, and one table of vectors per strategy and embedding model. DuckDB
   is already a dependency, needs no server, and is MIT-licensed. So are its `fts` extension and
   the `bge-small-en-v1.5` model (checked 2026-12-13; see the README).
2. **Dense search is exact.** Each question is compared with every passage that passes the
   filters. On a single strategy (at most 154,386 vectors of 384 floats) this is fast enough,
   and it gives the true nearest neighbours. Approximate indexes (HNSW in pgvector, Vertex
   Vector Search) are then measured against it in experiment E4, instead of being the baseline.
   DuckDB's `vss` extension (HNSW) is therefore not used yet; it can join E4 as one more
   approximate variant.
3. **Search code does not depend on the store's internals.** `Retriever` returns ranked
   passage ids for BM25 and dense search, and fuses them in Python with Reciprocal Rank Fusion.
   A pgvector backend has to produce the same two rankings, and everything above it
   (fusion, filters, evaluation) is reused.
4. **Embeddings live in the lake, not in the index.** Vectors are written to
   `data/silver/sec_10k_embeddings/model=<m>/` as Parquet with a manifest naming the model's
   pinned revision. The index is rebuilt from them (about 12 minutes on the development
   laptop, mostly building the BM25 indexes), and Postgres or BigQuery can load the same files.

## Consequences

- Phase 3 can start without installing anything.
- Postgres + pgvector moves to experiment E4, run locally once Docker is installed or on Cloud
  SQL. The docker-compose stack is still planned for the API and Airflow.
- DuckDB's BM25 differs in detail from Postgres `tsvector` ranking, which is not BM25. E2's
  keyword baseline is therefore defined as DuckDB BM25, and E4 reports the change if Postgres
  full-text search replaces it.
- The index file is opened read-only for search, so one writer (`deallens-index`) and many
  readers can share it. A rebuild swaps the file in only once it is complete.
