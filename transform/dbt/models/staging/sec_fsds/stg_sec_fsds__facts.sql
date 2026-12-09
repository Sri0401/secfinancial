-- One row per numeric XBRL fact reported in a filing (the FSDS `num` table, ~92M rows for
-- 2019-2025). Kept as a view: downstream models filter to in-scope filings before scanning.

with source as (

    select * from {{ source('sec_fsds', 'num') }}

),

renamed as (

    select
        adsh                                 as accession_number,
        tag,
        version                              as taxonomy_version,
        -- End date of the fact's period (for instants, the date itself).
        {{ parse_yyyymmdd('ddate') }}        as period_end_date,
        -- Length of the period in quarters: 0 = instant, 1 = a quarter, 4 = a year.
        cast(qtrs as integer)                as duration_quarters,
        uom                                  as unit_of_measure,
        -- Dimensional qualifiers (e.g. a business segment); NULL = the company-wide total.
        segments,
        -- Co-registrant the fact belongs to; NULL = the filer itself.
        coreg                                as coregistrant,
        -- Strict cast: a value that does not parse fails the build instead of becoming NULL.
        cast(value as {{ type_amount() }})   as value,
        footnote,
        _source_quarter                      as source_quarter

    from source

)

select * from renamed
