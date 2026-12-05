with source as (
    select * from {{ source('raw', 'raw_orders') }}
),

flagged as (
    select
        order_id,
        customer_id,
        lower(trim(order_status)) as order_status,
        order_purchase_timestamp + interval '{{ var("date_shift_days") }} days' as order_purchase_timestamp,
        case
            when order_approved_at is not null
                and order_approved_at < order_purchase_timestamp
                then null
            else order_approved_at + interval '{{ var("date_shift_days") }} days'
        end as order_approved_at,
        case
            when order_delivered_carrier_date is not null and (
                order_delivered_carrier_date < order_purchase_timestamp
                or (order_approved_at is not null and order_delivered_carrier_date < order_approved_at)
                or (order_delivered_customer_date is not null and order_delivered_carrier_date > order_delivered_customer_date)
            ) then null
            else order_delivered_carrier_date + interval '{{ var("date_shift_days") }} days'
        end as order_delivered_carrier_date,
        case
            when order_delivered_customer_date is not null and (
                order_delivered_customer_date < order_purchase_timestamp
                or (order_approved_at is not null and order_delivered_customer_date < order_approved_at)
            ) then null
            else order_delivered_customer_date + interval '{{ var("date_shift_days") }} days'
        end as order_delivered_customer_date,
        order_estimated_delivery_date + interval '{{ var("date_shift_days") }} days' as order_estimated_delivery_date,
        (
            (order_approved_at is not null and order_approved_at < order_purchase_timestamp)
            or (order_delivered_carrier_date is not null and order_delivered_carrier_date < order_purchase_timestamp)
            or (order_delivered_carrier_date is not null and order_approved_at is not null and order_delivered_carrier_date < order_approved_at)
            or (order_delivered_customer_date is not null and order_delivered_carrier_date is not null and order_delivered_customer_date < order_delivered_carrier_date)
            or (order_delivered_customer_date is not null and order_approved_at is not null and order_delivered_customer_date < order_approved_at)
            or (order_delivered_customer_date is not null and order_delivered_customer_date < order_purchase_timestamp)
        ) as has_timestamp_anomaly
    from source
)

select
    order_id,
    customer_id,
    order_status,
    order_purchase_timestamp,
    cast(order_purchase_timestamp as date) as order_purchase_date,
    cast(date_trunc('month', order_purchase_timestamp) as date) as order_purchase_month,
    order_approved_at,
    order_delivered_carrier_date,
    order_delivered_customer_date,
    order_estimated_delivery_date,
    has_timestamp_anomaly
from flagged
