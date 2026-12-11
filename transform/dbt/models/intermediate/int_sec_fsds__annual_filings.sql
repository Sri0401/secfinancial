-- One row per annual report (10-K or 10-K/A) filed by a company in the screening universe,
-- with the fiscal year it reports on and its sector.
--
-- Fiscal year follows the SEC's FSDS convention: a year that ends in January to March is
-- labelled with the previous calendar year (a retailer's year ending 2024-01-31 is FY2023).
-- It is derived from the period end date rather than taken from the filing's `fy`, which
-- filers set inconsistently (7 of 206 March year-ends in 2019-2025 break the convention).

with submissions as (

    select * from {{ ref('stg_sec_fsds__submissions') }}

),

sic_scope as (

    select * from {{ ref('sic_scope') }}

),

annual_reports as (

    select
        submissions.accession_number,
        submissions.cik,
        submissions.company_name,
        submissions.sic_code,
        sic_scope.sector_key,
        submissions.form_type,
        submissions.period_end_date,
        extract(year from submissions.period_end_date)
            - case when extract(month from submissions.period_end_date) <= 3 then 1 else 0 end
            as fiscal_year,
        submissions.filed_date,
        submissions.accepted_at

    from submissions
    inner join sic_scope
        on submissions.sic_code between sic_scope.sic_code_from and sic_scope.sic_code_to
    -- Transition reports (10-KT) cover a stub period, not a full year, so they are left out.
    where submissions.form_type in ('10-K', '10-K/A')
      and submissions.fiscal_period = 'FY'

)

select * from annual_reports
-- A company that moves its year end (e.g. from 31 Dec to 31 Jan) files two reports that map
-- to the same fiscal year; keep the later period so each company has one period per year.
qualify period_end_date = max(period_end_date) over (partition by cik, fiscal_year)
