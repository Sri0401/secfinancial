-- One row per filing. Types the bronze text and keeps lineage back to the source zip.

with source as (

    select * from {{ source('sec_fsds', 'sub') }}

),

renamed as (

    select
        adsh                                                    as accession_number,
        cast(cik as integer)                                    as cik,
        name                                                    as company_name,
        {{ dbt.safe_cast('sic', api.Column.translate_type('integer')) }} as sic_code,
        countryba                                               as business_country,
        stprba                                                  as business_state,
        cityba                                                  as business_city,
        countryinc                                              as incorporation_country,
        stprinc                                                 as incorporation_state,
        ein                                                     as employer_id,
        former                                                  as former_name,
        {{ parse_yyyymmdd('changed') }}                         as name_changed_date,
        afs                                                     as filer_status,
        {{ flag('wksi') }}                                      as is_well_known_seasoned_issuer,
        fye                                                     as fiscal_year_end_mmdd,
        form                                                    as form_type,
        {{ parse_yyyymmdd('period') }}                          as period_end_date,
        {{ dbt.safe_cast('fy', api.Column.translate_type('integer')) }} as fiscal_year,
        fp                                                      as fiscal_period,
        {{ parse_yyyymmdd('filed') }}                           as filed_date,
        cast(accepted as timestamp)                             as accepted_at,
        -- TRUE when the filing was amended before the quarter's data set was cut.
        {{ flag('prevrpt') }}                                   as was_amended,
        {{ flag('detail') }}                                    as has_detail_tagging,
        instance                                                as xbrl_instance_file,
        cast(nciks as integer)                                  as n_ciks,
        aciks                                                   as additional_ciks,
        _source_quarter                                         as source_quarter,
        _source_url                                             as source_url,
        _source_sha256                                          as source_sha256,
        _retrieved_at                                           as retrieved_at

    from source

)

select * from renamed
