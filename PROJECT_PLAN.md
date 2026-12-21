# DealLens
### A governed, evaluated, agentic due-diligence platform for private-equity deal screening on GCP

---

> **Changed on 2026-12-21:** the cloud is Azure, not GCP, and the agent does not use Google
> ADK. [ADR-003](docs/adr/0003-azure-and-agent.md) maps each GCP service below to its
> replacement. The rest of this plan is kept as first written.

## 1. The problem

Private-equity deal teams screen hundreds of public companies (as targets, comparables or
add-ons) before committing to a deal. The evidence they need sits in two places that do not
talk to each other:

| Evidence | Where it lives | Pain today |
|---|---|---|
| **Numbers**: revenue, margins, growth, leverage, cash conversion | XBRL financial statements in SEC filings | Every filer tags concepts differently (`Revenues` vs `RevenueFromContractWithCustomer...`), so building comparable metrics takes manual work |
| **Narrative**: risk factors, customer concentration, MD&A commentary, litigation | Unstructured 10-K text (Items 1, 1A, 7) | 60–100 pages per filing; analysts read them by hand |

Generic LLM chat tools don't solve this. They **make up numbers**, **can't cite sources**,
**ignore access controls** and **can't be evaluated**, so a deal team can't trust them.
The data also tends to sit in older Snowflake or Databricks setups that firms are
moving onto one cloud platform.

**DealLens** answers questions like:

> *"Among US application-software companies with revenue between $200M and $2B, which ones
> grew revenue more than 20% a year over FY22–FY24 while disclosing rising customer-concentration
> risk? Compare their gross-margin trends and quote the relevant risk factors."*

Every number in the answer comes from governed SQL, and every qualitative claim is cited
to a filing section. The full system is evaluated against a golden dataset in CI.

---

## 2. Research questions (what makes this masters-level)

| # | Research question | Hypothesis / success criterion |
|---|---|---|
| **RQ1** | Does a **hybrid agent** (text-to-SQL over a governed semantic layer + hybrid retrieval) beat vanilla dense RAG on financial QA? | ≥ 25 pt gain in numeric exact-match (±1% tolerance) and higher faithfulness, at < 2× cost per query |
| **RQ2** | Which **chunking + retrieval** setup maximises retrieval quality per dollar on long regulatory documents? | Section-aware chunking + BM25/dense hybrid (RRF) + reranking + metadata filters beats fixed-size dense retrieval on Recall@10 and nDCG@10 |
| **RQ3** | Can a **distilled small classifier** replace an LLM for risk-factor tagging? | ≥ 90% of the LLM's macro-F1 at < 5% of its cost and latency |
| **RQ4** | Can a **Snowflake/Delta → BigQuery/Iceberg migration** be verified as lossless and compared fairly? | 100% reconciliation (row counts, column checksums, aggregate parity); a reported cost/performance comparison on identical dbt models |

Each RQ gets a methodology, an experiment and a results chapter in the final report.

---

## 3. Datasets (all free to use)

| Dataset | Type | Use | Licence / terms |
|---|---|---|---|
| **SEC Financial Statement Data Sets** (`sub`, `num`, `tag`, `pre` quarterly zips): <https://www.sec.gov/dera/data/financial-statement-data-sets> | Structured, ~millions of XBRL facts per quarter | Financial facts → standardised metrics | US government public data. Send a descriptive `User-Agent` and stay at or below 10 requests/s |
| **SEC EDGAR 10-K filings** (submissions API + Archives): <https://www.sec.gov/edgar/sec-api-documentation> | Unstructured HTML | Risk factors, MD&A, business descriptions → RAG corpus | Same SEC fair-access terms |
| **FinanceBench** (Patronus AI, GitHub / Hugging Face) | 150 open QA pairs over 10-K/10-Q with evidence pages | External golden eval set | CC BY-NC 4.0 (fine for a non-commercial portfolio project) |
| *Optional:* Kaggle mirrors of the SEC financial statement data | CSV | Faster bootstrap if SEC downloads are slow | Use only if the mirror's licence is public domain or open; credit it in the README |

**Data policy:** DealLens uses only free datasets that are public domain or openly licensed,
and whose terms allow how the project uses them (storing in the lakehouse, indexing for
retrieval, evaluation, ML). Before a dataset is used, its terms are verified on the
provider's official pages, not on mirrors or summaries. Every dataset is declared and
credited in the README's *Data sources and terms of use* section, with the date its terms
were checked. A new dataset is added to that section in the same change that brings it
into the project. FRED was evaluated and dropped on 2026-12-08: its terms forbid storing its
content in a database and using it to develop machine-learning systems.

