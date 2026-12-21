# Issue log

Bugs and data problems found while building DealLens: what happened, why, and how each one was
resolved. Typos and lint errors fixed before they affected a run are left out.

| ID | Found | Issue | Impact | Status |
|---|---|---|---|---|
| [007](#007-keyword-search-ordered-tied-passages-at-random) | 2026-12-21 | Keyword search ordered tied passages at random | Small run-to-run differences in E1 and E2, not yet measured | Resolved; E1 and E2 to be rerun |
| [006](#006-mcp-clients-could-not-see-why-a-call-failed) | 2026-12-21 | MCP clients could not see why a call failed | None: caught by a test before first use | Resolved |
| [005](#005-secs-dataset-omits-facts-from-some-10-ks) | 2026-12-11 | SEC's dataset omits facts from some 10-Ks | Two companies fall outside the screening universe | Accepted (source data limitation) |
| [004](#004-diluted-eps-was-empty-for-every-company) | 2026-12-11 | Diluted EPS was empty for every company | One of 40 metrics missing from the marts | Resolved |
| [003](#003-duplicate-keys-in-secs-fact-data) | 2026-12-09 | Duplicate keys in SEC's fact data | None on metrics | Resolved (source data limitation) |
| [002](#002-quoted-fields-broke-the-parquet-conversion) | 2026-12-08 | Quoted fields broke the Parquet conversion | Load stopped; 15 quarters held wrong text and were rebuilt | Resolved |
| [001](#001-env-files-written-by-powershell-were-misread) | 2026-12-08 | `.env` files written by PowerShell were misread | None: caught before the first download | Resolved |

---

## 007: Keyword search ordered tied passages at random

**Found:** 2026-12-21, while checking that the small serving bundle ranks passages like the full
index. 4 of 15 questions gave the same ten passages in a different order.

**What happened.** The same BM25 search on the same index could return tied passages in a
different order each time. The bundle was not at fault: the full index did not repeat itself.

**Why.** A BM25 score is a sum over the question's words. DuckDB's threads add the terms in
varying order, and floating-point sums depend on order. Passages with identical text, common in
filings repeated each year, then differed by about 1e-15, so the tie-break on `chunk_id` was
never reached.

**Resolution.** Scores are rounded to 9 decimals for sorting, so ties are real ties. Hybrid search
is affected too, since it fuses these ranks. The saved E1 and E2 results predate the fix.

**Prevention.** A test gives two passages scores that differ only by rounding, and requires them in
order of id.

---

## 006: MCP clients could not see why a call failed

**Found:** 2026-12-21, by a test that sends the MCP server a forbidden query.

**What happened.** The client got only "Error executing tool query_financials". An agent could
not learn that its SQL was refused, or why, so it could not correct it.

**Why.** The MCP SDK hides the message of any exception that is not its own `ToolError`, so that
internal details do not leak. Ours were ordinary `ValueError`s.

**Resolution.** The server turns the two exceptions written for callers (`ToolError` and
`UnsafeSqlError`) into the SDK's `ToolError`. All others stay hidden.

**Prevention.** The test checks that the reason reaches the client.

---

## 005: SEC's dataset omits facts from some 10-Ks

**Found:** 2026-12-11, while checking why large companies were missing a year of revenue before
fixing the screening universe.

**What happened.** ITT has no FY2023 revenue and Intuit no FY2024 revenue, although both report
it in the 10-K itself.

**Why.** SEC's Financial Statement Data Sets hold only part of those two filings. SEC's original
zips list 187 and 221 values for them, and none is revenue. The pipeline loaded what the zips
contain.

**Resolution.** Accepted. The screening universe requires revenue for every year, so ITT and
Intuit are left out rather than filled with estimates. They stay in the other marts, with the
missing values shown as NULL. The next year's 10-K repeats prior-year figures, so it could fill
such gaps later if needed.

**Prevention.** None possible at the source. The every-year revenue rule keeps partly reported
companies out of the universe, and `assert_screening_universe_is_complete` checks that each
company in it has a 10-K for every year.

---

## 004: Diluted EPS was empty for every company

**Found:** 2026-12-11, while checking column types and null counts to write the dbt contracts.

**What happened.** `eps_diluted` was NULL in all 4,345 rows of `metric_annual`. The build and
every test passed.

**Why.** The concept map keeps a fact only if its unit matches the one listed for the metric in
the [`xbrl_metrics`](../../transform/dbt/seeds/xbrl_metrics.csv) seed. The seed listed EPS as
`USD/shares`, but SEC's Financial Statement Data Sets report it as plain `USD`. Every EPS fact
was therefore filtered out. No test noticed, because a missing metric is normal for a single
company and nothing checked for a metric missing from all of them.

**Resolution.** Corrected the unit in the seed and rebuilt the marts on the 2019-2025 data.
EPS is now filled for 3,818 of 4,345 company-years. Microsoft's FY2023 value, for example, is
$9.68.

**Prevention.**
- [`assert_every_metric_has_values`](../../transform/dbt/tests/assert_every_metric_has_values.sql)
  fails the build if any metric has no values at all.
- [`test_dbt_marts.py`](../../tests/transform/test_dbt_marts.py) now includes an EPS fact with
  the unit SEC uses.

---

## 003: Duplicate keys in SEC's fact data

**Found:** 2026-12-09, while profiling the bronze data to write the staging tests.

**What happened.** 308 of about 92 million facts, all in 7 investment-fund filings, share their
key with another fact. SEC's documentation describes that key as unique.

**Why.** The funds list individual holdings, and two holdings can carry identical segment text
(for example, two forward contracts with the same bank). The key cannot tell them apart. The
problem is in the source, not in the pipeline.

**Resolution.** The uniqueness test on `stg_sec_fsds__facts` covers company-wide facts only,
where it stays strict. Breakdown rows like these are exempt. Metrics are unaffected because
they use company-wide facts only.

**Prevention.** `test_duplicate_fact_fails_the_build` in
[`test_dbt_staging.py`](../../tests/transform/test_dbt_staging.py) confirms that a duplicated
company-wide fact still fails the build.

---

## 002: Quoted fields broke the Parquet conversion

**Found:** 2026-12-08, during the first full load of 2019 Q1 to 2025 Q4.

**What happened.** The conversion to Parquet stopped with a CSV error at 2022 Q4. The 15 quarters
converted before it (2019 Q1 to 2022 Q3) had finished without an error, but some of their labels
contained stray quote marks.

**Why.** SEC wraps a field in double quotes when its text contains a tab or a quote mark. The
converter read the files with quote handling turned off, so a tab inside a quoted field looked
like a column break. When a quoted field held no tab, the row still loaded, but with the quote
marks kept as text.

**Resolution.** Turned on standard quote handling in
[`fsds.py`](../../src/deallens/ingestion/sec/fsds.py), deleted the Parquet output and converted
all 28 quarters again from the downloaded files. Row counts then matched the source in all 112
files (28 quarters, 4 tables each).

**Prevention.** `test_bronze_keeps_values_as_filed_with_lineage` in
[`test_fsds.py`](../../tests/ingestion/test_fsds.py) covers a quoted field containing tabs and
one containing quote marks, both based on the 2022 Q4 files.

---

## 001: `.env` files written by PowerShell were misread

**Found:** 2026-12-08, during setup on Windows, before the first SEC download.

**What happened.** The settings reader could not recognise the first setting in a `.env` file
created with Windows PowerShell.

**Why.** Windows PowerShell 5.1 puts an invisible byte-order mark at the start of files it
writes with `-Encoding utf8`. The reader treated the mark as part of the first setting's name.

**Resolution.** [`config.py`](../../src/deallens/config.py) now reads the file as `utf-8-sig`,
which drops the mark if there is one.

**Prevention.** `test_dotenv_reads_first_key_with_or_without_bom` in
[`test_config.py`](../../tests/test_config.py) covers both cases.

---

## Adding an entry

Use the next number, add a row at the top of the table, and copy this template above the newest
entry:

```markdown
## NNN: Short description of the problem

**Found:** date, and how it was noticed.

**What happened.** The symptom, and what data or runs it affected.

**Why.** The root cause, and why existing checks missed it.

**Resolution.** What was changed, and how the fix was verified.

**Prevention.** The test or check that stops it coming back.
```
