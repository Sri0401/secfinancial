-- One row per company, fiscal year and standardised metric, with the filing and XBRL tag
-- the value came from. This is the long-form fact table agents and the golden-set generator
-- cite: every value traces back to one tag in one SEC filing.

with metric_values as (

    select * from {{ ref('int_xbrl_concept_map') }}

),

metrics as (

    select * from {{ ref('xbrl_metrics') }}

)

select
    metric_values.cik,
    metric_values.fiscal_year,
    metric_values.period_end_date,
    metric_values.metric_key,
    metrics.metric_label,
    metrics.statement,
    metric_values.value,
    metric_values.unit_of_measure,
    metric_values.source_tag,
    metric_values.source_tag_priority,
    metric_values.source_accession_number,
    metric_values.source_form_type,
    metric_values.source_filed_date

from metric_values
inner join metrics
    on metrics.metric_key = metric_values.metric_key