**Scope (kept within budget):** about 200 companies in 4 SIC groups (software 7372,
medical devices 3841, specialty retail 5900s, industrial machinery 3500s), FY2019–FY2024.
That is about 1,000 10-Ks and about 150k chunks, which is enough for meaningful experiments
and cheap to embed.

### A free numeric golden set
XBRL facts give **exact ground truth**. A generator writes templated questions
(*"What was Datadog's FY2023 gross margin?"*) with answers computed from the curated marts.
That gives 500+ verifiable numeric QA pairs with no hand-labelling. On top of that:
FinanceBench, plus about 100 hand-written multi-hop and qualitative questions with labelled
evidence chunks.

---

## 4. Architecture

```
                 ┌──────────────── "LEGACY" ESTATE (simulated, to migrate from) ───────────────┐
                 │  Snowflake (trial): raw XBRL tables  │  Databricks Free: Delta bronze tables │
                 └───────────────────────────┬──────────────────────────────────────────────────┘
                                             │  migration + reconciliation (RQ4)
 SOURCES                  INGESTION          ▼             LAKEHOUSE (GCP)                    SERVING
┌──────────┐   ┌─────────────────────┐   ┌──────────────────────────────────────┐   ┌──────────────────────┐
│ SEC FSDS │──▶│ Airbyte (self-hosted│──▶│ GCS (CMEK)                            │   │ FastAPI on Cloud Run │
│ EDGAR API│──▶│ on GCE via Ansible) │   │  bronze ─▶ silver ─▶ gold             │   │  /ask /search /sql   │
│          │   │ + custom low-code   │   │  Apache Iceberg (BigLake) tables      │   │  auth, rate limits   │
└──────────┘   │ EDGAR connector     │   │                                       │   └─────────┬────────────┘
               └─────────────────────┘   │ PySpark on Dataproc Serverless:       │             │
                                         │  10-K HTML → sections → chunks        │   ┌─────────▼────────────┐
  ORCHESTRATION                          │  dedup, PII scan, quality checks      │   │ Google ADK agents     │
┌───────────────────────┐                │                                       │   │  Router               │
│ Airflow (local) →     │───────────────▶│ BigQuery + dbt (Dataform port):       │   │  ├ FinancialsAgent    │
│ Cloud Composer (demo) │                │  stg → int → marts (dim_company,      │   │  │  text-to-SQL, guard │
└───────────────────────┘                │  fct_financials, metric_*), contracts │   │  ├ FilingsAgent (RAG) │
                                         │  policy tags / row-level security     │   │  └ Analyst (struct.   │
                                         └───────┬───────────────────┬───────────┘   │     output + cites)   │
                                                 │                   │               └─────────┬────────────┘
                                   ┌─────────────▼──────┐   ┌────────▼─────────────┐           │
                                   │ Cloud SQL Postgres │   │ Vertex AI            │   ┌───────▼───────────┐
                                   │ + pgvector + FTS   │◀─▶│  embeddings, Gemini, │   │ MCP server         │
                                   │ (hybrid, RRF)      │   │  Ranking API,        │   │ (tools for any MCP │
                                   │ vs BQ vector search│   │  Vector Search (cmp) │   │  client / agent)   │
                                   └────────────────────┘   └──────────────────────┘   └───────────────────┘
   Firestore: sessions, agent memory, feedback        Looker Studio: KPIs, eval and cost dashboards
   Terraform (all infra) · Cloud Build + GitHub Actions (CI/CD, eval gate) · Cloud KMS · Secret Manager · OpenTelemetry
```

### Component design

**Ingestion.** Airbyte runs on a Compute Engine VM, configured with Ansible using `abctl`.
It loads SEC FSDS into GCS and Snowflake. A **custom Airbyte low-code connector**
for the EDGAR submissions API is itself a reusable component. A Python downloader fetches
10-K HTML and respects SEC rate limits.

**Processing (PySpark).** Runs locally first, then on Dataproc Serverless. It:
- parses 10-K HTML, splits it into Items (1, 1A, 7, 7A) using regex and heading heuristics, and measures split accuracy on a labelled sample
- runs section-aware chunking, with fixed-size chunks as the baseline, then near-duplicate detection (MinHash) for boilerplate risk factors repeated year over year
- writes Iceberg tables with a schema contract

