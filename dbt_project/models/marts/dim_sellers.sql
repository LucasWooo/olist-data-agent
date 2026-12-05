select
    s.seller_id,
    s.seller_zip_code_prefix,
    s.seller_city,
    s.seller_state,
    g.geolocation_lat as seller_lat,
    g.geolocation_lng as seller_lng,
    (sf.mql_id is not null) as is_funnel_acquired,
    sf.mql_id,
    sf.first_contact_date,
    sf.won_date,
    sf.days_to_close,
    sf.origin as funnel_origin,
    sf.business_segment,
    sf.lead_type,
    sf.lead_behaviour_profile,
    sf.has_company,
    sf.has_gtin,
    sf.average_stock,
    sf.business_type,
    sf.declared_product_catalog_size,
    sf.declared_monthly_revenue
from {{ ref('stg_sellers') }} s
left join {{ ref('int_seller_funnel') }} sf
    on s.seller_id = sf.seller_id
left join {{ ref('stg_geolocation') }} g
    on s.seller_zip_code_prefix = g.geolocation_zip_code_prefix
