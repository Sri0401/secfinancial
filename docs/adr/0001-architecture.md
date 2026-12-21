# ADR-001: Architecture and build order

- **Status:** Accepted; the cloud is now Azure, see [ADR-003](0003-azure-and-agent.md)
- **Date:** 2026-12-08

## Context

DealLens answers deal-screening questions by combining governed SQL over XBRL financial
facts with retrieval over 10-K text (see `PROJECT_PLAN.md`). It must be buildable on a
personal budget, run locally first and deploy to GCP.

The project has a firm data rule: it uses only free datasets that are public domain or
openly licensed, and whose terms allow how DealLens uses them. Terms are checked on the
provider's official pages, and every dataset is credited in the README.

## Decision

1. **Data sources.** Build with the sources that passed the terms check on 2026-12-08:
   SEC Financial Statement Data Sets, SEC EDGAR 10-K filings and FinanceBench (evaluation
   only). FRED was rejected, because its terms forbid database storage and ML use.
2. **Fair access is enforced in code.** All SEC traffic goes through one client
   (`deallens.ingestion.sec.client`). It refuses to run without a declared User-Agent that
   includes a contact email, refuses rates above 10 requests per second, and backs off when
   throttled. CI tests use a fake server and never contact SEC.gov.
3. **Provenance by default.** Every downloaded file gets a manifest with its source URL,
   retrieval time, SHA-256 and terms. Bronze tables carry the same lineage columns, so any
   reported number can be traced back to the exact file it came from.
4. **Medallion layout.** Bronze keeps values as text, exactly as filed. Typing, cleaning and
   metric mapping happen in dbt (staging → intermediate → marts).
5. **Local-first storage.** Locally, the lake is Parquet on disk under `data/`, queried with
   DuckDB. In GCP, the same layout lives in the GCS lake bucket and BigQuery. The
   docker-compose stack (Postgres + pgvector, MinIO) is added when the retrieval phase
   needs it; Docker is not yet installed on the development machine. (Superseded for the
   search index by [ADR-002](0002-local-search-index.md): DuckDB first, pgvector in E4.)
6. **Python layout.** All Python code lives in one package, `src/deallens/<area>`, instead
   of the plan's top-level folders. This avoids name clashes (for example `api`, `agents`)
   and gives one installable package. Non-Python assets (`infra/`, `transform/dbt/`, `docs/`)
   stay at the repository root.

## Consequences

- A contributor cannot accidentally break the SEC's rules: a missing or vague User-Agent,
  or a rate above 10/s, stops the download before any request is sent.
- The local stack needs only Python. Phase 3 adds a Docker dependency.
- Adding a dataset requires a terms check and a README entry in the same change.
