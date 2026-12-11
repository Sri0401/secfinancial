# DealLens

A governed, evaluated, agentic due-diligence platform for private-equity deal screening on GCP.

See [PROJECT_PLAN.md](PROJECT_PLAN.md) for the full design and
[ADR-001](docs/adr/0001-architecture.md) for the key architecture decisions.
Bugs found along the way, with their causes and fixes, are in the
[issue log](docs/issues/README.md).

## Getting started

Requires Python 3.11+.

```bash
python -m venv .venv
.venv/Scripts/activate        # Windows; on macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
pytest                        # uses a fake SEC server; never contacts SEC.gov
```

### Download SEC financial statement data

The SEC requires every automated client to identify itself with a contact email. Copy
`.env.example` to `.env` and set `SEC_USER_AGENT`, for example
`SEC_USER_AGENT="Jane Doe jane@example.com"`. The downloader refuses to run without it.

```bash
deallens-fsds download --start 2019q1 --end 2025q4   # ~28 quarterly zips, 60-120 MB each
deallens-fsds bronze   --start 2019q1 --end 2025q4   # -> data/bronze/sec_fsds/<table>/quarter=*/
```

Each zip is saved with a `.manifest.json` recording its source URL, retrieval time, SHA-256
and terms of use. Files already downloaded and verified are skipped.

### Transform with dbt

The dbt project in [transform/dbt](transform/dbt) types and tests the bronze data. Locally it
runs on DuckDB, reading the bronze Parquet directly; BigQuery is the cloud target. Run it from
the repository root:

```bash
pip install -e ".[dev,transform]"
dbt build --project-dir transform/dbt --profiles-dir transform/dbt
```

This builds three layers in `data/warehouse/deallens.duckdb` and runs their data tests:

| Layer | Models | What it holds |
|---|---|---|
| `staging` (views) | `stg_sec_fsds__submissions`, `__facts`, `__tags`, `__presentation` | Bronze FSDS, typed and renamed |
| `intermediate` | `int_sec_fsds__annual_filings`, `int_xbrl_concept_map` | 10-Ks of the screening universe; one value per company, fiscal year and metric |
| `marts` | `dim_company`, `fct_financial_facts`, `metric_annual` | Companies; metrics with lineage to filing and tag; one wide row per company-year with margins, EBITDA proxy, FCF, leverage and growth |

The core modelling step is `int_xbrl_concept_map`. Filers tag the same concept in different
ways, so the seed [`xbrl_tag_priority`](transform/dbt/seeds/xbrl_tag_priority.csv) ranks the
us-gaap tags accepted for each of the 40 metrics in
[`xbrl_metrics`](transform/dbt/seeds/xbrl_metrics.csv), and the highest-ranked tag a filing
reports wins. Only company-wide, current-period facts count. When a 10-K/A restates a year, its
values replace the original 10-K's. Reconciliation tests check that total assets equal total
liabilities and equity, and that gross profit equals revenue minus cost of revenue. They warn
on isolated mismatches and fail the build only on a systematic one.

Every mart has an enforced dbt contract in
[`_marts__models.yml`](transform/dbt/models/marts/_marts__models.yml), so the build fails if a
column is added, dropped or changes type without the contract changing too.

A full build on 2019q1-2025q4 takes about 5 minutes and covers about 940 companies and 4,300
company-years. CI runs the same build on a tiny generated data set (`tests/transform`).

---

## Data sources and terms of use

DealLens is a non-commercial portfolio project. **It uses only free datasets that are public
domain or openly licensed, and whose terms allow how the project uses them.** Each dataset's
terms are verified on the provider's official pages before it is used. Every dataset is
declared and credited below, and a new one is added to this table in the same change that
brings it into the project.

| Source | Provider | Terms | Terms verified |
|---|---|---|---|
| [Financial Statement Data Sets](https://www.sec.gov/data/financial-statement-data-sets) | U.S. Securities and Exchange Commission (SEC) | Public information: the SEC's [website policy](https://www.sec.gov/privacy) says it "may be copied or further distributed ... without the SEC's permission" and asks for citation to the SEC as the source. Listed as public domain on [data.gov](https://catalog.data.gov/dataset/financial-statement-data-sets) | 2026-12-08 |
| [EDGAR 10-K filings](https://www.sec.gov/edgar/sec-api-documentation) (submissions API and Archives) | SEC | Same SEC website policy, accessed under the SEC's [fair-access rules](https://www.sec.gov/os/accessing-edgar-data) | 2026-12-08 |
| [FinanceBench](https://github.com/patronus-ai/financebench) (open sample of 150 QA pairs) | Patronus AI | [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/) (per the [Hugging Face dataset card](https://huggingface.co/datasets/PatronusAI/financebench)): non-commercial use, with attribution | 2026-12-08 |

### Credits and citations

- **SEC data.** Source: U.S. Securities and Exchange Commission, Financial Statement Data Sets
  and EDGAR filings, <https://www.sec.gov>.
- **FinanceBench.** Pranab Islam, Anand Kannappan, Douwe Kiela, Rebecca Qian, Nino Scherrer and
  Bertie Vidgen. *FinanceBench: A New Benchmark for Financial Question Answering.* 2023.
  [arXiv:2311.11944](https://arxiv.org/abs/2311.11944).

  ```bibtex
  @misc{islam2023financebench,
        title={FinanceBench: A New Benchmark for Financial Question Answering},
        author={Pranab Islam and Anand Kannappan and Douwe Kiela and Rebecca Qian and Nino Scherrer and Bertie Vidgen},
        year={2023},
        eprint={2311.11944},
        archivePrefix={arXiv},
        primaryClass={cs.CL}
  }
  ```

### How we follow the providers' rules

- **SEC fair access.** Every request to SEC servers sends a declared `User-Agent` with a
  contact address, stays at or below 10 requests per second, and downloads only what the
  project needs.
- **No accuracy guarantee.** The SEC states that it cannot guarantee the accuracy of these data
  sets, because they are derived from companies' filings and are not a substitute for them.
  DealLens runs data quality checks on everything it ingests and cites the filing behind every
  number it reports.
- **No SEC branding.** The project does not use the SEC seal, logos or the EDGAR trademark,
  and it does not imply any affiliation with or approval by the SEC.
- **FinanceBench.** Used for non-commercial evaluation only, credited above, and not
  redistributed in this repository.
- **No investment advice.** DealLens is a demonstration project. Its output is not financial
  or investment advice.

Nothing in this project implies an affiliation with, or endorsement by, the SEC or
Patronus AI.

### Datasets evaluated and not used

| Source | Why it was dropped | Checked |
|---|---|---|
| [FRED](https://fred.stlouisfed.org) (Federal Reserve Bank of St. Louis) | Its [terms](https://fred.stlouisfed.org/legal/) prohibit storing FRED content in a database and using it to develop machine-learning systems, which DealLens's lakehouse and AI design require | 2026-12-08 |
| Kaggle copies of the SEC financial statement data | Not needed: the official SEC files are used directly | 2026-12-08 |
