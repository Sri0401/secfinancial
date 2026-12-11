-- Standardised annual metrics: one value per company, fiscal year and metric, resolved from
-- the many XBRL tags filers use for the same concept.
--
-- Filers tag one concept in different ways (revenue alone appears as `Revenues`,
-- `RevenueFromContractWithCustomerExcludingAssessedTax`, ...). The `xbrl_tag_priority` seed
-- ranks the acceptable tags for each metric; the highest-ranked tag a filing reports wins.
--
-- Only company-wide, current-period facts are used: no segments, no co-registrants, the
-- period the report covers (a full year for flows, the year-end date for balances), the
-- metric's unit, and standard us-gaap tags (a company-defined tag is never trusted).
--
-- When a period is reported more than once (an original 10-K and a 10-K/A restating it), the
-- latest filing that reports the metric wins. A 10-K/A that only adds Part III text reports
-- no financial facts, so the original's values stand.

with filings as (

    select * from {{ ref('int_sec_fsds__annual_filings') }}

),

facts as (

    select * from {{ ref('stg_sec_fsds__facts') }}
    where segments is null
      and coregistrant is null
      and value is not null
      and taxonomy_version like 'us-gaap/%'

),

metrics as (

    select * from {{ ref('xbrl_metrics') }}

),

tag_priority as (

    select * from {{ ref('xbrl_tag_priority') }}

),

candidates as (

    select
        filings.cik,
        filings.fiscal_year,
        filings.period_end_date,
        tag_priority.metric_key,
        facts.value,
        metrics.unit_of_measure,
        facts.tag                   as source_tag,
        tag_priority.priority       as source_tag_priority,
        filings.accession_number    as source_accession_number,
        filings.form_type           as source_form_type,
        filings.filed_date          as source_filed_date,
        filings.accepted_at         as source_accepted_at,
        facts.taxonomy_version

    from filings
    inner join facts
        on  facts.accession_number = filings.accession_number
        -- FSDS rounds both dates to the nearest month end, so they compare exactly.
        and facts.period_end_date = filings.period_end_date
    inner join tag_priority
        on tag_priority.tag = facts.tag
    inner join metrics
        on  metrics.metric_key = tag_priority.metric_key
        and metrics.unit_of_measure = facts.unit_of_measure
        and facts.duration_quarters = case metrics.period_type when 'instant' then 0 else 4 end

)

select
    cik,
    fiscal_year,
    period_end_date,
    metric_key,
    value,
    unit_of_measure,
    source_tag,
    source_tag_priority,
    source_accession_number,
    source_form_type,
    source_filed_date

from candidates
qualify row_number() over (
    partition by cik, fiscal_year, metric_key
    order by
        source_accepted_at desc,
        source_tag_priority,
        -- The same fact can be filed under two taxonomy versions; the newer one is kept.
        taxonomy_version desc
) = 1
