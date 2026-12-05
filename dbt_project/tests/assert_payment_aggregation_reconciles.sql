-- Fail if fct_orders total_payment_value diverges from raw_order_payments by >= 0.01%
with raw_pay as (
    select sum(payment_value) as raw_total
    from {{ source('raw', 'raw_order_payments') }}
),
fct_pay as (
    select sum(total_payment_value) as fct_total
    from {{ ref('fct_orders') }}
)
select
    raw_pay.raw_total,
    fct_pay.fct_total,
    abs(fct_pay.fct_total - raw_pay.raw_total) / nullif(raw_pay.raw_total, 0) as rel_diff
from raw_pay, fct_pay
where abs(fct_pay.fct_total - raw_pay.raw_total) / nullif(raw_pay.raw_total, 0) >= 0.0001
