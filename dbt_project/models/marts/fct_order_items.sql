select
    oi.order_id,
    oi.order_item_id,
    oi.product_id,
    oi.seller_id,
    o.customer_id,
    c.customer_unique_id,
    c.customer_state,
    p.product_category_name_en,
    s.seller_state,
    o.order_status,
    o.order_purchase_timestamp,
    o.order_purchase_date,
    o.order_purchase_month,
    oi.shipping_limit_date,
    oi.price,
    oi.freight_value,
    oi.total_item_value,
    (
        o.order_delivered_carrier_date is not null
        and o.order_delivered_carrier_date > oi.shipping_limit_date
    ) as is_seller_ship_late
from {{ ref('stg_order_items') }} oi
inner join {{ ref('stg_orders') }} o
    on oi.order_id = o.order_id
left join {{ ref('stg_customers') }} c
    on o.customer_id = c.customer_id
left join {{ ref('stg_products') }} p
    on oi.product_id = p.product_id
left join {{ ref('stg_sellers') }} s
    on oi.seller_id = s.seller_id
