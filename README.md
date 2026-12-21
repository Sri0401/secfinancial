# DealLens

A governed, evaluated, agentic due-diligence platform for private-equity deal screening on Azure.

See [PROJECT_PLAN.md](PROJECT_PLAN.md) for the full design and
[ADR-001](docs/adr/0001-architecture.md) for the key architecture decisions.
[ADR-003](docs/adr/0003-azure-and-agent.md) moves the plan from GCP to Azure.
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
runs on DuckDB, reading the bronze Parquet directly. Run it from the repository root:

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

### Embed passages and build the search index

```bash
pip install -e ".[dev,transform,retrieval]"   # for a GPU, install a CUDA build of torch first
deallens-embed --limit 3   # try a few companies first
deallens-embed             # every strategy; -> data/silver/sec_10k_embeddings/model=*/
deallens-index             # -> data/index/passages.duckdb
```

`deallens-embed` turns each passage, with its one-line `context`, into a vector using the
open model [`bge-small-en-v1.5`](https://huggingface.co/BAAI/bge-small-en-v1.5) (384
dimensions), pinned to one revision. The model is downloaded once from Hugging Face. On a
GTX 1650 laptop GPU all 309,042 passages take about 2 hours and 15 minutes. The job can be
stopped and resumed: it skips companies whose passages have not changed since they were
embedded. Each vector records `n_model_tokens`, the model's own token count. The model reads at
most 512 tokens, so anything past that is not embedded. This cuts the end off most
`fixed_512` passages and roughly half of every `fixed_1024` passage. E1 has to account for
it.

`deallens-index` loads the passages and vectors into one DuckDB file. Each strategy gets a
BM25 keyword index over its passages and their context. A model is included only once every
passage has its vector. [ADR-002](docs/adr/0002-local-search-index.md) explains why the index
is in DuckDB rather than Postgres + pgvector for now.

### Search

```bash
deallens-search "customer concentration risk"
deallens-search "exposure to interest rates" --mode bm25 --item 7A --year 2023 -k 5
deallens-search "supply chain disruption" --sector industrial_machinery --max-repeat-share 0.9
deallens-search "how concentrated is OraSure's revenue in FY2023?" --rerank
```

| Mode | How it ranks |
|---|---|
| `bm25` | Keywords, with stemming, over the passage and its context line |
| `dense` | Cosine similarity of the question's vector to every passage that passes the filters (exact, not approximate) |
| `hybrid` (default) | The top 100 of both, fused with Reciprocal Rank Fusion (k = 60) |

Filters work in every mode: `--cik`, `--year`, `--item`, `--sector` (each repeatable), and
`--max-repeat-share`, which leaves out passages repeated from the company's previous year, such
as boilerplate risk factors. `--json` prints one hit per line for scripts. Every hit carries its
source link.