**Transformation (dbt on BigQuery).** Follows a medallion layout:
- `stg_sec__num/sub/tag` → `int_xbrl_concept_map`, which maps about 40 metrics from many XBRL tags with a priority-ranked mapping. This is the core modelling problem.
- marts: `dim_company`, `fct_financial_facts`, and `metric_annual` (revenue, gross margin, operating margin, EBITDA proxy, FCF, net debt/EBITDA, YoY and CAGR)
- dbt model contracts, tests (unique, not_null, accepted_range, reconciliation to reported totals) and freshness checks
- one domain re-implemented in **Dataform** to compare the two tools
- a Looker Studio dashboard on top

**Storage.**

| Store | Role |
|---|---|
| GCS | Lake |
| BigQuery | Warehouse and semantic layer |
| Postgres + pgvector + `tsvector` | Hybrid retrieval |
| Firestore | NoSQL: sessions, feedback, agent traces |
| BigQuery vector search and Vertex AI Vector Search | Benchmarked against pgvector |

**Retrieval.**
- Embeddings: Vertex `text-embedding-005`, compared with an open model (`bge-small`)
- Metadata filters: cik, fiscal_year, section, SIC
- BM25 + dense, fused with Reciprocal Rank Fusion
- Reranking with the Vertex Ranking API, compared with an open cross-encoder
- Query rewriting for multi-company questions

**Agents (Google ADK).**
- A router sends each question to:
  - `FinancialsAgent`: text-to-SQL over **authorised views only**, with a BigQuery dry-run byte cap, a SQL AST allow-list and a read-only service account
  - `FilingsAgent`: the RAG tool
- `Analyst` composes a **Pydantic-structured** answer (claims[], each with a source of type SQL or chunk ID).
- Filing text is treated as **untrusted input**, so the project includes a prompt-injection test suite. This matters in practice: anyone can write a filing.

**MCP server.** Exposes `query_financials`, `search_filings`, `get_company_profile` and
`compare_companies`, so the platform can be used from any MCP client. This is an
enterprise data-connected agent pattern.

**API.** FastAPI on Cloud Run with API-key or IAP auth, per-user row-level security
passed through to BigQuery, and OpenAPI docs.

**ML component (RQ3).**
1. Gemini labels about 5k risk-factor paragraphs into a 12-class taxonomy (customer concentration, supply chain, cyber, regulatory, …) using structured outputs.
2. About 300 of those labels are checked by hand.
3. A distilled embedding + logistic-regression / small fine-tuned model replaces the LLM. It is deployed on a Vertex AI endpoint, or as BigQuery ML for batch scoring.
4. The output is a `risk_signal` mart: risk-category intensity by company and year. This answers questions about *rising* concentration risk.

**Security and governance.**
- Encryption: CMEK through Cloud KMS on GCS and BigQuery, plus **envelope encryption** (Tink + KMS KEK) for analyst notes stored in Firestore.
- Integrity: an **asymmetric KMS key signs** dataset manifests and eval reports.
- Access control: BigQuery policy tags (column-level), row access policies, least-privilege service accounts per component, Secret Manager, audit logs.
- A responsible-AI note in the docs covers no investment advice, citation requirements and known failure modes.

**IaC and CI/CD.**
- Terraform modules for every GCP resource, with remote state in GCS.
- Ansible configures the Airbyte VM.
- GitHub Actions runs lint, tests and dbt build on a CI dataset, plus an **eval regression gate**: a PR fails if faithfulness or recall drops more than X%.
- Cloud Build builds and deploys images to Artifact Registry and Cloud Run.
- A `Jenkinsfile` mirrors the pipeline and can run in local Docker Jenkins to demonstrate it.

**Observability.**
- OpenTelemetry traces cover each agent step, with spans for retrieval, SQL and LLM calls, plus token and cost attribution.
- Cloud Monitoring alerts on p95 latency, error rate, daily LLM spend and pipeline freshness.

---

## 5. Evaluation plan

