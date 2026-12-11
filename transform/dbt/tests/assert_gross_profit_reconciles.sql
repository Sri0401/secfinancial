-- Reconciliation to reported totals: where a filer tags gross profit, revenue and cost of
-- revenue, gross profit should equal revenue minus cost of revenue (within 1% of revenue).
-- A gap usually means a cost-of-revenue tag that excludes D&A or covers one segment only.
-- In 2019-2025, 26 of 3,015 company-years are off (profiled 2026-12-09): those warn, and only
-- a systematic mapping error (> 100) fails the build.

{{ config(warn_if='>0', error_if='>100') }}

select
    cik,
    company_name,
    fiscal_year,
    revenue,
    cost_of_revenue,
    gross_profit

from {{ ref('metric_annual') }}
where not is_gross_profit_derived
  and abs(gross_profit - (revenue - cost_of_revenue)) > 0.01 * abs(revenue)
