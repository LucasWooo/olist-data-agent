select
    review_id,
    order_id,
    cast(review_score as integer) as review_score,
    (review_score = 1) as is_one_star_review,
    review_comment_title,
    review_comment_message,
    review_creation_date + interval '{{ var("date_shift_days") }} days' as review_creation_date,
    review_answer_timestamp + interval '{{ var("date_shift_days") }} days' as review_answer_timestamp
from {{ source('raw', 'raw_order_reviews') }}
qualify row_number() over (
    partition by review_id
    order by review_answer_timestamp desc nulls last, order_id
) = 1
