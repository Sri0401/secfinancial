# ADR-003: Azure as the cloud, and a small agent of our own

- **Status:** Accepted
- **Date:** 2026-12-21
- **Supersedes:** the choice of GCP in [ADR-001](0001-architecture.md) and `PROJECT_PLAN.md`

## Context

The project needs a cloud it can use for free. An Azure for Students subscription is available:
Microsoft's [offer page](https://azure.microsoft.com/en-us/free/students) gives $100 of credit
without a credit card, renewable each year while studying. AWS's
[free plan](https://aws.amazon.com/about-aws/whats-new/2025/07/aws-free-tier-credits-month-free-plan/)
gives up to $200, but ends after 6 months.

The subscription is shared with other projects and has limits, checked on 2026-12-21:

- Its policies allow only Australia East, LRS storage, and a list of resource types. The list
  includes storage, PostgreSQL, Container Apps, Key Vault and Log Analytics. It leaves out
  Azure OpenAI, Databricks and Data Factory.
- Another project already runs a PostgreSQL B1ms server, and the budgets are small.
- Students report on Microsoft's forum that GPT models often have no quota on this offer.

The development laptop has 7.9 GB of RAM, so nothing here may depend on a large local process.

## Decision

1. **Azure replaces GCP.** The policies above are respected, not changed.

   | Plan (GCP) | Azure |
   |---|---|
   | Cloud Storage | Data Lake Storage Gen2 (in Terraform now) |
   | Service accounts | Managed identities (in Terraform now) |
   | BigQuery | DuckDB over the lake's Parquet for now |
   | Cloud SQL + pgvector | Azure Database for PostgreSQL + pgvector (E4) |
   | Cloud Run | Container Apps (in Terraform now) |
   | Secret Manager, Cloud KMS | Key Vault (API key only, in Terraform now) |
   | Vertex AI, Gemini | Any model with the OpenAI API, or a local open model |
   | Cloud Composer | Airflow, run locally |

2. **The agent is a fixed sequence of three model calls** (`deallens.agent.analyst`), not a
   framework's free loop. The model proposes SQL and searches; code checks and runs them. A small
   local model can follow this, and each step can be tested with a scripted model.
3. **Models are swappable.** The agent needs only "reply with JSON matching this schema".
4. **SQL written by a model passes three layers:** an allow-list over the parsed statement; a
   read-only connection with file and network access off; and a 10-second limit.
5. **Claims are checked, not trusted.** A claim is dropped, with a reason, if it cites nothing or
   contains a number that its sources do not.
6. **One set of tools, three ways in.** The agent, the REST API and the MCP server share
   `deallens.agent.tools`.
7. **Serving uses keyword search by default.** Hybrid search ranks better (E2) but keeps the
   embedding model in memory. `Platform` takes an encoder when there is room for one.
8. **The image holds code, the lake holds data.** The container downloads a small bundle at start
   (`deallens.serving.bundle`). New data needs no new image, and a public image exposes no data.
   GitHub's registry hosts the image for free, so Azure Container Registry is not used.

## Consequences

- BigQuery, Vertex AI and Google ADK are no longer planned. A role that asks for GCP by name is
  covered by equivalent skills, not by the product.
- The number check does not catch a claim that misreads a passage in words, or a correct number
  given the wrong label. Experiment E3 has to measure that.
- The dbt macros for BigQuery stay: they cost nothing and keep the models portable.
- Nothing is deployed yet: `terraform apply` is run by hand.
