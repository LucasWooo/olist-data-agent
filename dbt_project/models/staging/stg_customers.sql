select
    customer_id,
    customer_unique_id,
    trim(customer_zip_code_prefix) as customer_zip_code_prefix,
    lower(trim(customer_city)) as customer_city,
    upper(trim(customer_state)) as customer_state
from {{ source('raw', 'raw_customers') }}
