-- One row per company and fiscal year: the standardised metrics side by side, plus the
-- ratios and growth rates deal screening asks about (margins, EBITDA proxy, free cash flow,
-- leverage, YoY growth, 3-year CAGR).
--
-- Reported amounts stay exact decimals; derived ratios are floats. Growth rates compare a
-- fiscal year with the one exactly 1 (or 3) years earlier; a gap in a company's filings gives
-- NULL, never a growth rate over a different span.

{%- set metric_columns = metric_keys() %}

with facts as (

    select * from {{ ref('fct_financial_facts') }}

),

companies as (

    select * from {{ ref('dim_company') }}

),

pivoted as (

    select
        cik,
        fiscal_year,
        max(period_end_date) as period_end_date,
        {%- for key in metric_columns %}
        max(case when metric_key = '{{ key }}' then value end) as {{ key }}{{ "," if not loop.last }}
        {%- endfor %}

    from facts
    group by cik, fiscal_year

),

resolved as (

    select
        *,
        -- Filers that do not tag gross profit get revenue minus cost of revenue.
        coalesce(gross_profit, revenue - cost_of_revenue)               as gross_profit_resolved,
        gross_profit is null and revenue is not null
            and cost_of_revenue is not null                             as is_gross_profit_derived,
        coalesce(
            selling_general_and_administrative,
            selling_and_marketing + general_and_administrative
        )                                                               as sga_resolved,
        -- Filers that do not tag total D&A often tag depreciation and intangible amortization
        -- separately (775 in-scope 10-Ks in 2019-2025).
        coalesce(
            depreciation_and_amortization,
            depreciation + coalesce(amortization_of_intangibles, 0)
        )                                                               as da_resolved,
        depreciation_and_amortization is null
            and depreciation is not null                                as is_da_derived

    from pivoted

),

derived as (

    select
        *,
        -- EBITDA proxy: operating income plus depreciation and amortization.
        operating_income + da_resolved                                  as ebitda,
        cash_from_operations - capital_expenditure                      as free_cash_flow,
        -- NULL when the filer tags no debt at all: that may mean no debt, or untagged debt.
        case
            when long_term_debt_current is not null or long_term_debt_noncurrent is not null
            then coalesce(long_term_debt_current, 0) + coalesce(long_term_debt_noncurrent, 0)
        end                                                             as total_debt

    from resolved

),

with_ratios as (

    select
        *,
        total_debt - cash_and_equivalents - coalesce(short_term_investments, 0) as net_debt,
        {{ ratio('gross_profit_resolved', 'revenue') }}                 as gross_margin,
        {{ ratio('operating_income', 'revenue') }}                      as operating_margin,
        {{ ratio('net_income', 'revenue') }}                            as net_margin,
        {{ ratio('ebitda', 'revenue') }}                                as ebitda_margin,
        {{ ratio('free_cash_flow', 'revenue') }}                        as fcf_margin,
        {{ ratio('research_and_development', 'revenue') }}              as rnd_to_revenue,
        {{ ratio('sga_resolved', 'revenue') }}                          as sga_to_revenue,
        {{ ratio('share_based_compensation', 'revenue') }}              as sbc_to_revenue,
        -- Cash conversion: how much of EBITDA turns into free cash flow.
        case when ebitda > 0 then {{ ratio('free_cash_flow', 'ebitda') }} end
                                                                        as fcf_to_ebitda

    from derived

),

with_leverage as (

    select
        *,
        -- Leverage is undefined for zero or negative EBITDA.
        case when ebitda > 0 then {{ ratio('net_debt', 'ebitda') }} end as net_debt_to_ebitda

    from with_ratios

)

select
    current_year.cik,
    companies.company_name,
    companies.sector_key,
    current_year.fiscal_year,
    current_year.period_end_date,
    {%- set resolved = ['gross_profit', 'selling_general_and_administrative', 'depreciation_and_amortization'] %}
    {%- for key in metric_columns if key not in resolved %}
    current_year.{{ key }},
    {%- endfor %}
    current_year.gross_profit_resolved                                  as gross_profit,
    current_year.is_gross_profit_derived,
    current_year.sga_resolved                                           as selling_general_and_administrative,
    current_year.da_resolved                                            as depreciation_and_amortization,
    current_year.is_da_derived,
    current_year.ebitda,
    current_year.free_cash_flow,
    current_year.total_debt,
    current_year.net_debt,
    current_year.gross_margin,
    current_year.operating_margin,
    current_year.net_margin,
    current_year.ebitda_margin,
    current_year.fcf_margin,
    current_year.rnd_to_revenue,
    current_year.sga_to_revenue,
    current_year.sbc_to_revenue,
    current_year.fcf_to_ebitda,
    current_year.net_debt_to_ebitda,
    case when prior_year.revenue > 0
        then {{ ratio('current_year.revenue', 'prior_year.revenue') }} - 1
    end                                                                 as revenue_growth_yoy,
    current_year.gross_margin - prior_year.gross_margin                 as gross_margin_change_yoy,
    case when three_years_prior.revenue > 0 and current_year.revenue > 0
        then power(
            {{ ratio('current_year.revenue', 'three_years_prior.revenue') }},
            cast(1 as {{ type_ratio() }}) / 3
        ) - 1
    end                                                                 as revenue_cagr_3y

from with_leverage as current_year
inner join companies
    on companies.cik = current_year.cik
left join with_leverage as prior_year
    on  prior_year.cik = current_year.cik
    and prior_year.fiscal_year = current_year.fiscal_year - 1
left join with_leverage as three_years_prior
    on  three_years_prior.cik = current_year.cik
    and three_years_prior.fiscal_year = current_year.fiscal_year - 3
