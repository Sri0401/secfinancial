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
| `marts` | `dim_company`, `fct_financial_facts`, `metric_annual`, `screening_universe`, `screening_filings` | Companies; metrics with lineage to filing and tag; one wide row per company-year with margins, EBITDA proxy, FCF, leverage and growth; the companies and 10-Ks analysed in depth |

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

`screening_universe` picks the companies whose 10-K text is downloaded and indexed: revenue for
every year from FY2019 to FY2024, at least $100M of it in FY2024, and no computer-hardware
makers. That leaves 211 companies and 1,266 10-Ks. The rule keeps survivors only, so averages
over the universe lean towards established companies. The thresholds are vars in
[`dbt_project.yml`](transform/dbt/dbt_project.yml).

A full build on 2019q1-2025q4 takes about 5 minutes and covers about 940 companies and 4,300
company-years. CI runs the same build on a tiny generated data set (`tests/transform`).

### Download 10-K filings

```bash
deallens-10k --limit 5   # try a few first
deallens-10k             # every filing in marts.screening_filings
```

This downloads the main document of each 10-K that `screening_filings` lists, so run
`dbt build` first. It uses the same rate-limited client and `SEC_USER_AGENT` as above. Documents
are stored gzipped, exactly as filed, in `data/raw/sec_10k/<cik>/`, each with a
`.manifest.json`. A rerun skips verified documents and retries only what is missing. The run
stops if SEC.gov refuses access. If you installed the project before this command existed, run
`pip install -e ".[dev,transform]"` again.

### Split 10-Ks into sections

```bash
deallens-sections        # -> data/silver/sec_10k_sections/sections.parquet
```

This pulls Items 1 (Business), 1A (Risk Factors), 7 (MD&A) and 7A (Market Risk) out of every
downloaded 10-K: one row per filing and Item, with the text and its source link. It takes one
or two minutes. The rules are in [`sections.py`](src/deallens/processing/sections.py).

All 1,266 filings yield Items 1, 1A and 7, and 1,262 yield Item 7A (the other four have none).
As an independent check, the section starts were compared with where each filing's own contents
page links to. They agree in 4,767 of 4,845 cases (98.4%), and most of the rest are links that
point elsewhere, such as to a preamble. Two FY2019 Item 7A sections are known to be wrong or cut
short: Astec's and Hyster-Yale's.

### Cut sections into passages

```bash
deallens-chunks          # -> data/silver/sec_10k_chunks/strategy=*/cik=*.parquet
```

Search works on short passages, so each section is cut up in the ways experiment E1 compares:

| Strategy | How it cuts | Passages |
|---|---|---|
| `fixed_512` | Windows of 512 tokens, 64 overlapping (the baseline) | 102,438 |
| `fixed_1024` | Windows of 1,024 tokens, 128 overlapping | 52,218 |
| `section` | Whole paragraphs under their headings, at most 512 tokens | 154,386 |

Each `section` passage also has a `parent_id` linking it to a larger passage of up to 2,048
tokens, for E1's parent-document variant. Every passage records its company, year, Item and
source link, plus a one-line `context` to embed with it.

`repeat_share` is how much of a passage the company already said in the same Item the year
before, from 0 to 1, ignoring numbers and dates. It separates boilerplate from new disclosure:
in Risk Factors, 62% of passages are at least 90% repeated. The plan calls for MinHash here,
but each company is compared only with its own previous year, which is small enough to compare
exactly.

Tokens are counted as words and punctuation marks. An embedding model's own count runs
somewhat higher, so a model limited to 512 tokens may cut off the end of the longest passages.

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
| [EDGAR 10-K filings](https://www.sec.gov/edgar/sec-api-documentation) (submissions API and Archives) | SEC | The SEC's [webmaster FAQ](https://www.sec.gov/about/webmaster-frequently-asked-questions) says "EDGAR public filing content are free to access and reuse", under the same website policy. Accessed under the SEC's [fair-access rules](https://www.sec.gov/os/accessing-edgar-data) | 2026-12-11 |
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
- **10-K text.** The SEC pages above set no limit on storing, indexing or analysing filings,
  including with AI. DealLens keeps its copies local, does not redistribute them in this
  repository, and cites the filing behind every quote.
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