| Layer | Metrics | Method |
|---|---|---|
| Section parsing | Item-boundary accuracy | 50 hand-labelled filings |
| Retrieval | Recall@k, MRR, nDCG@10 | Labelled evidence chunks (golden set) |
| Numeric answers | Exact match within ±1%, unit/scale errors | XBRL-generated golden set |
| Generative answers | Faithfulness, answer relevance, citation precision/recall | LLM-as-judge, **calibrated against 60 human labels (report Cohen's κ)**; RAGAS as a cross-check |
| Text-to-SQL | Execution accuracy, invalid/blocked SQL rate | Gold SQL for 80 questions |
| Safety | Prompt-injection success rate, refusal correctness | Adversarial suite (injections planted in synthetic filings) |
| System | p50/p95 latency, cost per query, tokens per query | Load test (Locust) + traces |
| Migration | Row/column checksum parity, aggregate diffs, query cost/time | Automated reconciliation job |

### Experiments

| ID | Experiment | Variants |
|---|---|---|
| E1 | Chunking | fixed 512 / fixed 1024 / section-aware / section-aware + parent-doc |
| E2 | Retrieval | dense / BM25 / hybrid RRF / + metadata filter / + rerank |
| E3 | Architecture (RQ1) | LLM-only / vanilla RAG / SQL-only / full hybrid agent |
| E4 | Vector stores | pgvector (HNSW) vs BigQuery vector search vs Vertex Vector Search: recall, latency, $ |
| E5 | Distillation (RQ3) | Gemini zero-shot vs few-shot vs distilled classifier |
| E6 | Migration (RQ4) | Same dbt models on Snowflake vs BigQuery: parity, runtime, cost |

Report every result with bootstrap confidence intervals and an ablation table.

---

## 6. Repository layout

```
deallens/
├── infra/
│   ├── terraform/          # modules: gcs, bigquery, kms, cloudsql, cloudrun, composer, iam, vertex
│   └── ansible/            # airbyte VM playbook
├── ingestion/
│   ├── airbyte/            # connector configs + custom EDGAR low-code connector
│   └── edgar_downloader/   # rate-limited 10-K fetcher
├── processing/spark/       # PySpark: parse, sectionise, chunk, dedup → Iceberg
├── orchestration/dags/     # Airflow DAGs (local + Composer)
├── transform/
│   ├── dbt/                # staging / intermediate / marts, contracts, tests
│   └── dataform/           # comparison port of one domain
├── migration/              # Snowflake/Delta → BigQuery/Iceberg + reconciliation
├── retrieval/              # embeddings, pgvector, hybrid search, rerank
├── agents/                 # Google ADK agents, SQL guard, structured outputs
├── mcp_server/             # MCP tools
├── api/                    # FastAPI service
├── ml/risk_classifier/     # labelling, distillation, Vertex endpoint
├── evaluation/             # golden sets, generators, judges, experiment runners
├── security/               # Tink envelope encryption, manifest signing
├── observability/          # OTel config, dashboards
├── tests/                  # unit + integration
├── docker-compose.yml      # local stack: postgres+pgvector, airflow, minio, spark, api
├── cloudbuild.yaml · Jenkinsfile · .github/workflows/
└── docs/                   # ADRs, data contracts, architecture, final report
```

**Local-first.** Everything runs on `docker-compose` with MinIO in place of GCS and Postgres
in place of Cloud SQL. GCP is the deployment target. This keeps development free and
shows a portable design.

---

## 7. Phased plan (about 14 weeks part-time)

| Phase | Weeks | Deliverable |
|---|---|---|
| 0. Foundations | 1 | Repo, docker-compose, Terraform skeleton, CI lint/test, ADR-001 (architecture) |
| 1. Structured pipeline | 2–3 | SEC FSDS → Airbyte → GCS/Snowflake → dbt marts with contracts and tests; Looker Studio v1 |
| 2. Unstructured pipeline | 4–5 | EDGAR downloader, PySpark sectioniser/chunker, Iceberg tables, Airflow DAGs |
| 3. Retrieval | 6–7 | pgvector hybrid search + rerank; golden set v1; experiments E1, E2, E4 |
| 4. Agent + API + MCP | 8–9 | ADK multi-agent, SQL guard, FastAPI on Cloud Run, MCP server; experiment E3 |
| 5. ML | 10 | Risk classifier distillation, `risk_signal` mart; experiment E5 |
| 6. Migration + security | 11–12 | Snowflake/Delta → BigQuery/Iceberg with reconciliation (E6); CMEK, envelope encryption, policy tags, Composer deploy |
| 7. Hardening + write-up | 13–14 | Eval gate in CI, monitoring and alerts, injection suite, final report, 5-minute demo video |

---

## 8. Budget (aim for under $100 total)

| Resource | Cost strategy |
|---|---|
| GCP | $300 new-account credit. Run **`terraform destroy` after each session**. Composer and Vertex Vector Search endpoints bill per hour, so deploy them only for experiment and demo days |
| Snowflake | 30-day trial (≈$400 credit). Do Phase 1 and the E6 migration inside that window |
| Databricks | Free Edition for the Delta "legacy" tables |
| LLM / embeddings | ≈150k chunks × ~400 tokens ≈ 60M tokens to embed (a few dollars). Gemini Flash for agents and judges; cache judge results |
| Everything else | Open source, running locally |

---

## 9. JD coverage matrix

| JD requirement | Where it's covered |
|---|---|
| Python, production-quality apps, modular design, testing | Every module; pytest, ruff, mypy, pre-commit |
| ETL/ELT for structured + unstructured data | FSDS (structured) + 10-K HTML (unstructured) pipelines |
| Data modelling, schemas, contracts | dbt marts, model contracts, Pydantic, Iceberg schema evolution |
| SQL, relational DBs (PostgreSQL) | Postgres/Cloud SQL, BigQuery SQL, text-to-SQL |
| Pandas, PySpark, Spark, Databricks | PySpark processing; Databricks Delta legacy tables |
| **Snowflake, Airbyte, Data Lake** | Legacy warehouse + migration source; Airbyte ingestion; GCS/Iceberg lakehouse |
| Cloud (GCP) data/AI services | GCS, BigQuery, Dataproc, Composer, Cloud Run, Vertex AI, Cloud SQL, Firestore, KMS |
| **Migration Databricks/Snowflake → GCP** | `migration/` + reconciliation + E6 |
| LLM concepts: prompting, embeddings, tokens, context | Agents, chunking experiments, token and cost accounting |
| RAG: ingestion, chunking, embeddings, retrieval, generation | Retrieval module + FilingsAgent |
| Vector DBs | pgvector, BigQuery vector search, Vertex Vector Search (E4) |
| Metadata filtering, hybrid search, reranking, structured outputs | Retrieval module + Analyst output schema |
| LangChain / LlamaIndex / Semantic Kernel | LlamaIndex for the vanilla-RAG baseline in E3 (it doubles as the framework comparison) |
| **Google ADK, Vertex AI, MCP**, enterprise data-connected agents | ADK multi-agent + MCP server over governed data |
| ML + information retrieval | Risk classifier distillation; IR metrics |
| REST APIs | FastAPI service + Airbyte/EDGAR API consumption |
| Iceberg / Delta Lake | Iceberg (BigLake) target, Delta source |
| Airflow / Cloud Composer | DAGs locally → Composer |
| dbt / Dataform / Looker | dbt main, Dataform port, Looker Studio |
| NoSQL / analytical stores | Firestore; BigQuery |
| Encryption: symmetric/asymmetric, envelope, KMS/CMEK | CMEK, Tink envelope encryption, asymmetric manifest signing |
| Terraform, Ansible, Jenkins, Cloud Build, Docker, CI/CD | `infra/`, `Jenkinsfile`, `cloudbuild.yaml`, GitHub Actions |
| Data quality, access control, privacy, governance | dbt tests, policy tags, RLS, least-priv IAM, audit logs |
| LLM eval: golden sets, retrieval metrics, LLM-as-judge, regression, monitoring | `evaluation/` + CI gate + OTel/Cloud Monitoring |
| Performance and cost optimisation | E2/E4/E5 cost-quality curves, BigQuery partitioning/clustering, dry-run caps |
| Observability and troubleshooting | OTel traces, alerts, runbooks in `docs/` |
| Communicating to stakeholders | Final report, ADRs, Looker dashboard, demo video |
| Certifications (plus) | Project maps onto the Google Cloud Professional Data Engineer exam domains |

---

## 10. Final deliverables
1. A public GitHub repo with a README, architecture diagram, ADRs and a one-command local start.
2. A **technical report** (thesis-style, 25–40 pages) covering the problem, related work (RAG for finance, FinanceBench, text-to-SQL), method, experiments E1–E6, results, limitations and responsible AI.
3. Evaluation dashboards (Looker Studio) and a reproducible `make eval`.
4. A 5-minute demo video: a deal-screening question answered end to end with citations, then the trace and cost.