`--rerank` adds a second stage: the open cross-encoder
[`bge-reranker-base`](https://huggingface.co/BAAI/bge-reranker-base), pinned to one revision,
reads the question together with each of the top 50 results (with their context line) and
reorders them. It reads at most 512 tokens of question and passage together, so the end of a
long passage is not scored. The model is downloaded once (1.1 GB). Reranking is skipped when
`--cik` and `--year` each name one value: within a single filing hybrid search alone ranks
better and ten times faster (experiment E2, below).

### Build the retrieval golden set

Experiments E1 and E2 need questions whose answers are known. Only 14 of FinanceBench's 150
questions concern our companies and years, and most of those are about Item 8's statements, so
the questions are generated from the filings themselves, with a free local LLM.

Install [Ollama](https://ollama.com/download), then:

```bash
ollama pull qwen3:4b-instruct-2507-q4_K_M   # 2.5 GB; fits a 4 GB GPU
deallens-golden generate --limit 5           # try a few first
deallens-golden generate                      # -> data/gold/retrieval_v1/
deallens-golden label
```

`generate` draws 100 passages per Item (1, 1A, 7, 7A) from the `section` strategy with a fixed
seed, at most one per company and Item, leaving out short passages and tables. For each one the
model writes a question an analyst might ask, naming the company and fiscal year, plus the
sentences that answer it copied word for word (the evidence quote). A question is kept only if:

- the quote really is in the passage, and is at least 8 words long;
- the question names the company and the fiscal year;
- it copies no phrase longer than 6 words from the passage. Questions written from a passage
  tend to reuse its wording, which favours keyword search, and this limits that bias.

Every reply is kept in `candidates.jsonl` with the reason it was rejected, so the acceptance
rate can be reported. The run can be stopped and resumed.

`label` finds every passage that contains each evidence quote, in all three chunking
strategies, so one set of questions serves all of E1. A passage from the filing the question
asks about gets grade 2. The same quote in another year's filing of the company (text repeated
year to year) gets grade 1. Strict scores count grade 2 only; lenient scores count both.

### Run retrieval experiments E1 and E2

```bash
deallens-eval-retrieval e1          # chunking: fixed_512, fixed_1024, section, section + parent
deallens-eval-retrieval e2          # method: bm25, dense, hybrid, + company/year filter, + rerank
```

E2's rerank variants reorder hybrid search's top 50 with `bge-reranker-base`, once without
and once with the company/year filter. A variant that adds one step to another is also
compared with that variant, as are E1's parent variant and `section`, so each step's own
effect is tested and not only its difference from the first variant.

On golden set v1, reranking lifts MRR@10 from 0.407 to 0.740 without the filter, but lowers it
from 0.783 to 0.691 with the filter, where every candidate comes from one filing. The ablation
`deallens-eval-retrieval e2-ctx` checks whether the passages' context line misleads the
reranker there: scoring the passage text alone does worse still (0.632), so the context line
is not the cause. Fusing the reranked and hybrid rankings with RRF gained at most +0.02 MRR@10
offline, with the weight tuned on the same questions: not worth ten times the latency. Search
therefore reranks only when the filters do not fix one company and one year.

Each run writes `data/eval/retrieval/<experiment>/<time>/`: every question's scores, and a
summary table with means, 95% bootstrap intervals, and paired differences from the first
variant. The summary also records the git commit, marked `-dirty` if the code had uncommitted
changes.

| Metric | What it measures |
|---|---|
| Hit@k | Share of questions with a relevant passage in the top k |
| Recall@10 | Share of a question's relevant passages found in the top 10 |
| MRR@10 | 1 / rank of the first relevant passage, averaged |
| nDCG@10 | Ranking quality with grades: gain 3 for grade 2, 1 for grade 1 |
| Tokens@5 | Text the top 5 results would hand to an LLM: the cost side of bigger chunks |

Hit, Recall and MRR are strict, with a lenient Hit@10 beside them. nDCG counts grade-1
passages in its ideal ranking. A search restricted to the year the question names cannot
reach them by design, so for that variant nDCG understates quality; compare it on Hit and MRR.
E1's parent variant searches `section` passages and returns each one's parent (up to 2,048
tokens) once. A parent is as relevant as its best passage.

### Ask questions

```bash
pip install -e ".[dev,transform,serve]"
deallens-ask "How did Paycom's gross margin change from FY2022 to FY2024?"
```

The agent plans SQL over the marts and searches over the 10-Ks, runs them, and writes short
claims that each cite a source. Ordinary code then checks every claim: one that cites nothing, or
contains a number its sources do not, is left out and reported with the reason. This checks
numbers, not meaning, and answer quality has not been measured yet (experiment E3).

It uses the local Ollama model above by default. Set `DEALLENS_LLM=openai` in `.env` to use a
hosted model instead, such as an Azure OpenAI deployment, which needs no local memory.

SQL written by a model is restricted in three ways: a parser allows only a single `SELECT` over
the five marts with known functions; the database is opened read-only with file and network access
off; and queries stop after 10 seconds. Filing text is treated as untrusted: the model sees it
only after its last chance to call a tool.

### REST API and MCP server

```bash
deallens-api      # http://127.0.0.1:8000, docs at /docs; set DEALLENS_API_KEY first
```

| Route | What it does |
|---|---|
| `GET /companies?name=` | Finds companies by name |
| `GET /companies/{cik}` | A company's details and main metrics by year |
| `POST /sql` | Runs one checked `SELECT` over the marts |
| `POST /search` | Searches 10-K passages |
| `POST /ask` | Runs the agent |
| `GET /health` | Health check; the only data-free route, and the only one open without `X-API-Key` |

`deallens-mcp` offers the same tools, without the agent, to any
[MCP](https://modelcontextprotocol.io) client over stdin and stdout. Set it as the client's
command, with `DEALLENS_DATA_DIR` as an absolute path. Both use keyword search, so neither loads
the embedding model.

### Azure infrastructure

[infra/terraform](infra/terraform) defines a resource group, a data lake (ADLS Gen2, identity
access only), an identity for the API that can read only the `gold` container, and an optional
budget alert. It can also run the API on Container Apps, scaled to zero when idle. Nothing is
deployed until you run `apply`:

```bash
az login
export ARM_SUBSCRIPTION_ID=$(az account show --query id -o tsv)
terraform -chdir=infra/terraform init
terraform -chdir=infra/terraform plan
```

Student subscriptions allow only a few regions. List yours with
`az policy assignment list --query "[].parameters.listOfAllowedLocations.value"`.

#### Deploy the API

The [Dockerfile](Dockerfile) packs code only. When the container starts, it downloads its data
from the lake with its managed identity and checks each file's SHA-256. The data is a small
bundle: the marts, and `section` passages with keyword search. CI builds the image and tests it
with no network, but the deployment itself has not been run yet.

1. Publish the image: run the *Publish image* workflow on GitHub (it must be on `main` first), then
   make the `deallens-api` package public.
2. Create the lake and the vault, then upload the data and an API key. The first upload can be
   refused for a few minutes, until Azure has applied the new permissions.

   ```bash
   terraform -chdir=infra/terraform apply
   deallens-bundle                                  # -> data/gold/serving/
   az storage blob upload-batch --auth-mode login --overwrite \
     --account-name $(terraform -chdir=infra/terraform output -raw lake_account) \
     --destination gold --destination-path serving --source data/gold/serving
   az keyvault secret set --name deallens-api-key --output none \
     --vault-name $(terraform -chdir=infra/terraform output -raw key_vault) \
     --value "$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
   ```
3. Start the API: `terraform -chdir=infra/terraform apply -var api_image=ghcr.io/<owner>/deallens-api:<commit>`

`/ask` is off in the cloud until a hosted model is configured (`DEALLENS_LLM=none`). Remove
everything with `terraform -chdir=infra/terraform destroy`.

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

### Software and models

Open-source software is listed in [`pyproject.toml`](pyproject.toml). Components that hold or
transform the data, or that are downloaded at run time, are also listed here.

| Component | Provider | Licence | Licence checked |
|---|---|---|---|
| [DuckDB](https://duckdb.org) and its [`fts`](https://github.com/duckdb/duckdb-fts) extension | DuckDB Foundation | MIT ([LICENSE](https://github.com/duckdb/duckdb/blob/main/LICENSE), [fts LICENSE](https://github.com/duckdb/duckdb-fts/blob/main/LICENSE)); the [FAQ](https://duckdb.org/faq) says there is no paid edition | 2026-12-13 |
| [bge-small-en-v1.5](https://huggingface.co/BAAI/bge-small-en-v1.5) embedding model | Beijing Academy of Artificial Intelligence (BAAI) | MIT, per the model card, which adds that the models "can be used for commercial purposes free of charge" | 2026-12-13 |
| [bge-reranker-base](https://huggingface.co/BAAI/bge-reranker-base) cross-encoder, reranks search results | Beijing Academy of Artificial Intelligence (BAAI) | MIT, per the model card, which adds that the models "can be used for commercial purposes free of charge" | 2026-12-14 |
| [Ollama](https://ollama.com) (runs LLMs locally) | Ollama | MIT ([LICENSE](https://github.com/ollama/ollama/blob/main/LICENSE)) | 2026-12-13 |
| [Qwen3-4B-Instruct-2507](https://huggingface.co/Qwen/Qwen3-4B-Instruct-2507) LLM, writes golden-set questions | Qwen team, Alibaba Cloud | Apache 2.0, per the model card's licence tag; no restriction on outputs | 2026-12-13 |
| [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk), [FastAPI](https://github.com/fastapi/fastapi), [sqlglot](https://github.com/tobymao/sqlglot), [Pydantic](https://github.com/pydantic/pydantic), [Azure SDK for Python](https://github.com/Azure/azure-sdk-for-python) | Their respective projects | MIT, per each repository's LICENSE | 2026-12-21 |

### Credits and citations

- **SEC data.** Source: U.S. Securities and Exchange Commission, Financial Statement Data Sets
  and EDGAR filings, <https://www.sec.gov>.
- **BGE embeddings and reranker.** Shitao Xiao, Zheng Liu, Peitian Zhang and Niklas Muennighoff.
  *C-Pack: Packaged Resources To Advance General Chinese Embedding.* 2023.
  [arXiv:2309.07597](https://arxiv.org/abs/2309.07597).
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
| [ms-marco-MiniLM-L6-v2](https://huggingface.co/cross-encoder/ms-marco-MiniLM-L6-v2) reranker | The model is tagged Apache 2.0, but it is trained on [MS MARCO](https://microsoft.github.io/msmarco/), whose terms say the datasets "are intended for non-commercial research purposes only" and grant no licence. `bge-reranker-base` (MIT) is used instead | 2026-12-14 |
