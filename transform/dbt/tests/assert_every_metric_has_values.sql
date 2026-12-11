-- Every standardised metric must have at least one value. A metric with none means its seed
-- rows do not match how FSDS reports it (e.g. EPS facts are in USD, not USD/shares), which
-- drops the metric silently. Skipped on tiny data sets such as CI's, where gaps are normal.

select metrics.metric_key

from {{ ref('xbrl_metrics') }} as metrics
left join {{ ref('fct_financial_facts') }} as facts
    on facts.metric_key = metrics.metric_key
where (select count(*) from {{ ref('metric_annual') }}) > 100
group by metrics.metric_key
having count(facts.metric_key) = 0
