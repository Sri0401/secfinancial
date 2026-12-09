-- One row per line of a filing's rendered statements: where each tag appears and its label.

with source as (

    select * from {{ source('sec_fsds', 'pre') }}

),

renamed as (

    select
        adsh                       as accession_number,
        cast(report as integer)    as report_number,
        cast(line as integer)      as line_number,
        -- BS balance sheet, IS income, CF cash flow, EQ equity, CI comprehensive income,
        -- SI schedule of investments, UN unclassifiable.
        stmt                       as statement_code,
        {{ flag('inpth') }}        as is_parenthetical,
        rfile                      as rendered_file_type,
        tag,
        version                    as taxonomy_version,
        plabel                     as presentation_label,
        {{ flag('negating') }}     as is_negated,
        _source_quarter            as source_quarter

    from source

)

select * from renamed
