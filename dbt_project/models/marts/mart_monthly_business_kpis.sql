select
    order_purchase_month,
    customer_state,
    primary_product_category_en as product_category_name_en,
    count(*) as total_orders,
    sum(case when is_delivered then 1 else 0 end) as delivered_orders,
    sum(case when is_canceled then 1 else 0 end) as canceled_orders,
    sum(case when is_perfect_order then 1 else 0 end) as perfect_orders,
    count(distinct customer_unique_id) as unique_customers,
    sum(placed_gmv) as placed_gmv,
    sum(approved_gmv) as approved_gmv,
    sum(delivered_gmv) as delivered_gmv,
    sum(total_payment_value) as total_payment_value,
    sum(items_freight_total) as total_freight_value,
    sum(approved_gmv) / nullif(count(*), 0) as avg_order_value,
    sum(case when is_perfect_order then 1.0 else 0.0 end) / nullif(count(*), 0) as perfect_order_rate,
    sum(case when is_canceled then 1.0 else 0.0 end) / nullif(count(*), 0) as cancel_rate,
    sum(case when has_one_star_review then 1.0 else 0.0 end) / nullif(count(*), 0) as one_star_review_rate,
    avg(avg_review_score) as avg_review_score,
    avg(delivery_delay_days) as avg_delivery_delay_days
from {{ ref('fct_orders') }}
group by
    order_purchase_month,
    customer_state,
    primary_product_category_en
