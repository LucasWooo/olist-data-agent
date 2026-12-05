with seller_order_items as (
    select
        oi.order_purchase_month,
        oi.seller_id,
        oi.order_id,
        count(*) as seller_items_in_order,
        sum(oi.total_item_value) as seller_order_gmv,
        bool_or(oi.is_seller_ship_late) as is_seller_ship_late
    from {{ ref('fct_order_items') }} oi
    group by
        oi.order_purchase_month,
        oi.seller_id,
        oi.order_id
),

seller_order_enriched as (
    select
        soi.order_purchase_month,
        soi.seller_id,
        soi.order_id,
        soi.seller_items_in_order,
        soi.seller_order_gmv,
        soi.is_seller_ship_late,
        fo.is_canceled,
        fo.has_one_star_review,
        fo.avg_review_score,
        fo.is_high_installment,
        fo.max_payment_installments
    from seller_order_items soi
    inner join {{ ref('fct_orders') }} fo
        on soi.order_id = fo.order_id
),

monthly_agg as (
    select
        order_purchase_month,
        seller_id,
        count(distinct order_id) as active_orders_count,
        sum(seller_items_in_order) as items_sold_count,
        sum(seller_order_gmv) as monthly_gmv,
        sum(case when is_canceled then 1 else 0 end) as canceled_orders_count,
        sum(case when has_one_star_review then 1 else 0 end) as one_star_orders_count,
        avg(avg_review_score) as avg_review_score,
        sum(case when is_high_installment then 1 else 0 end) as high_installment_orders_count,
        sum(case when is_seller_ship_late then 1 else 0 end) as late_ship_orders_count,
        sum(case when is_canceled then 1.0 else 0.0 end) / nullif(count(distinct order_id), 0) as cancel_rate,
        sum(case when has_one_star_review then 1.0 else 0.0 end) / nullif(count(distinct order_id), 0) as one_star_review_rate,
        sum(case when is_high_installment then 1.0 else 0.0 end) / nullif(count(distinct order_id), 0) as high_installment_rate,
        sum(case when is_seller_ship_late then 1.0 else 0.0 end) / nullif(count(distinct order_id), 0) as late_ship_rate
    from seller_order_enriched
    group by
        order_purchase_month,
        seller_id
)

select
    m.order_purchase_month,
    m.seller_id,
    ds.seller_state,
    ds.is_funnel_acquired,
    ds.business_segment,
    ds.funnel_origin,
    ds.declared_monthly_revenue,
    m.active_orders_count,
    m.items_sold_count,
    m.monthly_gmv,
    m.canceled_orders_count,
    m.one_star_orders_count,
    m.avg_review_score,
    m.high_installment_orders_count,
    m.late_ship_orders_count,
    m.cancel_rate,
    m.one_star_review_rate,
    m.high_installment_rate,
    m.late_ship_rate,
    case
        when m.cancel_rate >= 0.15
            or m.one_star_review_rate >= 0.25
            or m.late_ship_rate >= 0.30
            then 'high_risk'
        when m.cancel_rate >= 0.05
            or m.one_star_review_rate >= 0.12
            or m.late_ship_rate >= 0.15
            or m.high_installment_rate >= 0.50
            then 'medium_risk'
        else 'low_risk'
    end as credit_risk_tier
from monthly_agg m
left join {{ ref('dim_sellers') }} ds
    on m.seller_id = ds.seller_id
