select
    mql_id,
    seller_id,
    sdr_id,
    sr_id,
    won_date + interval '{{ var("date_shift_days") }} days' as won_date,
    lower(trim(business_segment)) as business_segment,
    lower(trim(lead_type)) as lead_type,
    lower(trim(lead_behaviour_profile)) as lead_behaviour_profile,
    has_company,
    has_gtin,
    average_stock,
    lower(trim(business_type)) as business_type,
    cast(declared_product_catalog_size as double) as declared_product_catalog_size,
    cast(declared_monthly_revenue as double) as declared_monthly_revenue
from {{ source('raw', 'raw_closed_deals') }}
