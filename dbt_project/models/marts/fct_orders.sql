with orders as (
    select * from {{ ref('stg_orders') }}
),

customers as (
    select * from {{ ref('stg_customers') }}
),

payments as (
    select * from {{ ref('int_order_payments_agg') }}
),

items as (
    select * from {{ ref('int_order_items_agg') }}
),

reviews as (
    select * from {{ ref('int_order_reviews_agg') }}
),

products as (
    select product_id, product_category_name_en from {{ ref('dim_products') }}
),

sellers as (
    select seller_id, seller_state from {{ ref('dim_sellers') }}
)

select
    o.order_id,
    o.customer_id,
    c.customer_unique_id,
    c.customer_state,
    c.customer_city,
    o.order_status,
    o.order_purchase_timestamp,
    o.order_purchase_date,
    o.order_purchase_month,
    o.order_approved_at,
    o.order_delivered_carrier_date,
    o.order_delivered_customer_date,
    o.order_estimated_delivery_date,
    o.has_timestamp_anomaly,

    -- Item & product/seller attributes (pre-aggregated to order grain)
    coalesce(it.items_count, 0) as items_count,
    coalesce(it.distinct_products_count, 0) as distinct_products_count,
    coalesce(it.distinct_sellers_count, 0) as distinct_sellers_count,
    it.primary_product_id,
    coalesce(p.product_category_name_en, 'uncategorized') as primary_product_category_en,
    it.primary_seller_id,
    s.seller_state as primary_seller_state,
    it.min_shipping_limit_date,

    -- Payment attributes (pre-aggregated to order grain)
    coalesce(pay.total_payment_value, 0.0) as total_payment_value,
    coalesce(pay.max_payment_installments, 0) as max_payment_installments,
    coalesce(pay.payment_records_count, 0) as payment_records_count,
    coalesce(pay.is_mixed_payment, false) as is_mixed_payment,
    coalesce(pay.primary_payment_type, 'unknown') as primary_payment_type,
    coalesce(pay.is_high_installment, false) as is_high_installment,

    -- Explicit 3-stage GMV metrics
    coalesce(it.items_price_total, 0.0) as items_price_total,
    coalesce(it.items_freight_total, 0.0) as items_freight_total,
    coalesce(it.items_gmv_total, pay.total_payment_value, 0.0) as placed_gmv,
    case
        when o.order_approved_at is not null
            and o.order_status not in ('canceled', 'unavailable')
            then coalesce(pay.total_payment_value, it.items_gmv_total, 0.0)
        else 0.0
    end as approved_gmv,
    case
        when o.order_status = 'delivered'
            then coalesce(pay.total_payment_value, it.items_gmv_total, 0.0)
        else 0.0
    end as delivered_gmv,

    -- Review metrics (pre-aggregated to order grain)
    rev.avg_review_score,
    rev.min_review_score,
    coalesce(rev.has_one_star_review, false) as has_one_star_review,

    -- Fulfillment delay breakdown
    case
        when o.order_approved_at is not null and o.order_delivered_carrier_date is not null
            then date_diff('day', o.order_approved_at, o.order_delivered_carrier_date)
        else null
    end as seller_prep_days,
    case
        when o.order_delivered_carrier_date is not null and it.min_shipping_limit_date is not null
            then date_diff('day', it.min_shipping_limit_date, o.order_delivered_carrier_date)
        else null
    end as seller_prep_delay_days,
    case
        when o.order_delivered_carrier_date is not null and o.order_delivered_customer_date is not null
            then date_diff('day', o.order_delivered_carrier_date, o.order_delivered_customer_date)
        else null
    end as carrier_transit_days,
    case
        when o.order_delivered_customer_date is not null and o.order_estimated_delivery_date is not null
            then date_diff('day', o.order_estimated_delivery_date, o.order_delivered_customer_date)
        else null
    end as delivery_delay_days,

    -- Operational flags
    (o.order_status = 'delivered') as is_delivered,
    (o.order_status = 'canceled') as is_canceled,
    coalesce(
        o.order_delivered_carrier_date is not null
        and it.min_shipping_limit_date is not null
        and o.order_delivered_carrier_date > it.min_shipping_limit_date,
        false
    ) as is_seller_ship_late,
    coalesce(
        o.order_delivered_customer_date is not null
        and o.order_estimated_delivery_date is not null
        and o.order_delivered_customer_date > o.order_estimated_delivery_date,
        false
    ) as is_delivery_late,
    (
        o.order_status = 'delivered'
        and not o.has_timestamp_anomaly
        and not coalesce(
            o.order_delivered_carrier_date is not null
            and it.min_shipping_limit_date is not null
            and o.order_delivered_carrier_date > it.min_shipping_limit_date,
            false
        )
        and not coalesce(
            o.order_delivered_customer_date is not null
            and o.order_estimated_delivery_date is not null
            and o.order_delivered_customer_date > o.order_estimated_delivery_date,
            false
        )
        and coalesce(rev.avg_review_score, 5.0) >= 4.0
    ) as is_perfect_order

from orders o
left join customers c
    on o.customer_id = c.customer_id
left join payments pay
    on o.order_id = pay.order_id
left join items it
    on o.order_id = it.order_id
left join reviews rev
    on o.order_id = rev.order_id
left join products p
    on it.primary_product_id = p.product_id
left join sellers s
    on it.primary_seller_id = s.seller_id
