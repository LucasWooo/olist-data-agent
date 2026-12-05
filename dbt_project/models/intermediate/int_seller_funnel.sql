select
    cd.seller_id,
    cd.mql_id,
    mql.first_contact_date,
    cd.won_date,
    date_diff('day', mql.first_contact_date, cast(cd.won_date as date)) as days_to_close,
    mql.origin,
    mql.landing_page_id,
    cd.sdr_id,
    cd.sr_id,
    cd.business_segment,
    cd.lead_type,
    cd.lead_behaviour_profile,
    cd.has_company,
    cd.has_gtin,
    cd.average_stock,
    cd.business_type,
    cd.declared_product_catalog_size,
    cd.declared_monthly_revenue
from {{ ref('stg_closed_deals') }} cd
left join {{ ref('stg_marketing_qualified_leads') }} mql
    on cd.mql_id = mql.mql_id
