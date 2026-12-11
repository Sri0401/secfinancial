-- Reconciliation to reported totals: total assets must equal total liabilities and equity.
-- A mismatch means the concept map picked the wrong fact or the filer tagged a total wrongly.
-- In 2019-2025 five company-years break this, all filings of tiny shell companies (profiled
-- 2026-12-09), so a mismatch warns and only a systematic mapping error (> 50) fails the build.

{{ config(warn_if='>0', error_if='>50') }}

select
    cik,
    company_name,
    fiscal_year,
    total_assets,
    liabilities_and_equity

from {{ ref('metric_annual') }}
where total_assets <> liabilities_and_equity
