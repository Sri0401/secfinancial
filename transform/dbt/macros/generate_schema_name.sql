{#
  Use the configured schema name as is (staging, reference, ...), not dbt's default
  "<target_schema>_<custom_schema>", so layer names are the same in every environment.
#}
{% macro generate_schema_name(custom_schema_name, node) -%}
  {%- if custom_schema_name is none -%}
    {{ target.schema }}
  {%- else -%}
    {{ custom_schema_name | trim }}
  {%- endif -%}
{%- endmacro %}
