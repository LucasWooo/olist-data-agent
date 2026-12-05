-- Fail if any cleaned order timestamps are inverted or max purchase date != 2026-11-30
with invalid_orders as (
    select order_id
    from {{ ref('fct_orders') }}
    where (order_approved_at is not null and order_approved_at < order_purchase_timestamp)
       or (order_delivered_carrier_date is not null and order_purchase_timestamp > order_delivered_carrier_date)
       or (order_delivered_carrier_date is not null and order_approved_at is not null and order_delivered_carrier_date < order_approved_at)
       or (order_delivered_customer_date is not null and order_delivered_carrier_date is not null and order_delivered_customer_date < order_delivered_carrier_date)
       or (order_delivered_customer_date is not null and order_purchase_timestamp > order_delivered_customer_date)
),
date_bound as (
    select max(order_purchase_date) as max_dt
    from {{ ref('fct_orders') }}
)
select 'timestamp_inversion' as failure_type, order_id as detail
from invalid_orders
union all
select 'max_date_mismatch' as failure_type, cast(max_dt as varchar) as detail
from date_bound
where max_dt <> date '2026-11-30'
