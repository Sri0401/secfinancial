-- The metric_keys() macro (one metric_annual column per key) and the xbrl_metrics seed must
-- list the same metrics. Returns every key that is in one but not the other.

with seed as (

    select metric_key from {{ ref('xbrl_metrics') }}

),

macro_list as (

    {%- for key in metric_keys() %}
    select '{{ key }}' as metric_key{{ " union all" if not loop.last }}
    {%- endfor %}

)

select metric_key, 'missing from metric_keys() macro' as problem
from seed
where metric_key not in (select metric_key from macro_list)

union all

select metric_key, 'missing from xbrl_metrics seed' as problem
from macro_list
where metric_key not in (select metric_key from seed)
