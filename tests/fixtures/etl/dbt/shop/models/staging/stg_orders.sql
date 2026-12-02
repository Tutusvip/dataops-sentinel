select
    id,
    customer_id,
    total
from {{ source('raw', 'orders') }}
