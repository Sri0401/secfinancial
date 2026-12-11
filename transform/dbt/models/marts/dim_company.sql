-- One row per company in the screening universe, described as of its latest annual report.

with filings as (

    select * from {{ ref('int_sec_fsds__annual_filings') }}

),

submissions as (

    select * from {{ ref('stg_sec_fsds__submissions') }}

),

latest_filing as (

    select *
    from filings
    qualify row_number() over (partition by cik order by accepted_at desc) = 1

),

coverage as (

    select
        cik,
        min(fiscal_year)                as first_fiscal_year,
        max(fiscal_year)                as last_fiscal_year,
        count(distinct fiscal_year)     as n_fiscal_years

    from filings
    group by cik

)

select
    latest_filing.cik,
    latest_filing.company_name,
    latest_filing.sic_code,
    latest_filing.sector_key,
    submissions.business_country,
    submissions.business_state,
    submissions.incorporation_country,
    submissions.incorporation_state,
    submissions.filer_status,
    submissions.fiscal_year_end_mmdd,
    coverage.first_fiscal_year,
    coverage.last_fiscal_year,
    coverage.n_fiscal_years,
    latest_filing.accession_number      as latest_accession_number,
    latest_filing.filed_date            as latest_filed_date

from latest_filing
inner join submissions
    on submissions.accession_number = latest_filing.accession_number
inner join coverage
    on coverage.cik = latest_filing.cik
