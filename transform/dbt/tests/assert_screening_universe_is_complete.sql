-- Every company in the screening universe must have one 10-K to download for each fiscal year
-- in the window. Returns the companies that do not.

select
    universe.cik,
    universe.company_name,
    count(filings.accession_number) as n_filings

from {{ ref('screening_universe') }} as universe
left join {{ ref('screening_filings') }} as filings
    on filings.cik = universe.cik
group by universe.cik, universe.company_name
having count(filings.accession_number)
    <> {{ var('scope_last_fiscal_year') - var('scope_first_fiscal_year') + 1 }}
