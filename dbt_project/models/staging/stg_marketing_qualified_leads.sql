select
    mql_id,
    cast(first_contact_date + interval '{{ var("date_shift_days") }} days' as date) as first_contact_date,
    landing_page_id,
    coalesce(nullif(lower(trim(origin)), ''), 'unknown') as origin
from {{ source('raw', 'raw_marketing_qualified_leads') }}
