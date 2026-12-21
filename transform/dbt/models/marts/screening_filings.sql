-- The 10-Ks whose text is downloaded: one per company in screening_universe and fiscal year.
--
-- Original 10-Ks only. Most 10-K/As carry a single amended part rather than the full report,
-- so their text cannot stand in for it (their numbers still feed the financial marts).

with universe as (

    select * from {{ ref('screening_universe') }}

),

filings as (

    select * from {{ ref('int_sec_fsds__annual_filings') }}
    where form_type = '10-K'
      and fiscal_year between {{ var('scope_first_fiscal_year') }}
          and {{ var('scope_last_fiscal_year') }}

)

select
    filings.accession_number,
    filings.cik,
    universe.company_name,
    universe.sector_key,
    filings.fiscal_year,
    filings.period_end_date,
    filings.filed_date

from filings
inner join universe
    on universe.cik = filings.cik
qualify row_number() over (
    partition by filings.cik, filings.fiscal_year
    order by filings.accepted_at desc
) = 1
