{#
  Warehouse-portable helpers. DealLens runs on DuckDB locally and BigQuery in GCP, so any
  SQL that differs between them goes through adapter.dispatch here, not inline in models.
#}

{# FSDS dates are text in YYYYMMDD form. Returns NULL for values that are not valid dates. #}
{% macro parse_yyyymmdd(column) %}
  {{ return(adapter.dispatch('parse_yyyymmdd', 'deallens')(column)) }}
{% endmacro %}

{% macro duckdb__parse_yyyymmdd(column) %}
  cast(try_strptime({{ column }}, '%Y%m%d') as date)
{% endmacro %}

{% macro bigquery__parse_yyyymmdd(column) %}
  safe.parse_date('%Y%m%d', {{ column }})
{% endmacro %}


{#
  Exact type for reported amounts. FSDS values carry up to 4 decimal places and can exceed
  the 18-digit precision of a default DECIMAL, so floats and default numerics are not used.
#}
{% macro type_amount() %}
  {{ return(adapter.dispatch('type_amount', 'deallens')()) }}
{% endmacro %}

{% macro duckdb__type_amount() %}decimal(38, 4){% endmacro %}

{% macro bigquery__type_amount() %}bignumeric{% endmacro %}


{#
  Ratios (margins, growth rates, multiples) are 8-byte floats: they are derived, not
  reported, so exact decimals buy nothing. NULL when the denominator is zero or NULL.
#}
{% macro type_ratio() %}
  {{ return(adapter.dispatch('type_ratio', 'deallens')()) }}
{% endmacro %}

{% macro duckdb__type_ratio() %}double{% endmacro %}

{% macro bigquery__type_ratio() %}float64{% endmacro %}

{% macro ratio(numerator, denominator) %}
  (cast({{ numerator }} as {{ type_ratio() }}) / nullif(cast({{ denominator }} as {{ type_ratio() }}), 0))
{% endmacro %}


{# FSDS booleans are the text '1' / '0'. #}
{% macro flag(column) %}
  ({{ column }} = '1')
{% endmacro %}
