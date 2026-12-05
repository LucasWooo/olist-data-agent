select
    trim(geolocation_zip_code_prefix) as geolocation_zip_code_prefix,
    avg(geolocation_lat) as geolocation_lat,
    avg(geolocation_lng) as geolocation_lng,
    any_value(lower(trim(geolocation_city))) as geolocation_city,
    any_value(upper(trim(geolocation_state))) as geolocation_state
from {{ source('raw', 'raw_geolocation') }}
group by trim(geolocation_zip_code_prefix)
