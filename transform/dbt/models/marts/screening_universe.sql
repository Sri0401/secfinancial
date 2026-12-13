-- The companies DealLens analyses in depth: the ones whose 10-K text is downloaded, indexed
-- and evaluated. One row per company. The other marts keep every company in the four sectors.
--
-- A company qualifies when it
--   1. has revenue for every fiscal year in the window (FY2019-FY2024), so growth and trend
--      questions always have an answer;
--   2. had at least the minimum revenue ($100M) in the last year, which drops shell companies
--      and micro-caps a deal team would not screen; and
--   3. is not a computer-hardware maker (SIC 357x), which SIC groups with industrial machinery.
-- The thresholds are vars in dbt_project.yml.
--
-- Rule 1 means survivors only: companies that listed, were acquired or failed inside the window
-- are left out, so averages over this universe are biased towards established companies.

{%- set first_year = var('scope_first_fiscal_year') %}
{%- set last_year = var('scope_last_fiscal_year') %}

with annual_metrics as (

    select * from {{ ref('metric_annual') }}
    where fiscal_year between {{ first_year }} and {{ last_year }}

),

companies as (

    select * from {{ ref('dim_company') }}

),

revenue_history as (

    select
        cik,
        count(case when revenue > 0 then 1 end)                         as n_years_with_revenue,
        max(case when fiscal_year = {{ last_year }} then revenue end)   as latest_revenue

    from annual_metrics
    group by cik

)

select
    companies.cik,
    companies.company_name,
    companies.sector_key,
    companies.sic_code,
    revenue_history.latest_revenue

from revenue_history
inner join companies
    on companies.cik = revenue_history.cik
where revenue_history.n_years_with_revenue = {{ last_year - first_year + 1 }}
  and revenue_history.latest_revenue >= {{ var('scope_min_revenue_usd') }}
  and not companies.sic_code between {{ var('scope_excluded_sic_from') }}
      and {{ var('scope_excluded_sic_to') }}
