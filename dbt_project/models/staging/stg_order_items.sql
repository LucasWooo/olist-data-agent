select
    order_id,
    cast(order_item_id as integer) as order_item_id,
    product_id,
    seller_id,
    shipping_limit_date + interval '{{ var("date_shift_days") }} days' as shipping_limit_date,
    cast(price as double) as price,
    cast(freight_value as double) as freight_value,
    cast(price + freight_value as double) as total_item_value
from {{ source('raw', 'raw_order_items') }}
