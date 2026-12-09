{#
  Fails for every combination of `columns` that appears more than once.
  NULLs count as equal, matching how FSDS documents its keys (e.g. num's segments/coreg).
#}
{% test unique_combination(model, columns) %}

select
    {{ columns | join(', ') }},
    count(*) as n_rows
from {{ model }}
group by {{ columns | join(', ') }}
having count(*) > 1

{% endtest %}
