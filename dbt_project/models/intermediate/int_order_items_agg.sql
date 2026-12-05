with items as (
    select * from {{ ref('stg_order_items') }}
),

ranked_items as (
    select
        order_id,
        seller_id,
        product_id,
        row_number() over (
            partition by order_id
            order by total_item_value desc, order_item_id asc
        ) as rn
    from items
),

agg as (
    select
        order_id,
        count(*) as items_count,
        count(distinct product_id) as distinct_products_count,
        count(distinct seller_id) as distinct_sellers_count,
        sum(price) as items_price_total,
        sum(freight_value) as items_freight_total,
        sum(total_item_value) as items_gmv_total,
        min(shipping_limit_date) as min_shipping_limit_date
    from items
    group by order_id
)

select
    a.order_id,
    a.items_count,
    a.distinct_products_count,
    a.distinct_sellers_count,
    a.items_price_total,
    a.items_freight_total,
    a.items_gmv_total,
    a.min_shipping_limit_date,
    r.seller_id as primary_seller_id,
    r.product_id as primary_product_id
from agg a
left join ranked_items r
    on a.order_id = r.order_id and r.rn = 1
