with payments as (
    select * from {{ ref('stg_order_payments') }}
),

ranked_types as (
    select
        order_id,
        payment_type,
        row_number() over (
            partition by order_id
            order by payment_value desc, payment_sequential asc
        ) as rn
    from payments
),

agg as (
    select
        order_id,
        sum(payment_value) as total_payment_value,
        max(payment_installments) as max_payment_installments,
        count(*) as payment_records_count,
        count(distinct payment_type) as distinct_payment_types_count,
        (count(*) > 1) as is_mixed_payment,
        bool_or(payment_type = 'voucher') as has_voucher,
        bool_or(payment_type = 'credit_card') as has_credit_card,
        (max(payment_installments) >= 6) as is_high_installment
    from payments
    group by order_id
)

select
    a.order_id,
    a.total_payment_value,
    a.max_payment_installments,
    a.payment_records_count,
    a.distinct_payment_types_count,
    a.is_mixed_payment,
    r.payment_type as primary_payment_type,
    a.has_voucher,
    a.has_credit_card,
    a.is_high_installment
from agg a
left join ranked_types r
    on a.order_id = r.order_id and r.rn = 1
