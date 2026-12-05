select
    order_id,
    count(*) as review_count,
    avg(review_score) as avg_review_score,
    min(review_score) as min_review_score,
    bool_or(is_one_star_review) as has_one_star_review,
    max(review_creation_date) as latest_review_creation_date
from {{ ref('stg_order_reviews') }}
group by order_id
