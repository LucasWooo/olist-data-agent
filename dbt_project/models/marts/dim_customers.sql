with orders_with_cust as (
    select
        c.customer_unique_id,
        c.customer_zip_code_prefix,
        c.customer_city,
        c.customer_state,
        o.order_id,
        o.order_status,
        o.order_purchase_timestamp
    from {{ ref('stg_customers') }} c
    left join {{ ref('stg_orders') }} o
        on c.customer_id = o.customer_id
)

select
    customer_unique_id,
    any_value(customer_zip_code_prefix) as customer_zip_code_prefix,
    any_value(customer_city) as customer_city,
    any_value(customer_state) as customer_state,
    count(distinct order_id) as total_orders,
    count(distinct case when order_status = 'delivered' then order_id end) as delivered_orders,
    (count(distinct order_id) >= 2) as is_repeat_customer,
    min(order_purchase_timestamp) as first_order_at,
    max(order_purchase_timestamp) as last_order_at
from orders_with_cust
group by customer_unique_id
