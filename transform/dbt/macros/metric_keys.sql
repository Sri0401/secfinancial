{#
  The standardised metrics, in display order. metric_annual pivots one column per key, so the
  list has to be known when SQL is compiled, before any seed is loaded. The test
  metric_keys_match_seed fails if this list and the xbrl_metrics seed drift apart.
#}
{% macro metric_keys() %}
  {{ return([
    'revenue', 'cost_of_revenue', 'gross_profit', 'research_and_development',
    'selling_general_and_administrative', 'selling_and_marketing', 'general_and_administrative',
    'operating_expenses', 'operating_income', 'interest_expense', 'pretax_income', 'income_tax',
    'net_income', 'eps_diluted', 'diluted_shares', 'depreciation_and_amortization', 'depreciation',
    'amortization_of_intangibles', 'share_based_compensation', 'cash_from_operations', 'capital_expenditure',
    'cash_from_investing', 'cash_from_financing', 'share_repurchases', 'acquisitions',
    'cash_and_equivalents', 'short_term_investments', 'accounts_receivable', 'inventory',
    'current_assets', 'total_assets', 'goodwill', 'accounts_payable', 'deferred_revenue_current',
    'current_liabilities', 'long_term_debt_current', 'long_term_debt_noncurrent',
    'total_liabilities', 'stockholders_equity', 'liabilities_and_equity',
  ]) }}
{% endmacro %}
