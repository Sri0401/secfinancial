-- One row per XBRL tag definition (tag, taxonomy version).
-- Each quarterly data set repeats the definitions its filings used, so the same
-- (tag, version) appears in many quarters with the same attributes; keep the latest copy.

with source as (

    select * from {{ source('sec_fsds', 'tag') }}

),

renamed as (

    select
        tag,
        version                 as taxonomy_version,
        -- custom tags are defined by the filer (version = its accession number), not a taxonomy.
        {{ flag('custom') }}    as is_custom,
        {{ flag('abstract') }}  as is_abstract,
        datatype                as data_type,
        -- I = instant (point in time, e.g. balance sheet), D = duration (e.g. revenue).
        iord                    as instant_or_duration,
        -- C = credit, D = debit balance.
        crdr                    as credit_or_debit,
        tlabel                  as tag_label,
        doc                     as tag_documentation,
        _source_quarter         as source_quarter

    from source

)

select * from renamed
qualify row_number() over (partition by tag, taxonomy_version order by source_quarter desc) = 1
